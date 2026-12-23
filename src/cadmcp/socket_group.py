"""Derive one common full-thread fastener from a batch of plain plate joints."""
from collections import Counter
import math
from typing import Annotated, Literal

from pydantic import Field, WithJsonSchema, model_validator

from .beam_hook import socket_catalog
from .drawing_delivery import Label
from .catalogs.fastener import Pack
from .ir import AssemblySpec, PartSpec
from .ir.assembly import MountingSite
from .ir.assembly_resolve import SourceInfo, resolve_assembly
from .ir.common import Strict
from .ir.profile_clearance import plate_clearances, segment_distance
from .ir.resolve import resolve_part
from .nominal_mounting import nominal_mounting
from .ring_plate import RingFile, _Loss, _Score, _Size
from .rules import check_part
from .selection_order import Priorities, shortlist
from .socket_group_access import access


class JointPair(Strict):
    tap: Label
    plate: Label
    count: int = Field(strict=True, ge=1, le=128)
    minimum_mm: _Size = Field(description="工况要求的最小有效啮合长度")
    outside_limit_mm: _Size = Field(description="从攻丝板外壁量，已扣除对面件和所需余量，严格小于")
    loss_mm: _Loss = Field(description="有效牙长损失上界，包含端部不完整牙和入口倒角")
    plate_error_mm: _Loss
    tap_error_mm: _Loss


class ScrewReview(Strict):
    basis: Label
    source: RingFile | None = None
    safety: Literal["pass", "fail", "unknown"] = "unknown"
    residual_risk: _Score | None = None
    pack: Pack | None = None
    lot_extra_minor: _Score | None = Field(None, description="整批除包装价外的全部费用，含制造和安装")
    manufacturing_difficulty: _Score | None = None
    installation_difficulty: _Score | None = None


class SocketGroup(Strict):
    basis: Label
    parts: list[Annotated[PartSpec, WithJsonSchema({"type": "object", "description": "完整 PartSpec"})]] = Field(
        min_length=1, max_length=30)
    assembly: Annotated[AssemblySpec, WithJsonSchema({"type": "object", "description": "未装螺钉的完整 AssemblySpec"})]
    pairs: list[JointPair] = Field(min_length=1, max_length=64)
    copies: int = Field(strict=True, ge=1, le=100000)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    length_error_mm: _Loss
    radial_loss_mm: _Loss = Field(description="孔位、开孔、杆径和头下过渡消耗的径向余量上界")
    clearance_mm: _Loss
    tool_radius_mm: _Size
    tool_depth_mm: _Size = Field(description="从头顶起量的轴向占用")
    feed_from: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
    tip_gaps_mm: list[_Size] = Field(min_length=1, max_length=8)
    reviews: dict[Label, ScrewReview] = Field(default_factory=dict, max_length=16)
    trial_code: Label | None = Field(None, description="只生成指定可行编码的试装步骤，不代表优选")
    trial_material: Label | None = None

    @model_validator(mode="after")
    def group(self):
        if bool(self.trial_code) != bool(self.trial_material):
            raise ValueError("specify both trial code and material")
        if len(set((g.tap, g.plate) for g in self.pairs)) != len(self.pairs) or sum(p.count for p in self.pairs) > 128:
            raise ValueError("duplicate component pair or more than 128 fasteners")
        if self.assembly.bom_extras or any(not c.source.startswith("part:") for c in self.assembly.components):
            raise ValueError("start from a plate assembly without hardware or BOM extras")
        return self


