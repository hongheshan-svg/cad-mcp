"""Through-tapped plate and directly seated socket-head screws for a trial retainer."""
from decimal import Decimal
import math

from pydantic import Field, model_validator

from .counterbore_joint import CounterboreJoint, ScrewOption, _screen
from .drawing_delivery import Label
from .ir.common import Strict
from .materials import density
from .ring_plate import RingFile
from .selection_order import screening_only
from .slot_layout import Allowance, Length
from .socket_drive import HexProbe
from .standards import ext_thread
from .stepped_flange import FlangeDesign


class CapCandidate(Strict):
    code: Label
    source: RingFile
    length_error_mm: Allowance
    full_start_mm: Allowance
    tip_loss_mm: Allowance
    root_limit_mm: Length
    unit_cost: Allowance | None = None


class KeyGauge(HexProbe):
    exposed_mm: Length = Field(description="量规插入指定深度后，螺钉头顶面至夹头前端的最小轴向距离")
    holder_diameter_mm: Length
    holder_length_mm: Length

    @model_validator(mode="after")
    def cover_bit(self):
        if self.holder_diameter_mm < 2*self.largest_flats_mm/math.sqrt(3):
            raise ValueError("holder must cover the circumscribed bit diameter")
        return self


class HolderStudy(Strict):
    minimum_diameter_mm: Length
    maximum_exposed_mm: Length
    diameter_step_mm: Length
    exposure_step_mm: Length
    extra_gap_mm: Length = Field(description="夹头与接头在已有误差包络外额外保留的径向或轴向间距")


class FlangeFastening(Strict):
    design: FlangeDesign
    basis: Label = Field(description="通孔全厚攻牙、牙端损失、头下圆角、极限尺寸和工具要求的试算依据")
    candidates: list[CapCandidate] = Field(min_length=1, max_length=16)
    key: KeyGauge
    tap_depth_error_mm: Allowance
    tap_entry_loss_mm: Allowance
    tap_end_loss_mm: Allowance
    radial_allowance_mm: Allowance
    recess_allowance_mm: Allowance
    min_tip_reserve_mm: Length
    min_head_cover_mm: Allowance
    min_overlap_mm: Length
    inspect_code: Label | None = Field(None, description="指定一个通过长度预筛的样件用于四孔实体诊断，可保留工具冲突")
    holder_study: HolderStudy | None = Field(None, description="在指定样件上分别试减夹头直径和增加外露长度，尺寸从零按步距取整")

    @model_validator(mode="after")
    def identity(self):
        codes = {c.code for c in self.candidates}
        if len(codes) != len(self.candidates) or len({s.casefold() for s in codes}) != len(codes):
            raise ValueError("require unique screw codes")
        if self.inspect_code is not None and self.inspect_code not in codes:
            raise ValueError("unknown diagnostic screw")
        if self.holder_study and not self.inspect_code:
            raise ValueError("holder trials require an inspected screw")
        if len({c.source.sha256.lower() for c in self.candidates}) != len(codes):
            raise ValueError("duplicate screw STEP; use one record per digest")
        if self.recess_allowance_mm < self.design.mounting_depth_pm_mm:
            raise ValueError("include mounting recess tolerance in head cover allowance")
        return self


