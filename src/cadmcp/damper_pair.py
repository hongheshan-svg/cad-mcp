"""Conservative simultaneous access of two coaxial, independently moving gauges."""
import math
from pathlib import Path

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, DrawingSpec
from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, translate
from .ir.common import Strict
from .jaw_contact import _difference
from .learn.guide_travel import GuideReadback, match_guide_trial
from .learn.step_pair import _bounds, _mounted
from .locknut_access import EPS, Size, _flats, _pose


class PairTrial(Strict):
    """Seat-local trial. Center the reference nut at zero, with axis +X and a flat normal +Z."""
    part_no: Label
    nut: RouteExport
    readback: GuideReadback | None = None
    printed_exports: dict[Label, RouteExport] | None = Field(None, min_length=3, max_length=3)

    @model_validator(mode="after")
    def complete(self):
        if self.printed_exports and (not self.readback or set(self.printed_exports) != {"Seat", "Nut", "Gauge"}):
            raise ValueError("printed pair requires readback and all three sources")
        return self


class DamperPair(Strict):
    """Spherical keep-outs at equal initial handle radii. Try symmetric offsets."""
    basis: Label
    rear_deg: float = Field(ge=0, lt=360, strict=True)
    front_deg: float = Field(ge=0, lt=360, strict=True)
    radius_mm: Size
    reach_mm: Size
    step_mm: Size
    steps: int = Field(ge=0, le=64, strict=True)
    trial: PairTrial | None = None


def _sector(origin, angle, half, reach, travel):
    """Enclose every center position including all quadrant extrema."""
    lo, hi = angle-half, angle+half
    angles = [lo, hi, *(90*k for k in range(math.ceil(lo/90), math.floor(hi/90)+1))]
    x, y, z = origin
    points = [(x, y+r*math.cos(math.radians(a)), z+r*math.sin(math.radians(a)))
              for a in angles for r in (reach, reach+travel)]
    return tuple((min(c), max(c)) for c in zip(*points))


def _distance(sector, box):
    return math.hypot(*(max(0., a-d, c-b) for (a, b), c, d in zip(sector, *box, strict=True)))


def _refine(origin, angle, half, reach, travel, solid, target):
    """Bound center-to-solid distance over the full annular sector.

    Distance to a closed solid is 1-Lipschitz. A cell fits in the ball
    around its polar midpoint with radius equal to the farthest corner.
    On exhaustion, fall back to the trivial zero distance bound.
    """
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.gp import gp_Pnt

    from .learn.translation import _gap

    x, y, z = origin
    todo = [(angle, half, reach+travel/2, travel/2)]
    lower = math.inf
    for _ in range(512):
        a, h, r, w = todo.pop()
        t = math.radians(a)
        vertex = BRepBuilderAPI_MakeVertex(gp_Pnt(x, y+r*math.cos(t), z+r*math.sin(t))).Vertex()
        distance = _gap(vertex, solid)
        arc = 2*math.sqrt(r*(r+w))*math.sin(math.radians(h)/2)
        bound = distance-math.hypot(w, arc)
        if bound >= target:
            lower = min(lower, bound)
            if not todo:
                return lower
        elif distance < target:
            return 0.
        elif w > arc:
            todo.extend((a, h, r+sign*w/2, w/2) for sign in (-1, 1))
        else:
            todo.extend((a+sign*h/2, h/2, r, w) for sign in (-1, 1))
    return 0.


def _search(tool, origins, boxes, solids=None):
    p = tool.pair
    angles = p.rear_deg, p.front_deg
    half = tool.swing_deg+tool.phase_error_deg
    travel, radius = tool.withdrawal_mm, p.radius_mm
    spacing = abs(origins[0][0]-origins[1][0])
    if math.dist(origins[0][1:], origins[1][1:]) > EPS:
        raise ValueError("pair needs a common axis")
    delta = abs(math.remainder(angles[0]-angles[1], 360))
    # For any two radii u,v the transverse distance squared equals
    # (u-v)^2 + 4uv sin^2(delta/2). Bound each term independently.
    sine = math.sin(math.radians(max(0., delta-2*half))/2)
    plate = spacing-tool.thickness_mm
    cross = spacing-radius-tool.thickness_mm/2
    rows, refined = [], {}
    for i in range(p.steps+1):
        offset = p.step_mm*i
        a, b = p.reach_mm-offset, p.reach_mm+offset
        if a-radius < tool.throat_mm or b+radius > tool.length_mm-tool.nose_mm:
            if not i:
                raise ValueError("initial grip envelope must fit along solid handle")
            break
        seated = math.hypot(spacing, b-a, 2*math.sqrt(a*b)*math.sin(math.radians(delta)/2))-2*radius
        swept = math.hypot(spacing, max(0., b-a-travel), 2*math.sqrt(a*b)*sine)-2*radius
        for rear, front in ([(a, b), (b, a)] if i else [(a, b)]):
            sectors = [_sector(o, angle, half, reach, travel)
                       for o, angle, reach in zip(origins, angles, (rear, front), strict=True)]
            bounds = {(side, name): _distance(s, box)-radius
                      for side, s in enumerate(sectors) for name, box in boxes.items()}
            raw = min(bounds.values())
            if solids and min(plate, cross, swept) >= tool.clearance_mm+EPS:
                for (side, name), value in bounds.items():
                    if value >= tool.clearance_mm+EPS or name.startswith("box/"):
                        continue
                    reach = (rear, front)[side]
                    cache = (side, name, reach)
                    if cache not in refined:
                        refined[cache] = _refine(origins[side], angles[side], half, reach, travel,
                                                 solids[name], radius+tool.clearance_mm+EPS)-radius
                    bounds[side, name] = max(value, refined[cache])
            clearance, key = min((v, name) for (_, name), v in bounds.items())
            minimum = min(plate, cross, swept, clearance)
            rows.append(dict(rear_mm=rear, front_mm=front, seated_sphere_gap_mm=seated,
                             swept_sphere_lower_mm=swept, obstacle_lower_mm=clearance, obstacle=key,
                             box_lower_mm=raw,
                             lower_mm=minimum, clear=minimum >= tool.clearance_mm+EPS))
        if rows[-1]["clear"] or (i and rows[-2]["clear"]):
            break
    return dict(basis=p.basis, spacing_mm=spacing, plate_gap_mm=plate, cross_lower_mm=cross,
                radius_mm=radius, required_mm=tool.clearance_mm, candidates=rows,
                selected=max((r for r in rows if r["clear"]), key=lambda r: r["lower_mm"], default=None),
                human_access_verified=False, torque_verified=False, motion_authorized=False,
                scope="fixed_axial_planes_independent_swing_and_withdrawal", production_release=False)


