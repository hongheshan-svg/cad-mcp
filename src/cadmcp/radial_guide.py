"""Adapt a radial bridge to a co-registered guide block and rail STEP pair."""
import math
from typing import Literal

from pydantic import Field

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir.common import Strict
from .learn.tripod import Distance
from .learn.guide_travel import GuideReadback, match_guide_trial


class RadialGuide(Strict):
    readback: GuideReadback | None = None
    assembly_no: Label | None = None
    contact_records: dict[Literal["early", "late"], GuideReadback] | None = Field(
        default=None, min_length=1, description="已保存的早触或晚触位置诊断装配及同版精确干涉记录")
    contact_trial_no: Label | None = Field(default=None, description="已复核定心试装的两端诊断图号前缀，后缀 -E 和 -L")
    candidate: Label
    basis: Label
    block: RouteExport
    rail: RouteExport
    bore_mm: Distance = Field(description="滑块 STEP 光滑圆柱孔直径，另核螺纹规格和有效牙深")
    end_gap_mm: Distance = Field(description="滑块到导轨两端的最小留量，含止挡和位置误差")
    increment_mm: Distance = Field(description="导轨内端径向安装步距")
    hole_clearance_mm: Distance = Field(description="接板孔相对滑块圆柱孔的最小直径增量，含位置偏差")


def adapt_slide(request, study, solids):
    from .learn.rest_slide import block_pattern
    from .learn.step_pair import _bounds

    if (request.candidate not in study.candidates or not study.candidates[request.candidate].bridge
            or request.block.native_sha256 == request.rail.native_sha256
            or request.block.sha256 == request.rail.sha256):
        raise ValueError("use a bridge candidate and two different registered guide components")
    old = study.candidates[request.candidate].bridge
    pattern = block_pattern(solids["block"], request.bore_mm)
    pitches = dict(drive_pitch_mm=pattern["half_x_mm"]*2, drive_rows_mm=pattern["half_z_mm"]*2)
    new = old.model_copy(update=pitches)
    report = dict(basis=request.basis, pattern=pattern, measured_pitches=pitches,
                  original_pitches=dict(drive_pitch_mm=old.drive_pitch_mm, drive_rows_mm=old.drive_rows_mm),
                  refit_required=(old.drive_pitch_mm, old.drive_rows_mm) != tuple(pitches.values()),
                  rail_bounds_mm=_bounds(solids["rail"]), issues=[], continuous_motion_verified=False,
                  thread_verified=False, drive_selected=False, production_release=False,
                  sources={k: getattr(request, k).model_dump(exclude={"native", "step"}) for k in ("block", "rail")})
    return new, report