def _stack(q, sample, m, row, sites):
    major, pitch, *_ = ext_thread(row["thread_candidate"])
    if abs(m["shank_mm"]-major) > 1e-5:
        return dict(code=sample.code, failures=["shank_mismatch"])
    if (sample.tip_loss_mm < m["tip_chamfer_mm"] or sample.length_error_mm >= m["length_mm"]
            or not major <= sample.root_limit_mm < m["head_diameter_mm"]
            or sample.full_start_mm < (sample.root_limit_mm-major)/2-1e-7):
        return dict(code=sample.code, failures=["sample_outside_assumptions"])
    option = ScrewOption(code=sample.code, length_mm=m["length_mm"], length_error_mm=sample.length_error_mm,
                         full_start_mm=sample.full_start_mm, tip_loss_mm=sample.tip_loss_mm,
                         root_mm=sample.root_limit_mm, unit_cost=sample.unit_cost)
    grip_error = Decimal(str(q.design.joint.fit.plate_thickness_pm_mm))+Decimal(str(q.design.mounting_depth_pm_mm))
    stack = CounterboreJoint(
        basis=q.basis, prefix="Flange", gauge_material=q.design.material,
        gauge_density_kg_m3=density(q.design.material), sites=sites, tap_type="through",
        thread_depth_mm=sites[0].drill_depth_mm, thread_depth_error_mm=q.tap_depth_error_mm,
        pilot_depth_error_mm=q.tap_depth_error_mm, grip_error_mm=float(grip_error),
        tap_entry_loss_mm=q.tap_entry_loss_mm, tap_end_loss_mm=q.tap_end_loss_mm,
        major_mm=major, pitch_mm=pitch, head_diameter_mm=m["head_diameter_mm"],
        head_height_mm=m["head_height_mm"], radial_allowance_mm=q.radial_allowance_mm,
        recess_allowance_mm=q.recess_allowance_mm, min_tip_reserve_mm=q.min_tip_reserve_mm,
        min_web_mm=q.design.minimum_mount_web_mm, min_head_cover_mm=q.min_head_cover_mm,
        min_overlap_mm=q.min_overlap_mm, options=[option])
    return _screen(stack, option)


def floating_clearance(q, design, site, head_top):
    """Bound the insert during straight approach, without assuming rotational symmetry of its stem."""
    spec = q.design
    b = spec.joint.fit
    pin = design["insert"]
    row = design["candidates"][design["trial_index"]]
    fit = row["fit"]
    x, y, height = site.entry_mm
    distance = math.hypot(x, y)
    # Couple neither extreme diameter nor extreme play to a favourable tolerance.
    # Use the loose end for unrestricted installation, not just the required travel.
    max_offset = fit["head_radial_range_mm"][1]
    lowest = (height - b.plate_thickness_pm_mm - b.closure_pm_mm - fit["axial_range_mm"][1]
              - pin["overall_length_mm"] - spec.insert_length_pm_mm)
    shoulder = height - b.plate_thickness_pm_mm - row["parameters"]["SocketDepth"] - b.seat_depth_pm_mm
    key = q.key
    end = head_top + q.recess_allowance_mm
    inflate = q.radial_allowance_mm + key.radial_loss_mm
    envelopes = {}
    for name, bottom in (("stem", lowest), ("head", shoulder)):
        radius = (pin[name + "_diameter_mm"] + b.insert_diameter_pm_mm)/2 + max_offset
        limit = distance - radius - inflate
        envelopes[name] = dict(
            radius_mm=radius, lowest_z_mm=bottom,
            bit_radial_gap_mm=limit-key.largest_flats_mm/math.sqrt(3),
            bit_axial_gap_mm=bottom-end-key.insertion_mm,
            holder_radial_gap_mm=limit-key.holder_diameter_mm/2,
            holder_axial_gap_mm=bottom-end+key.exposed_mm,
            holder_diameter_bound_mm=2*limit, exposure_bound_mm=end-bottom)
    # At tangency no strictly positive gap has been shown. A separated axis suffices.
    issues = [tool+"_"+zone for zone, dims in envelopes.items() for tool in ("holder", "bit")
              if max(dims[tool+"_radial_gap_mm"], dims[tool+"_axial_gap_mm"]) <= 1e-7]
    return dict(center_distance_mm=distance, radial_offset_bound_mm=max_offset,
                axial_travel_bound_mm=fit["axial_range_mm"][1], envelopes=envelopes,
                issues=issues, scope="parallel_translation_insert_only")


