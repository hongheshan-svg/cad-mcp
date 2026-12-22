"""Plan a straight, counterbored groove joint from two drawing jobs in part coordinates."""
from decimal import Decimal
from itertools import product
from math import dist, isclose
from typing import Literal

from pydantic import Field

from .bore_web import tap_cross_webs
from .selection_order import screening_only
from .slot_layout import Allowance
from .calc import groove_drawing_bindings, run
from .counterbore_joint import CounterboreJoint, ScrewScreen, plan_counterbore_joint
from .socket_trial import CounterboreTooling, compare_strokes, screen_socket_pairs
from .standards import ext_thread
from .detailing import check_drawing, plan_part_drawing
from .rules import check_part
from .ir import AssemblySpec
from .ir.assembly_resolve import apply, matmul, rotate_xyz, translate, world_box
from .ir.common import Strict
from .ir.resolve import open_rect_pocket_axis, resolve_part

_EPS = 1e-7


class CrossPosition(Strict):
    basis: str = Field(min_length=1, max_length=1024, pattern=r"\S", description="孔轴全长偏移与基准转换的依据")
    radial_mm: dict[str, Allowance] = Field(min_length=1, max_length=256,
                                          description="按孔组名提供全长最大径向偏移，含倾斜影响")
    datum_transfer_mm: Allowance = Field(description="两组基准间附加相对位移上界，同基准且已核实时可填零")


class GrooveJoint(Strict):
    name: str = Field(min_length=1)
    part_no: str = Field(min_length=1)
    title: str = Field(min_length=1)
    groove: str
    counterbores: str
    taps: str
    post_width_axis: Literal["x", "y", "z"]
    width_direction: Literal["positive", "negative"]
    offset_bound_mm: float = Field(ge=0, strict=True, allow_inf_nan=False)
    cross_position: CrossPosition | None = None
    min_cross_web_mm: float | None = Field(None, gt=0, strict=True, allow_inf_nan=False,
                                           description="立柱盲螺纹孔至正交通孔包络的最低净距，mm")
    min_side_gap_mm: float = Field(gt=0, strict=True, allow_inf_nan=False)
    max_total_gap_mm: float = Field(gt=0, strict=True, allow_inf_nan=False)


def _one(items, label):
    items = list(items)
    if len(items) != 1:
        raise ValueError(f"expected a unique {label}, found {len(items)}")
    return items[0]


def _axis(index, sign=1):
    return tuple(sign if i == index else 0 for i in range(3))


def _rotation(normal, width, inward, across):
    for angles in product((0, -90, 90, 180), repeat=3):
        matrix = rotate_xyz(*angles)
        if apply(matrix, normal) == inward and apply(matrix, width) == across:
            return angles, matrix
    raise ValueError("post width must be perpendicular to the tap axis")


def _limits(job, part, ref, nominal, prefix, frame, findings):
    plan = plan_part_drawing(job.drawing, part, frame_left_mm=frame)
    findings.extend(dict(item, drawing=job.drawing.name or part.name + "_DRW") for item in check_drawing(plan))
    dim = _one((d for d in plan.dims if d.ref == ref and d.kind == "linear"), ref)
    extra = dim.extra or {}
    if (not isclose(nominal, dim.value, abs_tol=_EPS, rel_tol=0) or not extra.get("deviations")
            or prefix == "groove" and not extra.get("groove_width_points")):
        raise ValueError(f"missing signed limits or inconsistent drawing dimension: {ref}")
    low, high = extra["deviations"]
    return {prefix + "_mm": nominal, prefix + "_lower_mm": low, prefix + "_upper_mm": high}


def _screw_joint(screen, request, seat, post, taps, sites, tooling):
    major, pitch, _, _ = ext_thread(taps.size_label)
    if (screen.major_mm, screen.pitch_mm) != (major, pitch):
        raise ValueError(f"screw family must match {taps.size_label} including pitch")
    if screen.radial_allowance_mm < request.offset_bound_mm:
        raise ValueError("radial allowance must include the groove offset bound")
    suffixes = ("Gauge", "Screw", "Key", "Pull") if tooling else ("Gauge",)
    if {(screen.prefix + suffix).casefold() for suffix in suffixes} & {name.casefold() for name in (
            request.name, seat.part.name, post.part.name, seat.drawing.name or seat.part.name + "_DRW",
            post.drawing.name or post.part.name + "_DRW")}:
        raise ValueError("choose a distinct screw gauge prefix")
    return CounterboreJoint(**screen.model_dump(), sites=sites, tap_type="blind", thread_depth_mm=taps.thread_depth)