def place_rail(request, b, guide, bridge, solids, plate=None):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    from .jaw_bridge import drive_shift
    from .learn.step_pair import _common, _mounted

    block, rail = solids["block"], solids["rail"]
    issues = guide["issues"]
    pattern = guide["pattern"]
    lo, hi = pattern["bounds_mm"]
    low, high = guide["rail_bounds_mm"]
    length = high[2]-low[2]
    half = max(abs(low[0]), abs(high[0]))
    width = max(abs(lo[0]), abs(hi[0]))
    error, gap = b.envelope_error_mm, b.clearance_mm
    end, grid = request.end_gap_mm, request.increment_mm
    outer = b.open_row_radius_mm+hi[2]
    inner = b.open_row_radius_mm-b.stroke_upper_mm+lo[2]
    limit = b.radial_limit_mm-(b.relief.reserve_mm if b.relief else 0)
    # Adjacent identical rails are quarter turns about the central axis.
    near = max(outer+end-length, half+2*error+gap/math.sqrt(2))
    far = min(inner-end, math.sqrt(max(0., limit**2-(half+error)**2))-error-length)
    if not math.isfinite(near/grid) or not math.isfinite(far/grid):
        raise ValueError("guide mounting increment is too small")
    first, last = math.ceil(near/grid), math.floor(far/grid)
    guide.update(inner_end_window_mm=[near, far], rail_length_mm=length,
                 block_sweep_mm=[inner, outer], required_end_gap_mm=end)
    if b.drill_mm-request.bore_mm < request.hole_clearance_mm-1e-9:
        issues.append("pilot_clearance")
    if pattern["face_y_mm"]-high[1] < gap+2*error or half <= 0 or length <= 0:
        issues.append("rail_frame")
    # The projected block and the neighbouring moving plate can
    # meet at the same elevation. Separate their swept footprints.
    if (inner-bridge["width_mm"]/2-2*error < gap
            and bridge["inner_radius_mm"]-width-error < gap):
        issues.append("adjacent_bridge_block")
    if (inner-width-2*error)*math.sqrt(2) < gap or inner-half-2*error < gap:
        issues.append("adjacent_block")
    if math.hypot(outer+error, width+error) > limit:
        issues.append("block_radius")
    if first > last:
        issues.append("rail_window")
    if issues:
        return
    # Centre the available end margins subject to rail crossings and the grid.
    start = min(last, max(first, round((inner+outer-length)/(2*grid))))*grid
    rail_z = start-low[2]
    guide.update(inner_end_mm=start, outer_end_mm=start+length, end_gaps_mm=[inner-start, start+length-outer],
                 adjacent_rail_gap_mm=math.sqrt(2)*(start-half-2*error),
                 rail_to_plate_gap_mm=pattern["face_y_mm"]-high[1], samples=[])
    from .learn.guide_travel import check_guide_travel

    initial = b.open_row_radius_mm-rail_z
    sweep = check_guide_travel(block, rail, initial, initial-b.stroke_upper_mm, end)
    guide["travel"] = sweep
    guide["samples"] = [dict(s, travel_mm=b.stroke_upper_mm*i/4) for i, s in enumerate(sweep["samples"])]
    if not sweep["continuous_nonpenetration"]:
        issues.append({"sample_gap": "guide_contact", "sample_overlap": "guide_overlap"}.get(
            sweep["status"], "guide_travel_unresolved"))
    if plate is None:
        return

    # The block's +Y face meets the plate's Z=0 face. Local +Z of
    # the block becomes radial +Y. Negate X to keep a proper rotation.
    y = drive_shift(bridge)-bridge["span_mm"]/2
    frame = [[-1, 0, 0, 0], [0, 0, 1, y], [0, 1, 0, -pattern["face_y_mm"]]]
    mounted = _mounted(block, frame)
    query = BRepExtrema_DistShapeShape(plate, mounted)
    if not query.IsDone() or query.InnerSolution() or not query.NbSolution():
        raise ValueError("indeterminate guide-to-plate contact")
    overlap = _common(plate, mounted)
    if not 0 <= overlap <= 1e-6 or not 0 <= query.Value() <= 1e-6:
        issues.append("plate_contact")
    guide["plate_check"] = dict(plate_from_block_mm=frame, gap_mm=query.Value(), overlap_mm3=overlap,
                                virtual_only=True, axes_mm=[[x, y+offset] for x in (-pattern["half_x_mm"],
                                pattern["half_x_mm"]) for offset in (-pattern["half_z_mm"], pattern["half_z_mm"])])