def _connections(req):
    parts = {"part:"+p.name: resolve_part(p) for p in req.parts}
    if len(parts) != len(req.parts) or set(parts) != {c.source for c in req.assembly.components}:
        raise ValueError("supply each plate definition exactly once")

    def source(key):
        p = parts[key]
        return SourceInfo(key, "part", p.part_no, p.title, p.material, p.mass_kg, p.bbox, p.references)

    resolved = resolve_assembly(req.assembly, source)
    components = {i.id: parts[i.source.source] for i in resolved.instances}
    pairs = {(p.tap, p.plate): p for p in req.pairs}
    if any(g.plate not in components or g.tap not in components for g in req.pairs):
        raise ValueError("unknown plate or tapped instance")
    observed = nominal_mounting([], resolved, parts)["discovery"]["candidates"]
    counts, sites, selected = Counter(), [], []
    for row in observed:
        site = MountingSite.model_validate(row["site"])
        pair = site.tap, site.plate
        if pair not in pairs:
            continue
        counts[pair] += 1
        selected.append(site)
    if counts != Counter({k: g.count for k, g in pairs.items()}):
        raise ValueError("connected hole count differs from the independent pair schedule")
    report = nominal_mounting(selected, resolved, parts)
    if report["matched"] != len(selected) or report["notch_hold"]:
        raise ValueError("ambiguous, reused or unverified plate drillings")
    if req.assembly.mounting_sites and (len(selected) != len(req.assembly.mounting_sites) or
            any(site not in selected for site in req.assembly.mounting_sites)
            or any(site not in req.assembly.mounting_sites for site in selected)):
        raise ValueError("existing assembly mounting schedule differs from the selected joints")
    walls = {p.name: {r["target"]: r["wall_mm"] for r in plate_clearances(p)} for p in parts.values()}
    for idx, (site, match) in enumerate(zip(selected, report["sites"], strict=True), 1):
        pair = pairs[site.tap, site.plate]
        tap, plate = components[site.tap], components[site.plate]
        t, c = (match["matches"][role] for role in ("tap", "plate"))
        thread, = [h for h in tap.holes if h.name == t["feature"]]
        hole, = [h for h in plate.holes if h.name == c["feature"]]
        if (not thread.through or thread.type != "tapped" or hole.type != "clearance"
                or site.hole_type != "plain" or hole.nominal != thread.nominal
                or (thread.thread_depth is not None and thread.thread_depth < site.drill_depth_mm-1e-5)):
            raise ValueError("requires plain clearance and matching fully through tapped holes")
        rim = walls[plate.name].get(f'{hole.name}[{c["index"]}]')
        axis = tuple(round(v) for v in site.inward)
        if rim is None or rim <= 0 or math.dist(axis, site.inward) > 1e-8:
            raise ValueError("requires a continuous plate and orthogonal access")
        # The bearing annulus must also clear adjacent openings, including slots.
        center = next(i.uv for i in hole.instances if i.index == c["index"])
        for other in plate.holes:
            for inst in other.instances:
                if other is hole and inst.index == c["index"]:
                    continue
                a, b, radius = other.capsule(inst)
                rim = min(rim, segment_distance(center, center, a, b)-radius-hole.drill/2)
        seat = [x-site.web_mm*n for x, n in zip(site.entry_mm, site.inward)]
        low = site.web_mm+pair.plate_error_mm+pair.minimum_mm+pair.loss_mm+req.length_error_mm
        high = (site.web_mm-pair.plate_error_mm+site.drill_depth_mm-pair.tap_error_mm
                +pair.outside_limit_mm-req.length_error_mm)
        short = site.drill_depth_mm-pair.tap_error_mm-pair.loss_mm-pair.minimum_mm
        if pair.plate_error_mm >= site.web_mm or pair.tap_error_mm >= site.drill_depth_mm:
            raise ValueError("plate tolerance consumes the material")
        sites.append(dict(id=f"Socket{idx}", **site.model_dump(mode="json"), seat_mm=seat,
                          diameter_mm=thread.nominal, rim_mm=rim, thread_margin_mm=short,
                          lower_inclusive_mm=low, upper_exclusive_mm=high))
    if any(s["id"] in components for s in sites):
        raise ValueError("generated screw ID conflicts with a plate")
    findings = [r for p in parts.values() for r in check_part(p)]
    return sites, selected, resolved, findings, pairs


