"""Read frozen supplier specification tables. Nominal fit trials only."""
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from ..drawing_delivery import Digest, Label
from ..ir.common import Strict
from ..mate_plate import plan_mate
from ..ring_plate import RingFile, _Loss, _Score, _Size
from ..selection_order import Priorities, shortlist
from ..through_fastening import FastenInput, Kit, MeasuredBolt, Seat, ThroughProcess, plan_fastening


class Pack(Strict):
    quantity: int = Field(strict=True, ge=1, le=10**6)
    price_minor: _Score
    basis: Label


class CatalogSource(Strict):
    file: Label
    sha256: Digest
    supplier: Label
    code: Label
    source: Label = Field(description="原始产品页或技术文件及版本。仅记录出处，不联网")
    pack: Pack | None = None


class FlangeSource(CatalogSource):
    basis: Label = Field(description="本项有效支承面、座面退让、工具及补充尺寸极限的依据")
    seat: Seat
    flange_error_mm: _Size = Field(description="目录未注明的法兰直径双向偏差")
    head_error_mm: _Size | None = Field(None, description="仅用于目录未注明的螺栓头高双向偏差")
    safety: Literal["pass", "fail", "unknown"]
    residual_risk: _Score
    manufacturing_difficulty: _Score | None = None
    installation_difficulty: _Score | None = None
    additional_cost_minor: _Score | None = Field(None, description="除整包差价外，整套新增的装配等费用")


class FlangeSearch(Strict):
    base: Label = Field(description="保留工况与工艺参数的原配副选项")
    applicability: Label = Field(description="原工艺和强度限值对替换后的配副仍适用的试算依据")
    alternatives: dict[Label, FlangeSource] = Field(min_length=1, max_length=16)


class CatalogOption(Strict):
    bolt: Label
    nut: Label
    basis: Label = Field(description="目录未提供的公差、支承、工具与工艺的试算依据")
    safety: Literal["pass", "fail", "unknown"]
    residual_risk: _Score
    manufacturing_difficulty: _Score | None = None
    installation_difficulty: _Score | None = None
    extra_cost_minor: _Score | None = Field(None, description="每套额外费用，含装配、防松及运费等")
    head_side: Literal["ring", "plate", "either"]
    bolt_sample: MeasuredBolt | None = None
    preload: ThroughProcess | None = None
    head: Seat
    nut_seat: Seat
    corner_extra_mm: _Loss = Field(description="理想六角对角直径之外的额外直径余量")
    shank_min_mm: _Size
    root_extra_mm: _Loss = Field(description="公称大径外的额外直径余量，含头下过渡")
    length_error_mm: _Loss
    first_full_max_mm: _Loss
    tip_loss_max_mm: _Loss
    socket_depth_min_mm: _Size
    gauge_bore_mm: _Size


class HexSample(RingFile):
    basis: Label = Field(description="实体与目录代号、版次和简化方式的对应依据")
    bore_range_mm: tuple[_Size, _Size] | None = Field(None, description="螺母简化底孔模型的预期直径范围，不是螺纹规格")


class FlatRequirement(Strict):
    minimum_mm: _Size = Field(description="六个外扳手平面须同时保有的连续全宽高度，含项目所需余量")
    basis: Label = Field(description="工具、装配工艺及该高度和余量的依据")