def guide_trial(capture, grip, guide, bridge, alignment, b):
    """Fixed nominal contact pose. All five native files must be staged unmodified."""
    from pathlib import Path

    from .ir import AssemblySpec, DrawingSpec

    request = grip.guide
    parts = dict(Cup=capture.cup, Pad=capture.finger, Bridge=grip.bridge_capture.export,
                 Block=request.block, Rail=request.rail)
    files = {k: Path(ref.native).name for k, ref in parts.items()}
    if len({name.casefold() for name in files.values()}) != len(files):
        raise ValueError("guide trial requires five distinct file names")
    if request.assembly_no.casefold() == b.part_no.casefold():
        raise ValueError("distinct bridge and assembly identifiers required")
    positions = alignment["capture_check"]["occurrences"]
    base, = [p["origin_mm"] for p in positions if p["role"] == "cup"
             and p["station"] == alignment["pose"]["station"]]
    pads = {p["name"]: p["origin_mm"] for p in positions if p["role"] == "finger"}
    items = []

    def add(key, index, xyz, angles):
        items.append(dict(id=f"{key}{index}", source="file:"+files[key],
                          place=dict(mode="fixed", offset=xyz, rotate=angles)))

    add("Cup", 1, [0, 0, 0], [0, 0, 0])
    rail_r = guide["inner_end_mm"]-guide["rail_bounds_mm"][0][2]
    closed = None
    for i, pose in enumerate(bridge["capture_check"]["poses"], 1):
        point = pads[pose["pad"]]
        x, y, z = [u-v for u, v in zip(point, base, strict=True)]
        angle = round(math.degrees(math.atan2(-x, y))/90)*90
        dx, dy = round(-math.sin(math.radians(angle))), round(math.cos(math.radians(angle)))
        frame = pose["transform_mm"]
        position = [frame[k][3]-base[k] for k in range(3)]
        block_r = math.hypot(x, y)-bridge["span_mm"]
        travel = b.open_row_radius_mm-block_r
        if (not -1e-6 <= travel <= b.stroke_upper_mm+1e-6
                or (closed is not None and abs(closed-travel) > 1e-6)):
            raise ValueError("centered block travel outside the common range")
        closed = travel
        add("Pad", i, [x, y, z], [0, 0, 90 if dx else 0])
        add("Bridge", i, position, [0, 180, angle])
        for role, radius in (("Block", block_r), ("Rail", rail_r)):
            add(role, i, [dx*radius, dy*radius, position[2]+guide["pattern"]["face_y_mm"]], [-90, 0, angle])
    spec = AssemblySpec(name="RadialTrial", title="四向导轨定心试装", part_no=request.assembly_no, components=items)
    sheet = DrawingSpec(model=spec.name, sheet="A2", sections="none", bom_table=True, balloon_view="top",
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                        title_block=dict(revision=b.revision),
                        notes=["仅核定心位置，禁止投产及起吊。", "驱动、支架及紧固件未示。",
                               "四组导轨径向布置，运动及承载另验。"]).for_ai()
    return dict(assembly=spec.model_dump(mode="json"), drawing=sheet.planning_payload(),
                files={files[k]: dict(sha256=v.native_sha256, configuration=v.configuration)
                       for k, v in parts.items()}, centered_travel_mm=closed, native_executed=False)


def verify_guide_trial(trial, readback, structure, check):
    matches, digest = match_guide_trial(trial, readback, structure, check)
    if check["count"]:
        raise ValueError("guide assembly has interference")
    return dict(matched=True, occurrences=matches, assembly_sha256=digest, exact_interferences=0,
                static_only=True, motion_authorized=False, production_release=False)


