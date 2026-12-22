"""Derive a U-shaped clearance gauge from a mounted hexagon and test radial access."""
import math
from typing import Annotated, Literal

from pydantic import Field

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import DrawingSpec, PartSpec
from .ir.assembly_resolve import euler_xyz, invert_rigid, matmul, translate
from .ir.common import Strict
from .jaw_contact import _difference, _patch
from .jaw_fit import _each
from .learn.guide_travel import GuideReadback
from .learn.step_pair import _bounds, _mounted
from .learn.translation import _distance

Size = Annotated[float, Field(gt=0, le=2000, allow_inf_nan=False)]
EPS = 1e-5


class GaugeTrial(Strict):
    angle_deg: float = Field(ge=0, lt=360, allow_inf_nan=False)
    readback: GuideReadback | None = None


class GaugeSize(Strict):
    basis: Label
    part_no: Label
    material: Label
    thickness_mm: Size
    width_mm: Size
    length_mm: Size
    opening_allowance_mm: Size
    nose_mm: Size
    throat_mm: Size
    required_land_mm: Size
    withdrawal_mm: Size
    clearance_mm: Size
    saved: RouteExport | None = None


class WrenchCandidate(Strict):
    source: Label
    size_mm: Size
    thickness_mm: Size
    width_mm: Size
    length_mm: Size
    price: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class PairedTrial(Strict):
    rod_deg: float = Field(ge=0, lt=360, allow_inf_nan=False)
    nut_deg: float = Field(ge=0, lt=360, allow_inf_nan=False)
    readback: GuideReadback | None = None


class NutTurn(Strict):
    """Single-start thread hypothesis. Engagement minima apply throughout the turn."""
    basis: Label
    hand: Literal["right", "left"]
    backoff_deg: float = Field(gt=0, le=90, allow_inf_nan=False)


class Counterhold(GaugeSize):
    rod_grip_mm: Size
    nut_grip_mm: Size
    grip_radius_mm: Size
    currency: Label
    candidates: dict[Label, WrenchCandidate] = Field(min_length=1, max_length=64)
    low: PairedTrial | None = None
    high: PairedTrial | None = None
    turn: NutTurn | None = None


class LocknutAccess(GaugeSize):
    swing_deg: float = Field(gt=0, le=90, allow_inf_nan=False)
    low: GaugeTrial | None = None
    high: GaugeTrial | None = None
    counterhold: Counterhold | None = None


def _flats(nut, yz, *, rod=False):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    flats = []
    for obj in _each(nut, TopAbs_FACE):
        face = TopoDS.Face(obj)
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        nx, ny, nz = plane.Axis().Direction().Coord()
        if abs(abs(nx)-1) < 1e-10:
            continue
        if abs(nx) > 1e-8:
            if rod:  # Sloped runouts beside the working faces.
                continue
            raise ValueError("expected axial locknut flats")
        if face.Orientation() == TopAbs_REVERSED:
            ny, nz = -ny, -nz
        p = plane.Location()
        radius = (p.Y()-yz[0])*ny+(p.Z()-yz[1])*nz
        angle = (math.degrees(math.atan2(nz, ny))+90) % 360
        flats.append((round(angle, 7) % 360, radius, face))
    flats.sort(key=lambda f: f[0])
    if rod:
        if (len(flats) != 2 or flats[0][1] <= 0 or abs(flats[0][1]-flats[1][1]) > EPS
                or abs(flats[1][0]-flats[0][0]-180) > EPS):
            raise ValueError("need one symmetric pair of opposed rod flats")
        return round(2*flats[0][1], 6), flats
    if (len(flats) != 6 or flats[0][1] <= 0
            or any(abs(a-flats[0][0]-i*60) > EPS or abs(r-flats[0][1]) > EPS
                   for i, (a, r, _) in enumerate(flats))):
        raise ValueError("need six concentric regular hexagon flats")
    return round(2*flats[0][1], 6), flats