class CatalogRequest(FastenInput[CatalogOption]):
    documents: dict[Label, CatalogSource] = Field(min_length=2, max_length=128)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    nominal_trial: bool = Field(strict=True, description="只同意按公称直径与螺距做包络试装，不能确认螺纹配合")
    redesign: FlangeSearch | None = None
    step_models: dict[Label, HexSample] = Field(default_factory=dict, max_length=16)
    flat_requirements: dict[Literal["bolt", "nut"], FlatRequirement] = Field(
        default_factory=dict, description="按端指定外六角平面要求。对所有原选项及替代件生效，缺少相应实体不得入选")

    @model_validator(mode="after")
    def sources(self):
        if not self.nominal_trial:
            raise ValueError("catalog data cannot authorize actual thread fit")
        if len(self.pair.options) > 8 or len(self.pair.options)*len(self.options) > 128:
            raise ValueError("limit one catalog analysis to 8 plate options and 128 combinations")
        used = {key for option in self.options.values() for key in (option.bolt, option.nut)}
        if used != set(self.documents):
            raise ValueError("provide exactly the referenced catalog sources")
        keys = {(r.supplier.casefold(), r.code.casefold()) for r in self.documents.values()}
        if len(keys) != len(self.documents):
            raise ValueError("duplicate supplier and product code")
        if self.redesign:
            base = self.options.get(self.redesign.base)
            if not self.loading or not base or not base.preload or base.safety != "pass":
                raise ValueError("redesign requires loaded, safety-screened base with preload")
            if base.bolt_sample:
                raise ValueError("a measured base screw cannot be transferred to a new design")
            for name, ref in self.redesign.alternatives.items():
                key = ref.supplier.casefold(), ref.code.casefold()
                if name in self.documents or key in keys:
                    raise ValueError("replacement document or part already present")
                keys.add(key)
        valid = used | (set(self.redesign.alternatives) if self.redesign else set())
        if self.step_models.keys() - valid:
            raise ValueError("STEP must refer to a catalog document or replacement")
        return self


_ALIASES = {"Accu Product Code (APC)": "Product Code", "Socket Size (J)": "Drive Size (J)",
            "Flange Length (FL)": "Flange Thickness (FL)",
            "Nut Thickness (H)": "Nut Length (H)", "Full Thread": "Fully Threaded",
            "Thread Specification": "Thread Standard"}
_COMMON = {"Product Code", "Thread Size", "Thread Pitch", "Drive Size (J)", "Material", "Manufacturing Standard"}
_CAP = {"Head Diameter (D)", "Head Height (H)", "Length (L)", "Fully Threaded"}
_FLANGE = {"Flange Diameter (D)", "Flange Thickness (FL)"}
_OPTIONAL = {"Finish", "Material Family", "System of Measurement", "Thread Standard", "Weight per 100 Units"}
_NUM = r"(?:0|[1-9]\d{0,3})(?:\.\d{1,4})?"


def _dimension(text, *, tolerance=False):
    suffix = rf" Tolerance: \+({_NUM})/-({_NUM}) mm" if tolerance else ""
    match = re.fullmatch(rf"({_NUM}) mm{suffix}", text, flags=re.ASCII)
    if not match:
        raise ValueError("expected one millimetre value with explicit limits where required")
    value, plus, minus = map(Decimal, match.groups() if tolerance else (match[1], "0", "0"))
    if value <= minus or value+plus > 10000:
        raise ValueError("invalid catalog dimension limits")
    return dict(nominal=float(value), minimum=float(value-minus), maximum=float(value+plus),
                symmetric_error=float(max(plus, minus)))