def _offer(req, code, library, sites, assembly, pairs, evidence):
    item = library.get(code)
    start, _, diameter = item.threads[0]
    length = -start
    _, height, head, _ = item.revolve[0]
    reasons = []
    if code in evidence and not evidence[code]["trial_geometry_ok"]:
        reasons.append("sample_mismatch")
    profile = library.items[code].get("socket_mm")
    if not profile:
        reasons.append("missing_socket_profile")
    else:
        socket_catalog(library, code)
    checks = []
    for s in sites:
        pair = pairs[s["tap"], s["plate"]]
        clearance = s["clearance_diameter_mm"]
        insertion = length-req.length_error_mm-s["web_mm"]-pair.plate_error_mm
        exposure = max(0., length+req.length_error_mm-s["web_mm"]+pair.plate_error_mm
                       -s["drill_depth_mm"]+pair.tap_error_mm)
        effective = min(insertion, s["drill_depth_mm"]-pair.tap_error_mm)-pair.loss_mm
        radial = (clearance-diameter)/2-req.radial_loss_mm
        edge = s["rim_mm"]-(head-clearance)/2-req.radial_loss_mm
        bearing = (head-clearance)/2-req.radial_loss_mm
        issues = []
        if diameter != s["diameter_mm"]:
            issues.append("thread_diameter")
        if profile and profile["tip_chamfer"] > pair.loss_mm:
            issues.append("tip_loss_understated")
        if effective < pair.minimum_mm-1e-8:
            issues.append("engagement")
        if exposure >= pair.outside_limit_mm-1e-7:
            issues.append("exposure")
        if radial <= req.clearance_mm+1e-7:
            issues.append("radial_clearance")
        if min(edge, bearing) <= req.clearance_mm+1e-7:
            issues.append("head_support")
        checks.append(dict(id=s["id"], effective_min_mm=effective, protrusion_max_mm=exposure,
                           radial_mm=radial, edge_mm=edge, bearing_width_mm=bearing, issues=issues))
        reasons.extend(issues)
    options = []
    if not any("thread_diameter" in row["issues"] for row in checks):
        dims = (diameter/2, length+req.length_error_mm, head/2, height)
        options = [access(req, sites, assembly, dims, gap) for gap in req.tip_gaps_mm]
        if not any(o["order"] for o in options):
            reasons.append("no_access_order")
    review = req.reviews.get(code)
    quantity = req.copies*len(sites)
    packs = total = None
    if review and review.pack:
        packs = (quantity+review.pack.quantity-1)//review.pack.quantity
        if review.lot_extra_minor is not None:
            total = packs*review.pack.price_minor+review.lot_extra_minor
    return dict(code=code, length_mm=length, diameter_mm=diameter, head_diameter_mm=head,
                head_height_mm=height, checks=checks, options=options, holds=sorted(set(reasons)),
                safety=review.safety if review else "unknown", packs=packs, total_cost_minor=total,
                basis=review.basis if review else None, sample=evidence.get(code))