def contact_trials(guide, stop, number, stroke):
    """Reposition each moving group relative to the verified centered pose.

    Nominal parts only. Deliberate overclosure on the late trial is a diagnostic.
    """
    from copy import deepcopy

    from .ir import AssemblySpec, DrawingSpec

    trial = guide["trial"]
    center = trial["centered_travel_mm"]
    low, high = stop["contact_mm"]
    if not 0 < low < center < high <= stroke or not guide["readback"]["matched"]:
        raise ValueError("expected two distinct diagnostic positions within the checked travel")
    if not all(guide["sweep"][k]["nominal_nonpenetration"] for k in ("centered_cup", "no_cup")):
        raise ValueError("resolve the independent sweep checks before generating contact trials")
    output = {}
    for label, name, suffix, travel in (("early", "ContactEarly", "-E", low),
                                        ("late", "ContactLate", "-L", high)):
        spec = deepcopy(trial["assembly"])
        if (number+suffix).casefold() == spec["part_no"].casefold():
            raise ValueError("use distinct identifiers for contact trials")
        spec.update(name=name, part_no=number+suffix,
                    title="定心接触前试装" if label == "early" else "过闭合干涉复核")
        by_id = {c["id"]: c["place"] for c in spec["components"]}
        for i in "1234":
            x, y, _ = by_id["Block"+i]["offset"]
            axis = [round(x/math.hypot(x, y)), round(y/math.hypot(x, y)), 0]
            for role in ("Pad", "Bridge", "Block"):
                p = by_id[role+i]
                p["offset"] = [v+u*(center-travel) for v, u in zip(p["offset"], axis, strict=True)]
        assembly = AssemblySpec(**spec)
        row = output[label] = dict(assembly=assembly.model_dump(mode="json"), files=trial["files"],
                                   travel_mm=travel, nominal_radial_gap_mm=center-travel,
                                   diagnostic_only=True, motion_authorized=False, production_release=False)
        if label == "early":
            drawing = DrawingSpec(**(trial["drawing"] | dict(model=name, title_block=dict(revision="01"), notes=[
                "仅核名义位置，禁止投产及起吊。",
                f"单指内移{travel:.6f}，名义径向余隙{center-travel:.6f}。",
                "仅示定心后早触边界，不能用作停止设定。"])))
            row["drawing"] = drawing.for_ai().planning_payload()
    return output


def verify_contact_trial(trial, record, evidence, cup, pad):
    """Compare all observed pairs, including a deliberately interfering trial."""
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    from .ir.assembly_resolve import matmul, rotate_xyz, translate
    from .learn.step_pair import _common, _mounted

    check = evidence["interference"]
    names, digest = match_guide_trial(trial, record, evidence["structure"], check)
    roles = {v: k for k, v in names.items()}
    measured = {}
    for item in check["interferences"]:
        pair = sorted(roles[name] for name in item["components"])
        v = item["volume_mm3"]
        if (len(pair) != 2 or pair[0] != "Cup1" or not pair[1].startswith("Pad")
                or type(v) not in (float, int) or not math.isfinite(v) or v <= 0):
            raise ValueError("unexpected interference in the contact trial")
        measured[pair[1]] = measured.get(pair[1], 0.)+v

    step, gaps = {}, {}
    for component in trial["assembly"]["components"]:
        key = component["id"]
        if key.startswith("Pad"):
            p = component["place"]
            frame = matmul(translate(*p["offset"]), rotate_xyz(*p["rotate"]))
            mounted = _mounted(pad, frame[:3])
            step[key] = _common(mounted, cup)
            distance = BRepExtrema_DistShapeShape(mounted, cup)
            if (not distance.IsDone() or not distance.NbSolution()
                    or not math.isclose(distance.Value(), max(0., trial["nominal_radial_gap_mm"]), abs_tol=1e-6)):
                raise ValueError("nominal contact gap differs from the pad and cup geometry")
            gaps[key] = distance.Value()
    expected = set(step) if trial["nominal_radial_gap_mm"] < 0 else set()
    if (set(measured) != expected or {k for k, v in step.items() if v > 0} != expected
            or not all(math.isclose(measured[k], step[k], abs_tol=1e-5, rel_tol=1e-5) for k in expected)):
        raise ValueError("contact trial disagrees with the expected nominal pad overlaps")
    return dict(assembly_sha256=digest, occurrences=names, native_overlap_mm3=measured,
                step_overlap_mm3=step, step_gap_mm=gaps, interference_detected=bool(measured), static_only=True,
                production_release=False, motion_authorized=False)