def read_record(source, data):
    """One UTF-8 key/value block per file. Never infer thread geometry from a code."""
    lines = [" ".join(line.split()) for line in data.decode("utf-8-sig").splitlines() if line.strip()]
    if not lines or len(lines) % 2 or len(lines) > 64 or any(len(line) > 512 for line in lines):
        raise ValueError("expected a single supplier technical specification block")
    fields = {}
    for key, value in zip(lines[::2], lines[1::2], strict=True):
        key = _ALIASES.get(key, key)
        if key in fields:
            raise ValueError("duplicate catalog field")
        fields[key] = value
    standard = fields.get("Manufacturing Standard")
    flanged = isinstance(source, FlangeSource)
    bolt = standard in ("DIN 912", "ISO 4762", "DIN 912 / ISO 4762", "DIN 6921")
    if flanged != (standard in ("DIN 6921", "DIN 6923")) or not bolt and standard not in ("DIN 934", "DIN 6923"):
        raise ValueError("unsupported fastener family")
    required = _COMMON | (_CAP if bolt else {"Nut Length (H)"})
    optional = _OPTIONAL | ({"Drive Depth (P)"} if bolt else set())
    if flanged:
        required = _COMMON | _FLANGE | ({"Length (L)", "Head Height (H)", "Fully Threaded"} if bolt else {"Thickness (L)"})
        optional = _OPTIONAL | (set() if bolt else {"Wrenching Height"})
    if not required <= fields.keys() or fields.keys() - required - optional:
        raise ValueError("missing or unrecognised supplier fields")
    if fields["Product Code"] != source.code:
        raise ValueError("catalog product code mismatch")
    if fields.get("System of Measurement", "Metric") != "Metric":
        raise ValueError("metric catalog required")
    if fields.get("Thread Standard") not in (None, "Metric Coarse", "Metric Fine"):
        raise ValueError("unsupported thread designation")
    diameter = re.fullmatch(rf"M({_NUM}) \(({_NUM}) mm\)", fields["Thread Size"], flags=re.ASCII)
    if not diameter or Decimal(diameter[1]) != Decimal(diameter[2]) or not float(diameter[1]):
        raise ValueError("ambiguous metric thread size")
    major = float(diameter[1])
    pitch = _dimension(fields["Thread Pitch"])["nominal"]
    if pitch >= major:
        raise ValueError("invalid thread pitch")
    height_key = "Head Height (H)" if bolt else "Thickness (L)" if flanged else "Nut Length (H)"
    height = _dimension(fields[height_key], tolerance=not (flanged and bolt))
    drive = _dimension(fields["Drive Size (J)"], tolerance=not bolt or flanged)
    result = dict(reference=source.model_dump(), role="bolt" if bolt else "nut", material=fields["Material"],
                  standard=fields["Manufacturing Standard"], finish=fields.get("Finish"),
                  thread_standard=fields.get("Thread Standard"), major_mm=major, pitch_mm=pitch,
                  drive_mm=drive, height_mm=height)
    if bolt and fields["Fully Threaded"] != "Yes":
        raise ValueError("full thread bolt required")
    if flanged:
        if bolt != (source.head_error_mm is not None):
            raise ValueError("supply supplementary head limits for the flanged bolt only")
        flange = _dimension(fields["Flange Diameter (D)"])
        lip = _dimension(fields["Flange Thickness (FL)"])["nominal"]
        for dim, error in ((flange, source.flange_error_mm), (height, source.head_error_mm)):
            if error is not None:
                nominal, tolerance = Decimal(str(dim["nominal"])), Decimal(str(error))
                dim.update(minimum=float(nominal-tolerance), maximum=float(nominal+tolerance), symmetric_error=error)
        if (drive["minimum"] <= major or flange["minimum"] < drive["maximum"]*2/math.sqrt(3)
                or lip >= height["minimum"]):
            raise ValueError("invalid flange, wrench or thickness limits")
        result.update(flange_mm=flange, flange_thickness_min_mm=lip)
        if bolt:
            length = _dimension(fields["Length (L)"], tolerance=True)
            result.update(length_mm=length["nominal"], length_error_mm=length["symmetric_error"], head_mm=flange)
        elif "Wrenching Height" in fields:
            result["wrench_height_mm"] = _dimension(fields["Wrenching Height"])["nominal"]
            if result["wrench_height_mm"]+lip > height["minimum"]:
                raise ValueError("wrench height exceeds remaining nut height")
    elif bolt:
        head = _dimension(fields["Head Diameter (D)"], tolerance=True)
        if head["minimum"] <= max(major, drive["maximum"]*2/math.sqrt(3)):
            raise ValueError("invalid socket or head diameter")
        result.update(length_mm=_dimension(fields["Length (L)"])["nominal"], head_mm=head)
        if "Drive Depth (P)" in fields:
            result["drive_depth_mm"] = _dimension(fields["Drive Depth (P)"])["nominal"]
            if result["drive_depth_mm"] >= height["minimum"]:
                raise ValueError("drive depth exceeds available head")
    elif drive["minimum"] <= major:
        raise ValueError("nut flats must exceed the major diameter")
    # Check explicit dimensions against recognised code segments as a second
    # constraint. A part number alone never supplies a missing specification.
    if source.supplier.casefold() == "accu":
        match = re.fullmatch(rf"(SSC|HPN|SEF|HFFN)-M({_NUM})(?:-({_NUM}))?-A2", source.code, re.ASCII)
        if match:
            if (bolt != (match[1] in ("SSC", "SEF")) or flanged != (match[1] in ("SEF", "HFFN"))
                    or float(match[2]) != major
                    or (float(match[3]) if match[3] else None) != result.get("length_mm")):
                raise ValueError("product code contradicts explicit dimensions or role")
    return result