@screening_only
def plan_groove_joint(request: GrooveJoint, seat, post, *, frame_left_mm=5., screws: ScrewScreen | None = None,
                      tooling: CounterboreTooling | None = None):
    """Seat remains fixed. Determine post rotation and translation independently of any saved pose."""
    base, column = resolve_part(seat.part), resolve_part(post.part)
    sheet_names = [j.drawing.name or j.part.name + "_DRW" for j in (seat, post)]
    if len({s.casefold() for s in (base.name, column.name, request.name, *sheet_names)}) != 5:
        raise ValueError("use distinct part, drawing and assembly names")
    if any(p.base_type != "extrude" or not p.profile or p.profile.shape != "rect" or p.bosses
           for p in (base, column)):
        raise ValueError("requires rectangular extrusions without bosses")
    cut = _one((p for p in base.pockets if p["name"] == request.groove), "groove")
    along = open_rect_pocket_axis(base.profile, cut)
    if not along or cut["through"] or len(base.pockets) != 1 or column.pockets:
        raise ValueError("requires a single open-ended straight groove with a floor and a solid post profile")
    axis = "xy".index(along)
    cross = 1 - axis
    profile = cut["profile"].data
    center = profile["center"][cross]
    groove_width = profile[("width", "height")[cross]]
    z = 1 if cut["face"] == "top" else -1
    floor = (base.bbox.zmax if z == 1 else base.bbox.zmin) - z * cut["depth"]
    holes = _one((h for h in base.holes if h.name == request.counterbores), "counterbore group")
    taps = _one((h for h in column.holes if h.name == request.taps), "tap group")
    if (holes.type != "counterbore" or not holes.through or not holes.cbore or taps.type != "tapped"
            or taps.through or holes.nominal != taps.nominal or holes.drill <= taps.nominal
            or not holes.instances or len(holes.instances) != len(taps.instances)):
        raise ValueError("requires matching through counterbores and blind tapped holes of one nominal size")
    diameter, depth = holes.cbore
    web = base.thickness - cut["depth"] - depth
    if web <= 0 or any(h.normal != _axis(2, -z) for h in holes.instances):
        raise ValueError("counterbores must face away from the groove and leave a positive web")
    wi = "xyz".index(request.post_width_axis)
    angles, rotation = _rotation(taps.instances[0].normal, _axis(wi), _axis(2, -z),
                                 _axis(cross, 1 if request.width_direction == "positive" else -1))
    rotated = world_box(rotation, column.bbox)
    low, high = rotated.xmin, rotated.xmax
    if cross == 1:
        low, high = rotated.ymin, rotated.ymax
    offset = [0., 0., floor - (rotated.zmin if z == 1 else rotated.zmax)]
    offset[cross] = center - (low + high) / 2
    # A rigid translation of two equal sets also translates their centroids.
    offset[axis] = sum(h.xyz[axis] for h in holes.instances) / len(holes.instances) - sum(
        apply(rotation, h.xyz)[axis] for h in taps.instances) / len(taps.instances)
    transform = matmul(translate(*offset), rotation)
    if any(h.normal != taps.instances[0].normal for h in taps.instances):
        raise ValueError("all tap axes must share one entry direction")
    remaining = [apply(transform, h.xyz) for h in taps.instances]
    if any(dist(p, q) <= _EPS for i, p in enumerate(remaining) for q in remaining[i + 1:]):
        raise ValueError("coincident tap positions")
    sites = []
    for h in holes.instances:
        entry = (*h.xyz[:2], floor)
        if abs(entry[cross] - center) + holes.drill / 2 >= groove_width / 2:
            raise ValueError("clearance hole does not lie inside the groove floor")
        match = _one((p for p in remaining if dist(p, entry) <= _EPS), "aligned tap at " + str(entry))
        remaining.remove(match)
        sites.append(dict(plate="Base", tap="Post", entry_mm=entry, inward=_axis(2, z),
                          drill_diameter_mm=taps.drill, drill_depth_mm=taps.depth,
                          clearance_diameter_mm=holes.drill, web_mm=web, seat_diameter_mm=diameter,
                          seat_depth_mm=depth))
    groove_ref, post_ref = request.groove + ".width", "overall_" + request.post_width_axis
    post_width = (column.profile.data["width"], column.profile.data["height"], column.thickness)[wi]
    findings = check_part(base) + check_part(column)
    inputs = dict(**_limits(seat, base, groove_ref, groove_width, "groove", frame_left_mm, findings),
                  **_limits(post, column, post_ref, post_width, "post", frame_left_mm, findings),
                  offset_bound_mm=request.offset_bound_mm, min_side_gap_mm=request.min_side_gap_mm,
                  max_total_gap_mm=request.max_total_gap_mm)
    fit = run("groove_fit", inputs)
    bindings = groove_drawing_bindings(sheet_names[0], groove_ref, sheet_names[1], post_ref)
    issues = list(fit["result"]["failures"])
    if any(finding["severity"] == "error" for finding in findings):
        issues.append("part_or_drawing_error")
    if groove_width < post_width:
        issues.append("nominal_model_interference")
    if (holes.drill - taps.nominal) / 2 <= request.offset_bound_mm:
        issues.append("insufficient_nominal_shank_clearance")
    explicit_depth = any(getattr(f, "name", None) == taps.name and getattr(f, "thread_depth", None) is not None
                         for f in post.part.features)
    if request.cross_position is not None and not explicit_depth:
        raise ValueError("cross position requires an explicit blind thread depth")
    if screws is not None and not explicit_depth:
        raise ValueError("screw screening requires an explicit blind thread depth")
    cross_webs = tap_cross_webs(column, taps, min_web_mm=request.min_cross_web_mm,
                                position=request.cross_position,
                                pilot_error_mm=screws.pilot_depth_error_mm if screws else 0.,
                                thread_error_mm=screws.thread_depth_error_mm if screws else 0.)
    cross_webs["explicit_thread_depth"] = explicit_depth
    if any(row["status"] != "separate" for row in cross_webs["pairs"]):
        issues.append("post_cross_web_conflict")
    if (cross_webs["position_missing"] or
            (request.min_cross_web_mm is not None and
             (not explicit_depth or cross_webs["unchecked"] or not cross_webs["pairs"]))):
        issues.append("post_cross_web_unverified")
    extra = {"post_cross_webs": cross_webs}
    floor_low, floor_high = (Decimal(str(v)) for v in cut.get("floor_thickness_tolerance", (0., 0.)))
    seat_low, seat_high = (Decimal(str(v)) for v in holes.counterbore_depth_tolerance or (0., 0.))
    web_low, web_high = floor_low - seat_high, floor_high - seat_low
    nominal_web = Decimal(str(base.thickness)) - Decimal(str(cut["depth"])) - Decimal(str(depth))
    if nominal_web + web_low <= 0:
        issues.append("web_breakthrough_at_limits")
    if holes.counterbore_depth_tolerance is not None or "floor_thickness_tolerance" in cut:
        extra["web_limits"] = dict(nominal_mm=float(nominal_web), min_mm=float(nominal_web+web_low),
                                   max_mm=float(nominal_web+web_high),
                                   required_grip_error_mm=float(max(abs(web_low), abs(web_high))),
                                   both_limits_explicit=holes.counterbore_depth_tolerance is not None
                                   and "floor_thickness_tolerance" in cut)
    for label, nominal, limits in (("thread", taps.thread_depth, taps.thread_depth_tolerance),
                                   ("pilot", taps.depth, taps.pilot_depth_tolerance)):
        if limits is None:
            continue
        low, high = map(lambda v: Decimal(str(v)), limits)
        required = max(abs(low), abs(high))
        extra[label + "_depth_limits"] = dict(min_mm=float(Decimal(str(nominal)) + low),
                                              max_mm=float(Decimal(str(nominal)) + high),
                                              required_error_mm=float(required))
        if screws is not None and Decimal(str(getattr(screws, label + "_depth_error_mm"))) < required:
            raise ValueError(f"{label} depth error must cover the drawing deviations")
    if tooling is not None and screws is None:
        raise ValueError("tooling requires screw candidates")
    if screws is not None:
        if Decimal(str(screws.grip_error_mm)) < max(abs(web_low), abs(web_high)):
            raise ValueError("grip error must cover the specified groove floor and counterbore depth deviations")
        if Decimal(str(screws.recess_allowance_mm)) < max(abs(seat_low), abs(seat_high)):
            raise ValueError("recess allowance must cover the counterbore depth deviations")
        joint = _screw_joint(screws, request, seat, post, taps, sites, tooling)
        if tooling is None:
            result = plan_counterbore_joint(joint)
        else:
            result, tools = screen_socket_pairs(joint, tooling)
            if tooling.alternate_follow_mm:
                extra["follow_comparison"] = compare_strokes(joint, tooling, issues)
            extra["tooling"] = tools
            if tools is not None:
                if tools["selected"] is None:
                    issues.append("no_compatible_driver")
                if issues:
                    tools["trial"] = None
                    tools.pop("withdrawal", None)
        result["request"] = joint.model_dump(mode="json")
        extra["screws"] = result
        if result["selected"] is None:
            issues.append("no_compatible_screw")
        if issues:
            result["trial"] = None
    assembly = None
    if not issues:
        spec = AssemblySpec(name=request.name, part_no=request.part_no, title=request.title,
                            components=[dict(id="Base", source="part:" + base.name, place=dict(mode="fixed")),
                                        dict(id="Post", source="part:" + column.name,
                                             place=dict(mode="fixed", offset=offset, rotate=angles))],
                            mounting_sites=sites)
        assembly = spec.model_dump(mode="json")
    return dict(assembly=assembly, issues=issues, findings=findings, fit=fit, trial_only=True, **extra,
                calculation=dict(kind="groove_fit", params=inputs,
                                 parameter_bindings={k: v.model_dump() for k, v in bindings.items()}))