def trial_travel(trial, readback, travel, solids):
    """Screen every pair on a fixed centered cup and separately without it."""
    from itertools import combinations

    from .ir.assembly_resolve import matmul, rotate_xyz, translate
    from .learn.step_pair import _bounds, _common, _mounted

    center = trial["centered_travel_mm"]
    start, stop = travel["relative_z_mm"]
    stroke = start-stop
    places = {c["id"]: c["place"] for c in trial["assembly"]["components"]}
    expected = {"Cup1"} | {k+str(i) for k in ("Pad", "Bridge", "Block", "Rail") for i in range(1, 5)}
    if (set(places) != expected or not readback["matched"] or set(readback["occurrences"]) != expected
            or not travel["continuous_nonpenetration"] or not 0 <= center <= stroke):
        raise ValueError("expected the verified four-guide trial and its complete travel interval")
    frames = {k: matmul(translate(*p["offset"]), rotate_xyz(*p["rotate"]))[:3] for k, p in places.items()}
    shapes = {k: _mounted(solids[k[:-1]], f) for k, f in frames.items()}
    axes = {}
    for i in "1234":
        rail, block = frames["Rail"+i], frames["Block"+i]
        axis = [round(row[2]) for row in rail]
        if (sum(map(abs, axis)) != 1 or axis[2] or
                any(abs(r[2]-u) > 1e-10 or math.dist(b[:3], r[:3]) > 1e-10
                    or abs(b[3]-r[3]-u*(start-center)) > 1e-7
                    for b, r, u in zip(block, rail, axis, strict=True))):
            raise ValueError("trial block and rail do not share the checked translation axis")
        axes[i] = axis
    if len(set(map(tuple, axes.values()))) != 4:
        raise ValueError("expected four distinct radial axes")

    def group(k):
        return None if k.startswith(("Cup", "Rail")) else k[-1]

    bounds = {k: _bounds(v) for k, v in shapes.items()}

    def envelope(k, limit):
        lo, hi = bounds[k]
        if not group(k):
            return lo, hi
        direction = axes[group(k)]
        return [[v+choose(u*center, u*(center-limit)) for u, v in zip(direction, side, strict=True)]
                for side, choose in ((lo, min), (hi, max))]

    def screen(names, limit):
        boxes = {k: envelope(k, limit) for k in names}
        evidence = dict(rigid=[], guide=[], pad_contact=[], separated=[], unresolved=[])
        for a, b in combinations(sorted(names), 2):
            pair = [a, b]
            if group(a) == group(b):
                # Same transform throughout. Native exact check covers this pair.
                evidence["rigid"].append(pair)
            elif a.startswith("Block") and b == "Rail"+a[-1]:
                evidence["guide"].append(pair)
            elif a == "Cup1" and b.startswith("Pad"):
                # Outward normal support at the end pose. The entire approach
                # is on the exterior side of the same supporting plane.
                direction = axes[b[-1]]
                j = next(j for j, u in enumerate(direction) if u)
                gap = (bounds[b][0][j]-bounds[a][1][j] if direction[j] > 0
                       else bounds[a][0][j]-bounds[b][1][j])
                evidence["pad_contact" if abs(gap) <= 1e-7 else "unresolved"].append(pair)
            else:
                x, y = boxes[a], boxes[b]
                gap = max(max(x[0][j]-y[1][j], y[0][j]-x[1][j]) for j in range(3))
                evidence["separated" if gap > 1e-7 else "unresolved"].append(pair)
        return dict(travel_mm=[0, limit], pairs=sum(map(len, evidence.values())),
                    nominal_nonpenetration=not evidence["unresolved"], **evidence)

    approach = screen(expected, center)
    empty = screen(expected-{"Cup1"}, stroke)
    overlaps = {}
    if stroke > center:
        for i, direction in axes.items():
            shifted = _mounted(shapes["Pad"+i], translate(*(u*(center-stroke) for u in direction))[:3])
            overlaps["Pad"+i] = _common(shifted, shapes["Cup1"])
    return dict(assembly_sha256=readback["assembly_sha256"], centered_cup=approach, no_cup=empty,
                beyond_center_mm=stroke-center, full_stop_cup_overlap_mm3=overlaps,
                force_limit_required=True, motion_authorized=False, production_release=False)