@dataclass
class Catalog:
    report: dict
    kits: dict[str, Kit | None]
    load_step: Callable[[HexSample], bytes] | None = None

    def check_flats(self, key, requirements, row):
        offer = self.report["offers"][key]
        for role, need in requirements.items():
            model = self.report["records"][offer[role]].get("step")
            available = model["flat_bands"]["longest_mm"] if model else None
            margin = available-need.minimum_mm if model else None
            row.setdefault("flat_screen", {})[role] = dict(
                **need.model_dump(), available_mm=available, margin_mm=margin, tool_fit_verified=False)
            if margin is None or margin < 0:
                row["issues"].append(f"flat_{role}_" + ("missing" if margin is None else "short"))

    @staticmethod
    def combined(kit, plate):
        # Ratings are on the same ordinal scale. The unchanged ring is common to all options.
        def worst(a, b):
            return max(a, b) if None not in (a, b) else None

        costs = kit.total_cost_minor, plate.total_cost_minor
        return Priorities(max(kit.residual_risk, plate.residual_risk), sum(costs) if None not in costs else None,
                          worst(kit.manufacturing_difficulty, plate.manufacturing_difficulty),
                          worst(kit.installation_difficulty, plate.installation_difficulty))


def read_catalog(request, load, *, load_step=None):
    records = {name: read_record(source, load(source)) for name, source in request.documents.items()}
    if request.redesign:
        records.update({key: read_record(ref, load(ref)) for key, ref in request.redesign.alternatives.items()})
    if request.step_models:
        from ..learn.fastener_step import measure_fastener

        if load_step is None:
            raise ValueError("missing STEP reader for supplied fasteners")
        for key, source in request.step_models.items():
            record = records[key]
            if record["role"] == "bolt" and record["standard"] != "DIN 6921":
                raise ValueError("STEP inspection requires external hex fasteners")
            bounds = source.bore_range_mm
            if (record["role"] == "nut") != bool(bounds) or (bounds and not bounds[0] <= bounds[1] <= record["major_mm"]):
                raise ValueError("supply plausible model bore limits for nuts only")
            sample = measure_fastener(load_step(source))
            if sample["sha256"] != source.sha256:
                raise ValueError("fastener STEP digest mismatch")
            record["step"] = dict(sample, source=source.model_dump())
    report = dict(records=records, currency=request.currency, offers={key: {} for key in request.options},
                  pending=["source_authenticity", "thread_fit", "actual_seat_and_corner_limits", "rating",
                           "cost_and_availability", "delivered_parts"])
    count = request.pair.ring.interface.count
    return Catalog(report, {key: resolve_kit(option, records, report["offers"][key], count)
                            for key, option in request.options.items()}, load_step)


def _end(seat, diameter, height):
    return dict(**seat.model_dump(), diameter_max_mm=diameter, height_mm=height["nominal"],
                height_error_mm=height["symmetric_error"])