def _spec(q, opening, *, rod=False):
    params = dict(Width=q.width_mm, Length=q.length_mm, Thickness=q.thickness_mm,
                  Opening=opening, Depth=q.throat_mm+q.nose_mm)
    part = PartSpec(name="CounterGauge" if rod else "AccessGauge", part_no=q.part_no,
                    title="杆端反扭空间检具" if rod else "锁母空间检具试样",
                    material=q.material, surface_treatment="无", parameters=params,
                    base=dict(type="extrude", thickness="Thickness", profile=dict(shape="polygon", points=[
                        [0, "-Width/2"], ["Length", "-Width/2"], ["Length", "Width/2"], [0, "Width/2"],
                        [0, "Opening/2"], ["Depth", "Opening/2"], ["Depth", "-Opening/2"], [0, "-Opening/2"]])))
    sheet = DrawingSpec(model=part.name, sheet="A3", scale=1., projection="first_angle",
                        views=[dict(type=t) for t in ("front", "top", "left")]+[dict(type="iso", scale=.65)],
                        title_block=dict(designer="AI", revision="T1", Quantity="1"),
                        notes=[("仅核对杆端反扭空间" if rod else "仅核对锁母周边空间")+"，禁止施力、加工或投产。",
                               f"开口宽 {opening:g}，深 {params['Depth']:g}，沿板宽居中，贯通板厚。",
                               f"试验轴心到开口端 {q.nose_mm:g}，位于槽中心线上。",
                               "开口根部圆角、实物公差与工具强度待核。"])
    return dict(part=part.model_dump(mode="json"), drawing=sheet.model_dump(mode="json"))


def _blank(q, opening, extra=0.):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec

    # The exact union for a straight withdrawal extends only the closed end.
    width, jaw = q.width_mm/2, opening/2
    depth, length = q.nose_mm+q.throat_mm, q.length_mm+extra
    poly = BRepBuilderAPI_MakePolygon()
    for x, y in [(0, -width), (length, -width), (length, width), (0, width),
                 (0, jaw), (depth, jaw), (depth, -jaw), (0, -jaw)]:
        poly.Add(gp_Pnt(x, y, 0))
    poly.Close()
    return BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(poly.Wire()).Face(), gp_Vec(0, 0, q.thickness_mm)).Shape()


def _pose(q, origin, angle):
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    frame = [[0., 0., 1., origin[0]], [c, -s, 0., origin[1]], [s, c, 0., origin[2]], [0., 0., 0., 1.]]
    return matmul(frame, translate(-q.nose_mm, 0., -q.thickness_mm/2))


def _land(q, origin, angle, across, face):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.gp import gp_Ax3, gp_Dir, gp_Pln, gp_Pnt

    a = math.radians(angle)
    n = (0., math.sin(a), -math.cos(a))
    p = gp_Pnt(*(x+across*y/2 for x, y in zip(origin, n)))
    plane = gp_Pln(gp_Ax3(p, gp_Dir(*n), gp_Dir(1, 0, 0)))
    t, w = q.thickness_mm/2, q.required_land_mm/2
    pad = BRepBuilderAPI_MakeFace(plane, -t, t, -w, w).Face()
    return _patch([face], [pad])["area_mm2"]


def _swing(q, origin, angle, step, blank, obstacles):
    """Bound distance over whole arcs via chord displacement from each midpoint."""
    radius = math.hypot(max(q.nose_mm, q.length_mm-q.nose_mm), q.width_mm/2)
    # A tool point farther from the axis than the entire obstacle plus the
    # clearance cannot cause a violation at any angle. Only bound the drift
    # of the remaining points. The measured whole-tool gap is still a lower
    # bound for this subset, even when the closest point changes.
    limits = {}
    for name, part in obstacles.items():
        lo, hi = _bounds(part)
        reach = math.hypot(*(max(abs(lo[i]-origin[i]), abs(hi[i]-origin[i])) for i in (1, 2)))
        limits[name] = min(radius, reach+q.clearance_mm+EPS)
    queue = [(angle, angle+step)]
    checks = 0
    while queue:
        a, b = queue.pop()
        mid = (a+b)/2
        chord = 2*math.sin(math.radians(abs(b-a))/4)
        tool = _mounted(blank, _pose(q, origin, mid)[:3])
        split = False
        for name, part in obstacles.items():
            drift = limits[name]*chord
            if checks >= 512:
                return dict(status="unresolved", reason="budget", checks=checks)
            gap, _ = _distance(tool, part, (0., 0., 0.))
            checks += 1
            if gap <= q.clearance_mm:
                return dict(status="blocked", obstacle=name, angle_deg=mid, gap_mm=gap, checks=checks)
            if gap-drift <= q.clearance_mm+EPS:
                if drift < EPS:
                    return dict(status="unresolved", reason="precision", checks=checks)
                split = True
                break
        if split:
            queue.extend([(a, mid), (mid, b)])
    return dict(status="clear", checks=checks)