def _review(plan, trial, refs, records, load):
    if not records:
        raise ValueError("paired trial requires verified records")
    errors = {}
    if trial.printed_exports:
        for key, original in refs.items():
            final = trial.printed_exports[key]
            name = Path(original.native).name
            if (Path(final.native).name != name or final.configuration != original.configuration
                    or records["structure"]["native_sha256"].get(final.native) != final.native_sha256):
                raise ValueError("printed pair source mismatch")
            before, = load(original, 1)
            after, = load(final, 1)
            errors[key] = _difference(before, after)
            if not errors[key] <= EPS:
                raise ValueError("printed pair geometry changed")
            plan["files"][name]["sha256"] = final.native_sha256
    check = records["interference"]
    matches, digest = match_guide_trial(plan, trial.readback, records["structure"], check)
    if check["count"] != 0:
        raise ValueError("interference in paired gauge assembly")
    return dict(instances=matches, assembly_sha256=digest, differences_mm3=errors,
                static_only=True, interferences=0, production_release=False)


def _trial(tool, origins, nuts, seat, matrix, result, load, records):
    pair = tool.pair
    trial = pair.trial
    refs = dict(Seat=seat, Nut=trial.nut, Gauge=tool.saved)
    if (len({Path(r.native).name.casefold() for r in refs.values()}) != 3
            or len({r.native_sha256 for r in refs.values()}) != 3):
        raise ValueError("need distinct seat, nut and gauge files")
    files = {Path(r.native).name: dict(sha256=r.native_sha256, configuration=r.configuration)
             for r in refs.values()}
    sample, = load(trial.nut, 1)
    # Keep the fixture datum in the principal projection. The handle angle
    # remains visible in the side view, with both occurrences in elevation.
    orient = rotate_xyz(-90, 0, 0)
    frame = matmul(orient, translate(*[-v for v in origins[0]]))
    components, differences = [], {}

    def place(label, role, pose):
        m = matmul(frame, pose)
        components.append(dict(id=label, source="file:"+Path(refs[role].native).name,
                               place=dict(mode="fixed", offset=[r[3] for r in m[:3]], rotate=euler_xyz(m))))

    place("Seat", "Seat", matrix)
    for side, nut, origin, angle in zip(("Rear", "Front"), nuts, origins, (pair.rear_deg, pair.front_deg), strict=True):
        _, flats = _flats(nut, origin[1:])
        align = matmul(translate(*origin), rotate_xyz(flats[0][0], 0, 0))
        differences[side] = _difference(_mounted(sample, align[:3]), nut)
        if not differences[side] <= EPS:
            raise ValueError("reference nut does not match installed nut")
        place(side+"Nut", "Nut", align)
        place(side+"Gauge", "Gauge", _pose(tool, origin, angle))
    asm = AssemblySpec(name="TwinGauge", title="双锁母检具空间试装", part_no=trial.part_no, components=components)
    choice = result["selected"]
    sheet = DrawingSpec(model=asm.name, sheet="A2", scale=1.5,
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")], sections="none",
                        bom_table=True, balloons=True, balloon_view="front",
                        title_block=dict(designer="AI", revision="T1"), notes=[
                            "仅供离机空间复核，禁止加工、施力或驱动设备。",
                            "只示座、锁母外形与检具。试样材料待核。",
                            f"名义检具净距 {result['plate_gap_mm']:.3f} mm，锁紧角待核。",
                            f"球形占位 R{pair.radius_mm:g}，距轴后 {choice['rear_mm']:g}、前 {choice['front_mm']:g} mm。",
                            "占位球未入装配。实际握持和螺纹进给需另验。"])
    plan = dict(assembly=asm.model_dump(mode="json", exclude_none=True),
                drawing=sheet.model_dump(mode="json", exclude_none=True), files=files,
                nut_differences_mm3=differences, production_release=False)
    if trial.readback:
        plan["review"] = _review(plan, trial, refs, records, load)
    return plan


def screen_pair(tool, report, evidence, rear, front, obstacles, parts, load, records):
    origins = []
    for side, angle in (("rear", tool.pair.rear_deg), ("front", tool.pair.front_deg)):
        row = report["nuts"][side]
        if angle not in row["phase_clear_deg"]:
            raise ValueError("pair needs two individually proven directions")
        origins.append(row["axis_mm"])
    solids = dict(obstacles, rear=rear, front=front)
    result = _search(tool, origins, {k: _bounds(v) for k, v in solids.items()}, solids)
    if result["selected"] and tool.pair.trial:
        matrix = matmul(evidence.reference_frame_mm, parts[evidence.seat.path][2])
        result["trial"] = _trial(tool, origins, (rear, front), evidence.seat.source, matrix, result, load, records)
    return result