def _check_hex(record, seat, option, report):
    """Intersect the declared limits with observed geometry. A sample can never improve a limit."""
    if "step" not in record:
        return seat
    model, role = record["step"], record["role"]
    issues = report["issues"]
    prefix = "step_"+role+"_"
    if model["role"] != role:
        issues.append(prefix+"role")
        return seat
    eps = 1e-5
    for name in ("drive_mm", "height_mm"):
        if not record[name]["minimum"]-eps <= model[name] <= record[name]["maximum"]+eps:
            issues.append(prefix+name)
    lands = model["lands"]
    if flange := record.get("flange_mm"):
        if not flange["minimum"]-eps <= model["round_extent_mm"] <= flange["maximum"]+eps:
            issues.append(prefix+"flange")
        if model["wrench_span_upper_mm"]+eps < record.get("wrench_height_mm", 0):
            issues.append(prefix+"wrench_height")
        # Only the flange bears. Reject a second possible flange or a hex-only back face.
        lands = [a for a in lands if a["outer_mm"] > model["drive_mm"]+eps]
        if len(lands) != 1:
            issues.append(prefix+"flange_land")
            return seat
        if lands[0]["flat_setback_mm"]+eps < record["flange_thickness_min_mm"]:
            issues.append(prefix+"flange_thickness")
    elif model["envelope_mm"] > record["drive_mm"]["maximum"]*2/math.sqrt(3)+option.corner_extra_mm+eps:
        issues.append(prefix+"envelope")
    if role == "bolt":
        if abs(model["length_mm"]-record["length_mm"]) > record["length_error_mm"]+eps:
            issues.append(prefix+"length")
        if not option.shank_min_mm-eps <= model["shank_mm"] <= record["major_mm"]+option.root_extra_mm+eps:
            issues.append(prefix+"shank")
    else:
        low, high = model["source"]["bore_range_mm"]
        if not low-eps <= model["bore_mm"] <= high+eps:
            issues.append(prefix+"bore")
    effective = seat.model_copy(update={
        "bearing_min_mm": min(seat.bearing_min_mm, *(a["outer_mm"] for a in lands)),
        "relief_max_mm": max(seat.relief_max_mm, *(a["inner_mm"] for a in lands)),
    })
    report.setdefault("step_seats", {})[role] = dict(declared=seat.model_dump(), applied=effective.model_dump(),
                                                   centers_mm=[a["center_mm"] for a in lands])
    if effective.bearing_min_mm <= effective.relief_max_mm:
        issues.append(prefix+"no_land")
    return effective


def resolve_kit(option, records, report, count):
    bolt, nut = records[option.bolt], records[option.nut]
    issues = []
    report.update(bolt=option.bolt, nut=option.nut, issues=issues, required_each=count, packs={},
                  extra_cost_minor=option.extra_cost_minor, basis=option.basis)
    if bolt["role"] != "bolt" or nut["role"] != "nut":
        issues.append("catalog_role")
        return None
    for field in ("major_mm", "pitch_mm", "thread_standard"):
        if bolt[field] != nut[field] and None not in (bolt[field], nut[field]):
            issues.append("catalog_"+field)
    if option.head.bearing_min_mm > bolt["head_mm"]["minimum"]:
        issues.append("catalog_head_land")
    if option.nut_seat.bearing_min_mm > nut.get("flange_mm", nut["drive_mm"])["minimum"]:
        issues.append("catalog_nut_land")
    if option.shank_min_mm > bolt["major_mm"]:
        issues.append("catalog_shank")
    head = _check_hex(bolt, option.head, option, report)
    nut_seat = _check_hex(nut, option.nut_seat, option, report)
    if issues:
        return None
    total = option.extra_cost_minor
    for role, record in (("bolt", bolt), ("nut", nut)):
        pack = record["reference"]["pack"]
        if pack is None:
            total = None
            continue
        qty = pack["quantity"]
        n = (count+qty-1)//qty
        subtotal = n*pack["price_minor"]
        report["packs"][role] = dict(packs=n, surplus=n*qty-count, subtotal_minor=subtotal)
        if total is not None:
            total += subtotal
    report["total_cost_minor"] = total
    # Circumscribe a regular hexagon and round outwards to 0.01 mm.
    corners = math.ceil(100*(2*nut["drive_mm"]["maximum"]/math.sqrt(3)+option.corner_extra_mm))/100
    if option.nut_seat.tool_diameter_mm < corners:
        issues.append("catalog_socket_envelope")
    if option.head.tool_diameter_mm < 2*bolt["drive_mm"]["maximum"]/math.sqrt(3):
        issues.append("catalog_driver_envelope")
    if issues:
        return None
    thread = f'M{bolt["major_mm"]:.12g}x{bolt["pitch_mm"]:.12g}'
    values = option.model_dump(exclude={"bolt", "nut", "nut_seat", "head", "extra_cost_minor",
                                        "corner_extra_mm", "root_extra_mm"})
    values["length_error_mm"] = max(option.length_error_mm, bolt.get("length_error_mm", 0))
    corners = max(corners, nut.get("flange_mm", {}).get("maximum", 0))
    try:
        return Kit(**values, total_cost_minor=total, bolt_thread=thread, nut_thread=thread,
                   profile_verified=False, length_mm=bolt["length_mm"],
                   shank_max_mm=float(Decimal(str(bolt["major_mm"]))+Decimal(str(option.root_extra_mm))),
                   head=_end(head, bolt["head_mm"]["maximum"], bolt["height_mm"]),
                   nut=_end(nut_seat, corners, nut["height_mm"]))
    except ValidationError as exc:
        issues.append("catalog_envelope")
        report["errors"] = [e["msg"] for e in exc.errors()]
        return None