def _near(q, origin, obstacles, opening):
    """Remove obstacles separated in X or completely inside the central hole of the sweep."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from .learn.step_access import _cylinder

    t = q.thickness_mm/2
    axis = (1., 0., 0.)
    outer = math.hypot(q.length_mm, q.width_mm)
    inner = min(q.throat_mm, opening/2)
    cut = BRepAlgoAPI_Cut(_cylinder(origin, axis, outer, -t, t), _cylinder(origin, axis, inner, -t-1, t+1))
    if not cut.IsDone() or cut.Shape().IsNull() or not BRepCheck_Analyzer(cut.Shape()).IsValid():
        raise ValueError("unable to bound tool rotation")
    result = {}
    for name, part in obstacles.items():
        lo, hi = _bounds(part)
        if max(lo[0]-origin[0]-t, origin[0]-t-hi[0]) > q.clearance_mm+EPS:
            continue
        if _distance(cut.Shape(), part, (0., 0., 0.))[0] <= q.clearance_mm+EPS:
            result[name] = part
    return result


def screen_access(q, nut, yz, obstacles, saved=None, *, withdrawals=None, cover_flats_only=False):
    across, flats = _flats(nut, yz)
    lo, hi = _bounds(nut)
    origin = [(lo[0]+hi[0])/2, *yz]
    height = hi[0]-lo[0]
    opening = across+q.opening_allowance_mm
    issues = []
    report = dict(status="hold", basis=q.basis, across_mm=across, height_mm=height, opening_mm=opening,
                  scope="straight_withdrawal_and_fixed_axial_plane_neighbor_swing",
                  neighbor_clearance_mm=q.clearance_mm, withdrawal_mm=q.withdrawal_mm, swing_deg=q.swing_deg,
                  nut_rotation_verified=False, thread_advance_verified=False,
                  axis_mm=origin, directions=[], issues=issues, checked_neighbors=sorted(obstacles),
                  saved_verified=False, torque_verified=False, production_release=False, motion_authorized=False)
    if q.thickness_mm+2*q.clearance_mm+EPS >= height:
        issues.append("insufficient_axial_room")
    if opening >= 2*across/math.sqrt(3)-EPS or opening >= q.width_mm-EPS:
        issues.append("opening_too_large")
    if (q.throat_mm <= across/math.sqrt(3)+q.clearance_mm+EPS
            or (not cover_flats_only and q.nose_mm <= across/math.sqrt(3)+q.clearance_mm+EPS)
            or q.length_mm <= q.nose_mm+q.throat_mm or q.withdrawal_mm <= q.nose_mm+across/math.sqrt(3)+EPS
            or q.required_land_mm >= across/math.sqrt(3)):
        issues.append("invalid_jaw_reach")
    if issues:
        return report
    blank = _blank(q, opening)
    if saved is not None:
        difference = _difference(blank, saved)
        if difference > EPS:
            raise ValueError("gauge solid differs from the specified U profile")
        report.update(saved_verified=True, difference_mm3=difference)
    report["specs"] = _spec(q, opening)
    swept = {}
    nearby = _near(q, origin, obstacles, opening)
    report["angular_neighbors"] = sorted(nearby)
    lands = [_land(q, origin, a, across, face) for a, _, face in flats]
    for i, (angle, _, _) in enumerate(flats):
        frame = _pose(q, origin, angle)
        travel = q.withdrawal_mm if withdrawals is None else withdrawals[angle]
        if not q.withdrawal_mm <= travel <= 2000:
            raise ValueError("invalid extended withdrawal")
        if travel not in swept:
            swept[travel] = _blank(q, opening, travel)
        movement = _mounted(swept[travel], frame[:3])
        areas = [lands[i], lands[(i+3) % 6]]
        row = dict(angle_deg=angle, land_areas_mm2=areas, issues=[], obstructions=[], swings={},
                   place=dict(offset=[r[3] for r in frame[:3]], rotate=euler_xyz(frame)))
        report["directions"].append(row)
        if withdrawals is not None:
            row["withdrawal_mm"] = travel
        if cover_flats_only:
            # A short open end must still reach past both opposed flats.
            # Measure their actual extent in the gauge frame, including runouts
            # on these faces. Keep the full circumscribed radius at the throat.
            local = invert_rigid(frame)
            span = [_bounds(_mounted(flats[k][2], local[:3])) for k in (i, (i+3) % 6)]
            row["flat_end_reserve_mm"] = min(low[0] for low, _ in span)
            row["flat_root_reserve_mm"] = q.nose_mm+q.throat_mm-max(high[0] for _, high in span)
            if min(row["flat_end_reserve_mm"], row["flat_root_reserve_mm"]) <= q.clearance_mm+EPS:
                row["issues"].append("incomplete_flat_span")
        if any(abs(area-q.required_land_mm*q.thickness_mm) > EPS for area in areas):
            row["issues"].append("incomplete_flats")
        gap, _ = _distance(movement, nut, (0., 0., 0.))
        row["nut_gap_mm"] = gap
        if gap < EPS:
            row["issues"].append("jaw_fouls_nut")
        for name, part in obstacles.items():
            bounds = _bounds(part)
            lower = max(bounds[0][0]-origin[0], origin[0]-bounds[1][0])-q.thickness_mm/2
            if lower > q.clearance_mm+EPS:
                continue
            gap, volume = _distance(movement, part, (0., 0., 0.))
            if gap <= q.clearance_mm+EPS:
                row["obstructions"].append(dict(neighbor=name, gap_mm=gap, swept_common_mm3=volume))
        if row["obstructions"]:
            row["issues"].append("withdrawal_clearance")
        if not row["issues"]:
            row["swings"] = {k: _swing(q, origin, angle, d, blank, nearby)
                             for k, d in (("positive", q.swing_deg), ("negative", -q.swing_deg))}
    report["bidirectional_deg"] = [r["angle_deg"] for r in report["directions"]
                                   if r["swings"] and all(s["status"] == "clear" for s in r["swings"].values())]
    if not report["bidirectional_deg"]:
        issues.append("no_bidirectional_access")
    return report


def gauge_trial(q, key, report, base, gauge, scene, records, overlap, continuous):
    """Check a stationary positive or negative control separately from swept clearance."""
    from copy import deepcopy
    from pathlib import Path
    from .ir import AssemblySpec
    from .learn.step_pair import _common
    from .traverse_bridge import _capture

    request = getattr(q, key)
    if not q.saved or not report["saved_verified"]:
        raise ValueError("reopen and verify gauge before preparing trial")
    selected = [r for r in report["directions"] if abs(r["angle_deg"]-request.angle_deg) < EPS]
    if len(selected) != 1:
        raise ValueError("choose one measured flat direction")
    direction, = selected
    asm, files = deepcopy(base["assembly"]), dict(base["files"])
    name = Path(q.saved.native).name
    if (name.casefold() in {f.casefold() for f in files}
            or q.saved.native_sha256 in {v["sha256"] for v in files.values()}):
        raise ValueError("require an independent gauge file")
    files[name] = dict(sha256=q.saved.native_sha256, configuration=q.saved.configuration)
    asm["components"].append(dict(id="Gauge", source="file:"+name, place=dict(mode="fixed", **direction["place"])))
    asm.update(name="Gauge"+key.title(), title="开口检具静态试装", part_no=q.part_no+"-"+key.upper())
    tool = _mounted(gauge, _pose(q, report["axis_mm"], direction["angle_deg"])[:3])
    volumes = {}
    for label, part in scene.items():
        owner = "Drive" if label == "Rod" or label.startswith("Fixed") else label
        v = _common(tool, part)
        if v > EPS:
            volumes[owner] = volumes.get(owner, 0.)+v
    plan = dict(assembly=AssemblySpec(**asm).model_dump(mode="json"), files=files,
                guide_overlap_mm3=base["guide_overlap_mm3"], rod_intersection_box_mm=base["rod_intersection_box_mm"],
                expected_static_overlap_mm3=volumes, readback=None, production_release=False, status="hold")
    if request.readback:
        result = _capture(plan, request.readback, records, overlap, continuous)
        ids = result["instances"]
        actual = {}
        for hit in result["other_interferences"]:
            pair = list(hit["components"])
            if len(pair) != 2 or ids["Gauge"] not in pair:
                raise ValueError("unexpected interference outside gauge")
            pair.remove(ids["Gauge"])
            actual[pair[0]] = actual.get(pair[0], 0.)+hit["volume_mm3"]
        if (not result["guide_consistent"] or not result["drive_bridge_box_consistent"]
                or not result["drive_bridge_volume_consistent"] or set(actual) != {ids[k] for k in volumes}
                or any(not math.isclose(v, actual[ids[k]], abs_tol=.001, rel_tol=1e-5) for k, v in volumes.items())):
            raise ValueError("static gauge interference differs from trial prediction")
        plan["readback"] = dict(result, gauge_overlap_mm3=actual, static_prediction_matched=True)
    return plan