def _holder_trials(q, diagnostic, evaluate, fixed_issues):
    """Vary one dimension per trial, leaving the selected socket gauge untouched."""
    options = q.holder_study
    key = q.key
    zones = [env for s in diagnostic["sites"] for env in s["floating"]["envelopes"].values()]
    blocked = [env for env in zones if env["holder_axial_gap_mm"] < options.extra_gap_mm]
    close = [env for env in zones if env["holder_radial_gap_mm"] < options.extra_gap_mm]
    trials = []
    if any(env["holder_radial_gap_mm"] < options.extra_gap_mm for env in blocked):
        limit = min(env["holder_diameter_bound_mm"] for env in blocked)-2*options.extra_gap_mm
        reach = max(env["exposure_bound_mm"] for env in close)+options.extra_gap_mm
        smaller = math.floor(limit/options.diameter_step_mm)*options.diameter_step_mm
        longer = math.ceil(reach/options.exposure_step_mm)*options.exposure_step_mm
        for field, value, allowed in (
            ("holder_diameter_mm", smaller, max(options.minimum_diameter_mm, 2*key.largest_flats_mm/math.sqrt(3))
             <= smaller < key.holder_diameter_mm),
            ("exposed_mm", longer, key.exposed_mm < longer <= options.maximum_exposed_mm),
        ):
            trial = dict(field=field, value_mm=value, evaluated=allowed, issues=list(fixed_issues))
            trials.append(trial)
            if not allowed:
                trial["issues"].append("outside_tool_limits")
                continue
            variant = key.model_copy(update={field: value})
            check = evaluate(variant)
            trial["issues"].extend(check["issues"])
            trial["sites"] = check["sites"]
            margin = min(max(env["holder_radial_gap_mm"], env["holder_axial_gap_mm"])
                         for s in check["sites"] for env in s["floating"]["envelopes"].values())
            trial["minimum_holder_gap_mm"] = margin
            if margin+1e-8 < options.extra_gap_mm:
                trial["issues"].append("insufficient_holder_gap")
    return dict(trials=trials, original_minimum_gap_mm=min(max(e["holder_radial_gap_mm"],
                                                              e["holder_axial_gap_mm"]) for e in zones),
                purchase_authorized=False, production_release=False)


@screening_only
def screen_fastening(q: FlangeFastening, plate, insert, load, built=None):
    from .design_flange import design_flange
    from .learn.flange_fastening import assembly_diagnostic, mounting_sites, read_sample, socket_check

    design = design_flange(q.design.model_copy(update={"export_step": False}), plate, insert, built)
    if not design["trial"]:
        return dict(status="hold", issues=design["issues"], candidates=[], design=design)
    row = design["candidates"][design["trial_index"]]
    sites = mounting_sites(design)
    report = dict(status="hold", basis=q.basis, issues=[], quantity=len(sites), candidates=[],
                  sites=[site.model_dump(mode="json") for site in sites], thread_candidate=row["thread_candidate"],
                  design=design, thread_confirmed=False, installed_access_verified=False, motion_authorized=False,
                  pending=["thread_form_and_depth", "physical_root", "bearing_strength", "torque_and_preload",
                           "tool_tolerance_and_alignment", "external_obstacles", "cost_and_supply"])
    for sample in q.candidates:
        raw = load(sample.source)
        try:
            body, m = read_sample(raw)
        except ValueError as exc:
            report["candidates"].append(dict(code=sample.code, failures=["unverified_shape"], detail=str(exc)))
            continue
        result = _stack(q, sample, m, row, sites)
        result["measured"] = m
        result["stack_clear"] = not result["failures"]
        key = socket_check(q.key, body, m)
        result["key"] = key
        result["failures"].extend(key["issues"])
        report["candidates"].append(result)
        result["approach_checked"] = q.inspect_code == sample.code and result["stack_clear"]
        if result["approach_checked"]:
            report["diagnostic"] = assembly_diagnostic(q, design, sites, plate, insert, body, m, built)
            report["diagnostic"]["socket_issues"] = key["issues"]
            if q.holder_study:
                def evaluate(variant):
                    revised = q.model_copy(update={"key": variant,
                                                   "design": q.design.model_copy(update={"export_step": False})})
                    return assembly_diagnostic(revised, design, sites, plate, insert, body, m, built)

                report["holder_study"] = _holder_trials(q, report["diagnostic"], evaluate, key["issues"])
                if report["holder_study"]["original_minimum_gap_mm"] < q.holder_study.extra_gap_mm:
                    report["diagnostic"]["issues"].append("insufficient_holder_gap")
            result["failures"].extend(report["diagnostic"]["issues"])
    report["preliminary_codes"] = [c["code"] for c in report["candidates"] if not c["failures"]]
    if q.inspect_code is not None and "diagnostic" not in report:
        report["issues"].append("diagnostic_stack_rejected")
    if not report["preliminary_codes"]:
        report["issues"].append("no_clear_candidate")
    return report