def _search(req, catalog, data, *, built=None, pair_observed=None, observed=None):
    """Rank the whole product of stock thicknesses and fastener offers before checking a saved build."""
    def evaluate(key, verify):
        single = req.pair.model_copy(update={"options": {key: req.pair.options[key]}})
        if not verify:
            single = single.model_copy(update={"capture": None, "built": None})
        pair = plan_mate(single, data, built, pair_observed)
        current = req if verify else req.model_copy(update={"capture": None})
        return plan_fastening(current, pair, observed, catalog=catalog)

    if len(req.pair.options) == 1:
        return evaluate(next(iter(req.pair.options)), True)
    rows, scores = {}, {}
    for key, plate in req.pair.options.items():
        result = evaluate(key, False)
        for name in req.options:
            code = f"C{len(rows)+1}"
            candidate = result["candidates"].get(name)
            row = rows[code] = dict(plate=key, fastener=name, thickness_mm=plate.thickness_mm)
            if candidate is None:
                row.update(issues=result["pair"]["issues"] or ["pair_unresolved"])
            else:
                row.update(issues=candidate["issues"])
                if "flat_screen" in candidate:
                    row["flat_screen"] = candidate["flat_screen"]
                if "requirements" in candidate:
                    row.update(head_side=candidate["head_side"], requirements=candidate["requirements"])
                if not row["issues"]:
                    row["combined"] = candidate["combined"]
                    scores[code] = Priorities(**row["combined"])
    comparison = shortlist(scores, cost_field="total_cost_minor")
    search = dict(combinations=rows, comparison=comparison)
    if comparison["status"] != "preferred_for_review":
        return dict(status="hold", scope="catalog_nominal_trial", production_release=False,
                    purchase_authorized=False, load_verified=False, thread_verified=False,
                    catalog=catalog.report, search=search, issues=[comparison["status"]])
    winner = rows[comparison["preferred"][0]]
    result = evaluate(winner["plate"], True)
    if "trial" in result and (result["selected"], result["pair"]["selected"]) != (winner["fastener"], winner["plate"]):
        raise ValueError("catalog winner changed on reconstruction")
    return dict(result, search=search)


def _replacement(base, records, bolt, nut):
    """Only change the selected ends. Retain the base geometry losses and preload process."""
    keys = [k for k in (bolt, nut) if k is not None]
    refs = [records[k]["reference"] for k in keys]

    def worst(field):
        values = [getattr(base, field), *(r[field] for r in refs)]
        return None if None in values else max(values)

    costs = [base.extra_cost_minor, *(r["additional_cost_minor"] for r in refs)]
    safety = {base.safety, *(r["safety"] for r in refs)}
    changes = dict(safety="fail" if "fail" in safety else "unknown" if "unknown" in safety else "pass",
                   extra_cost_minor=None if None in costs else sum(costs), residual_risk=worst("residual_risk"),
                   manufacturing_difficulty=worst("manufacturing_difficulty"),
                   installation_difficulty=worst("installation_difficulty"))
    for key, role, field in ((bolt, "bolt", "head"), (nut, "nut", "nut_seat")):
        if key is None:
            continue
        ref = records[key]["reference"]
        seat = dict(ref["seat"])
        old = getattr(base, field)
        for name in ("relief_max_mm", "tool_diameter_mm", "extra_axial_mm"):
            seat[name] = max(getattr(old, name), seat[name])
        changes[role] = key
        changes[field] = Seat(**seat)
    return base.model_copy(update=changes)