def _trial(req, sites, mounts, code, library, assembly):
    angles = {(1, 0, 0): [0, -90, 0], (-1, 0, 0): [0, 90, 0],
              (0, 1, 0): [90, 0, 0], (0, -1, 0): [-90, 0, 0],
              (0, 0, 1): [180, 0, 0], (0, 0, -1): [0, 0, 0]}
    spec = req.assembly.model_dump(mode="json", exclude_none=True)
    for s in sites:
        normal = tuple(round(x) for x in s["inward"])
        spec["components"].append(dict(id=s["id"], source="lib:"+code, place=dict(
            align="CS_Head", offset=s["seat_mm"], rotate=angles[normal])))
    spec["mounting_sites"] = [m.model_dump(mode="json", exclude_none=True) for m in mounts]
    part, _ = socket_catalog(library, code)
    reference = SourceInfo("lib:"+code, part.category, code, part.title, None, part.mass_kg, part.bbox,
                           part.references, model=part.model, properties=part.properties, standard=part.vendor)
    source = {i.source.source: i.source for i in assembly.instances}
    source[reference.source] = reference
    placed = resolve_assembly(AssemblySpec.model_validate(spec), source.__getitem__)
    row = dict(spec=spec, socket_trials={code: req.trial_material})
    if all(sum(abs(v) > 1e-8 for v in axis[:3]) == 1 for i in placed.instances for axis in i.transform[:3]):
        row["expect"] = dict(bbox_mm=list(placed.bbox.size), bbox_tol_mm=.001)
    if code in req.reviews and req.reviews[code].source:
        row["socket_sources"] = {code: req.reviews[code].source.model_dump(mode="json")}
    rows = []
    for p in req.parts:
        definition = dict(spec=p.model_dump(mode="json", exclude_none=True))
        resolved = resolve_part(p)
        if (resolved.base_type == "extrude" and not resolved.finishes and not resolved.pockets and not resolved.bosses
                and all(h.through and h.face == "top" and h.type in ("tapped", "clearance") for h in resolved.holes)):
            definition["expect"] = dict(bbox_mm=list(resolved.bbox.size), bbox_tol_mm=.001,
                                        volume_mm3=resolved.volume_mm3, volume_tol_mm3=.01)
        rows.append(definition)
    rows.append(row)
    return rows+[dict(spec=dict(kind="drawing", model=r["spec"]["name"],
                                title_block=dict(designer="AI", revision="TRIAL")), expect=dict(pdf_pages=1))
                 for r in rows]


def plan_socket_group(req: SocketGroup, library, evidence):
    sites, mounts, assembly, findings, pairs = _connections(req)
    lower = max(s["lower_inclusive_mm"] for s in sites)
    upper = min(s["upper_exclusive_mm"] for s in sites)
    holds = []
    if any(r["severity"] == "error" for r in findings):
        holds.append("part_rules")
    if min(s["thread_margin_mm"] for s in sites) < -1e-8:
        holds.append("insufficient_tapped_wall")
    if lower >= upper-1e-7:
        holds.append("empty_length_interval")
    if len({s["diameter_mm"] for s in sites}) != 1:
        holds.append("mixed_threads")
    codes = [code for code, raw in library.items.items() if code.startswith("SHCS-")
             and len(raw.get("threads", ())) == 1 and len(raw.get("revolve", ())) == 2]
    if set(req.reviews)-set(codes) or (req.trial_code and req.trial_code not in codes):
        raise ValueError("unknown socket screw code")
    if {k for k, r in req.reviews.items() if r.source} != set(evidence):
        raise ValueError("missing or unexpected sample evidence")
    rows = {k: _offer(req, k, library, sites, assembly, pairs, evidence) for k in codes}
    eligible = [k for k, r in rows.items() if not holds and not r["holds"] and r["safety"] != "fail"]
    scores = {}
    for code in eligible:
        r = req.reviews.get(code)
        if r and r.safety == "pass" and r.residual_risk is not None:
            scores[code] = Priorities(r.residual_risk, rows[code]["total_cost_minor"],
                                      r.manufacturing_difficulty, r.installation_difficulty)
    review = shortlist(scores, cost_field="total_cost_minor")
    if set(eligible)-set(scores):
        review.update(status="incomplete_safety_review", preferred=[], comparisons=[],
                      missing=sorted(set(eligible)-set(scores)), criterion="residual_risk")
    steps = _trial(req, sites, mounts, req.trial_code, library, assembly) if req.trial_code in eligible else []
    return dict(basis=req.basis, sites=sites, per_assembly=len(sites), quantity=req.copies*len(sites),
                length_interval_mm=dict(lower_inclusive=lower, upper_exclusive=upper,
                                        feasible=not holds), holds=holds, findings=findings, candidates=rows,
                trial_candidates=eligible, trial_steps=steps, selection_review=review, currency=req.currency,
                production_release=False, purchase_authorized=False, motion_authorized=False,
                native_verified=False, thread_verified=False, scope="nominal_orthogonal_plate_group",
                unresolved=["实际螺纹、强度、防松与冲击", "手部空间、工装、跨装配干涉和实际装配次序",
                            "工具及头部制造公差、材料、报价和供货批次"])