def plan_catalog(req, catalog, data, *, built=None, pair_observed=None, observed=None):
    from ..learn.fastener_step import fit_samples
    from ..through_fastening import plate_solids

    result = _plan_catalog(req, catalog, data, built=built, pair_observed=pair_observed, observed=observed)
    if "trial" in result and req.step_models:
        offer = result["catalog"]["offers"][result["selected"]]
        if any(offer[k] in req.step_models for k in ("bolt", "nut")):
            thickness = req.pair.options[result["pair"]["selected"]].thickness_mm
            captured = result.get("capture", {}).get("matched", False)
            plates = observed[1] if captured else plate_solids(req, dict(result["pair"], trial=result["trial"]))
            fit = fit_samples(result, plates, thickness, lambda key: catalog.load_step(req.step_models[key]))
            result["sample_fit"] = dict(fit, plates="captured" if captured else "planned")
            if fit["interferences"]:
                result.pop("trial")
                result["issues"].append("step_interference")
                result["status"] = "hold"
    return result


def _plan_catalog(req, catalog, data, *, built=None, pair_observed=None, observed=None):
    verify = dict(built=built, pair_observed=pair_observed, observed=observed)
    original = _search(req, catalog, data, **verify)
    search = req.redesign
    if not search or original["issues"] != ["no_eligible_option"]:
        return original
    base = req.options[search.base]
    anchor = catalog.kits[search.base]
    if anchor is None:
        return original
    if "search" in original:
        baseline = original["search"]["combinations"]
    else:
        baseline = {k: dict(fastener=k, plate=original["pair"]["selected"], issues=v["issues"],
                            requirements=v.get("requirements")) for k, v in original["candidates"].items()}
    reasons = {issue for row in baseline.values() if row["fastener"] == search.base for issue in row["issues"]}
    if not reasons.intersection({"ring_bearing", "plate_bearing", "thread_rating_not_applicable",
                                 "ring_seat", "plate_seat", "flat_bolt_short", "flat_nut_short",
                                 "flat_bolt_missing", "flat_nut_missing"}):
        return original

    records = catalog.report["records"]
    reference = records[base.bolt]
    repair = dict(base=search.base, applicability=search.applicability, initial=baseline,
                  triggers=sorted(reasons), excluded={}, generated={}, pending=["new_process_qualification",
                  "effective_flange_contact", "thread_fit", "tool_engagement", "fatigue"])
    choices = {"bolt": [None], "nut": [None]}
    for key in search.alternatives:
        candidate = records[key]
        problems = [f for f in ("major_mm", "pitch_mm") if candidate[f] != reference[f]]
        if problems:
            repair["excluded"][key] = problems
        else:
            choices[candidate["role"]].append(key)
    options = {}
    for bolt in choices["bolt"]:
        for nut in choices["nut"]:
            if not bolt and not nut:
                continue
            name = f"F{len(options)+1}"
            option = options[name] = _replacement(base, records, bolt, nut)
            repair["generated"][name] = dict(bolt=option.bolt, nut=option.nut)
    if not options:
        return dict(original, redesign=repair)
    if len(options) > 64 or len(req.pair.options)*len(options) > 128:
        raise ValueError("too many flange combinations, split the candidate pool")
    # A new catalog avoids mutating the input records or applying a stale price/kit to a new part.
    report = dict(catalog.report, offers={key: {} for key in options})
    count = req.pair.ring.interface.count
    upgraded = Catalog(report, {key: resolve_kit(option, records, report["offers"][key], count)
                               for key, option in options.items()})
    revised = req.model_copy(update={"options": options, "redesign": None})
    result = _search(revised, upgraded, data, **verify)
    result["redesign"] = repair
    if "trial" in result:
        result["trial"]["assembly_drawing"]["notes"][0] = "法兰替换试算，无牙包络规。"
    return result
