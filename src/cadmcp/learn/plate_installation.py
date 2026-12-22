"""Verify support, straight access and in-plane travel against registered solids."""
from collections import deque
from itertools import combinations
import base64
import hashlib
import math

from ..ir import PartSpec
from ..ir.assembly_resolve import invert_rigid, matmul, translate
from ..ir.resolve import resolve_part
from ..plate_installation import resized
from .adjustable_plate import _check_mouths, plate_body
from .bench_export import _roundtrip
from .locator_walls import _items, _profile
from .pad_support import _area, _boolean
from .port_body import _residual
from .step_pair import _bounds, _common, _mounted, _read, _volume
from .translation import _box_gap, _distance

_EPS = 1e-6


def _hull(vertices):
    points = sorted(set([(0., 0.), *vertices]))
    if len(points) <= 2:
        return points

    def chain(items):
        result = []
        for x, y in items:
            while len(result) >= 2:
                (a, b), (u, v) = result[-2:]
                if (u-a)*(y-b) > (x-a)*(v-b):
                    break
                result.pop()
            result.append((x, y))
        return result[:-1]
    return chain(points)+chain(reversed(points))


def _sweep(plate, obstacle, hull, gap, budget):
    """A centre separation minus the cell radius bounds the entire triangle."""
    checks = {}
    moving_box, fixed_box = _bounds(plate), _bounds(obstacle)

    def sample(pt):
        if pt not in checks:
            if len(checks) >= budget:
                return None
            offset = (*pt, 0.)
            lower = _box_gap(moving_box, fixed_box, offset, offset)
            if lower > gap+max(math.hypot(*v) for v in hull)+_EPS:
                checks[pt] = (lower, 0.)
            else:
                checks[pt] = _distance(plate, obstacle, offset)
        return checks[pt]

    # Inspect extreme poses first so a nominal touch cannot hide penetration.
    for pt in [*hull, (0., 0.)]:
        if sample(pt) is None:
            return dict(status="unresolved", reason="budget", samples=len(checks))
    cells = deque((hull[0], a, b) for a, b in zip(hull[1:], hull[2:]))
    if len(hull) < 3:
        cells.append(tuple(hull))
    bound = math.inf
    while cells:
        pt, (d, v) = min(checks.items(), key=lambda kv: (kv[1][0], -kv[1][1]))
        if d <= gap+_EPS:
            return dict(status="blocked", at_mm=pt, gap_mm=d, overlap_mm3=v, samples=len(checks))
        cell = cells.popleft()
        mid = tuple(sum(col)/len(cell) for col in zip(*cell))
        radius = max(math.dist(mid, p) for p in cell)
        pair = sample(mid)
        if pair is None:
            return dict(status="unresolved", reason="budget", samples=len(checks))
        d, v = pair
        if d <= gap+_EPS:
            return dict(status="blocked", at_mm=mid, gap_mm=d, overlap_mm3=v, samples=len(checks))
        if d-radius-_EPS > gap:
            bound = min(bound, d-radius-_EPS)
            continue
        if radius <= _EPS:
            return dict(status="unresolved", reason="precision", samples=len(checks))
        a, b = max(combinations(cell, 2), key=lambda seg: math.dist(*seg))
        half = tuple((x+y)/2 for x, y in zip(a, b))
        for end in (a, b):
            cells.append(tuple(half if p == end else p for p in cell))
    return dict(status="clear", separation_lower_mm=bound, samples=len(checks))


def _faces(shape, sign):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    for face in _items(shape, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != GeomAbs_Plane:
            continue
        plane = surf.Plane()
        normal = plane.Axis().Direction().Z()
        if (face.Orientation() == TopAbs_REVERSED) == plane.Direct():
            normal *= -1
        if sign*normal > 1-1e-10 and max(abs(pt[2]) for pt in _bounds(face)) < _EPS:
            yield face


def _projecting_parts(shape, sign):
    """Only the intended mating plane is exempt. Retain every projecting solid."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.gp import gp_Pnt

    low, high = _bounds(shape)
    start, end = (low[2]-1., 0.) if sign == 1 else (0., high[2]+1.)
    if (low[2] >= -_EPS if sign == 1 else high[2] <= _EPS):
        return []
    box = BRepPrimAPI_MakeBox(gp_Pnt(low[0]-1, low[1]-1, start), gp_Pnt(high[0]+1, high[1]+1, end))
    cropped = _boolean(BRepAlgoAPI_Common(shape, box.Shape()))
    pieces = list(_items(cropped, TopAbs_SOLID, "Solid"))
    if not pieces:
        raise ValueError("unresolved support protrusion")
    return pieces


def _perimeter(face):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.LinearProperties_s(face, props)
    length = props.Mass()
    if not math.isfinite(length) or length <= 0:
        raise ValueError("invalid bearing face perimeter")
    return length


def _contact(plate_face, faces, radius, minimum):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    area = sum(_area(_boolean(BRepAlgoAPI_Common(plate_face, face))) for face in faces)
    # The symmetric difference of a planar region and its translation is
    # bounded by perimeter times travel. Lost and gained areas are equal.
    lower = max(0., area-radius*_perimeter(plate_face)/2-_EPS)
    return dict(at_zero_mm2=area, lower_bound_mm2=lower, minimum_mm2=minimum, supported=lower >= minimum)


def _guide(shape, faces, xy, sign, guide):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.BRepTools import BRepTools
    from OCP.TopAbs import TopAbs_SHELL, TopAbs_WIRE
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Vec
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism

    matched = []
    for face in faces:
        outer = BRepTools.OuterWire_s(face)
        for wire in _items(face, TopAbs_WIRE, "Wire"):
            if wire.IsSame(outer):
                continue
            ring = _profile(wire)
            if (ring and ring["kind"] == "round" and math.dist(ring["center_mm"], (*xy, 0.)) <= _EPS
                    and abs(ring["width_mm"]-guide.bore_diameter_mm) <= _EPS):
                matched.append(wire)
    if len(matched) != 1:
        return False
    depth = guide.straight_depth_mm
    shell, = _items(shape, TopAbs_SHELL, "Shell")
    wall = BRepPrimAPI_MakePrism(matched[0], gp_Vec(0., 0., sign*depth)).Shape()
    covered = _area(_boolean(BRepAlgoAPI_Common(wall, shell)))
    axis = gp_Ax2(gp_Pnt(*xy, 0.), gp_Dir(0., 0., sign))
    core = BRepPrimAPI_MakeCylinder(axis, guide.bore_diameter_mm/2, depth).Shape()
    return (math.isclose(covered, math.pi*guide.bore_diameter_mm*depth, rel_tol=1e-7, abs_tol=_EPS)
            and not _common(core, shape))

def _access(xy, guide, thickness, sign, shapes, clearance):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    axis = gp_Ax2(gp_Pnt(*xy, -sign*thickness), gp_Dir(0., 0., -sign))
    tool = BRepPrimAPI_MakeCylinder(axis, guide.tool_radius_mm, guide.tool_reach_mm).Shape()
    violations = []
    for key, other in shapes.items():
        if _box_gap(_bounds(tool), _bounds(other), (0.,)*3, (0.,)*3) > clearance+_EPS:
            continue
        gap, volume = _distance(tool, other, (0.,)*3)
        if gap <= clearance+_EPS:
            violations.append(dict(member=key, gap_mm=gap, overlap_mm3=volume))
    return violations


def _report(part, body, request, installation, shapes, sign):
    hull = _hull(request.vertices_mm)
    radius = max(math.hypot(*pt) for pt in hull)
    shift = -part.thickness if sign == 1 else 0.
    plate = _mounted(body, translate(0., 0., shift)[:3])
    face, = _faces(plate, sign)
    contacts, distances, axes, holds = {}, {}, [], set()
    for member in installation.members:
        key = member.name
        obstacle = shapes[key]
        if member.minimum_support_mm2 is not None:
            opposite = list(_faces(obstacle, -sign))
            contacts[key] = _contact(face, opposite, radius, member.minimum_support_mm2)
            if not contacts[key]["supported"]:
                holds.add("support")
            pieces = _projecting_parts(obstacle, sign)
            for t in request.tracks:
                guide = installation.guides[t.group]
                if guide.seat != key:
                    continue
                for index, xy in enumerate(t.rod_centers_mm):
                    aligned = _guide(obstacle, opposite, xy, sign, guide)
                    blocked = _access(xy, guide, part.thickness, sign, shapes, installation.tool_gap_mm)
                    axes.append(dict(group=t.group, index=index, seat=key, center_mm=xy,
                                     pilot_matched=aligned, tool_obstructions=blocked))
                    if not aligned:
                        holds.add("pilot_mismatch")
                    if blocked:
                        holds.add("tool_obstruction")
        else:
            pieces = [obstacle]
        distances[key] = [_sweep(plate, item, hull, installation.min_gap_mm, installation.budget)
                          for item in pieces]
        holds.update("travel_"+test["status"] for test in distances[key] if test["status"] != "clear")
    return dict(name=part.name, size_mm=list(part.bbox.size), plate_pose=installation.pose(part.thickness),
                guides=axes, contacts=contacts, travel=distances, holds=sorted(holds))


def _context_step(plate, shapes, seats):
    objects = {"Plate": plate, **{key: shapes[key] for key in seats}}
    reopened, data = _roundtrip(objects, max_bytes=24 << 20)
    for key in objects:
        if _residual(reopened[key], objects[key]) or _residual(objects[key], reopened[key]):
            raise ValueError(f"{key} changed during assembly STEP export")
    return dict(sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                solids=list(objects), frame="plate_xy_contact_z_zero", scope="plate_and_supports_only")


def review_installation(request, result, installation, load, export_step, *, access=None, fasteners=None, duty=None):
    if duty and (not fasteners or not access):
        raise ValueError("duty requires fastener and access inputs")
    if fasteners:
        if not access:
            raise ValueError("fasteners require an installed tool envelope")
        fasteners.check_groups(request, installation)
    if access:
        access.validate_scene(request, installation)
    if duty:
        duty.bind(request, installation, access, fasteners)
    if not result["trial_steps"]:
        raise ValueError("a feasible plate trial is required")
    if set(installation.guides) != {t.group for t in request.tracks}:
        raise ValueError("identify the support of every guided group exactly once")
    if any(m.name == "Plate" for m in installation.members):
        raise ValueError("Plate is reserved for the moving member")
    baseline = resolve_part(PartSpec.model_validate(result["trial_steps"][0]["spec"]))
    source = _read(load(installation.plate))
    original = plate_body(baseline)
    if _residual(original, source) or _residual(source, original):
        raise ValueError("plate STEP differs from the calculated trial")
    _check_mouths(baseline, source)
    inverse = invert_rigid(installation.frame)
    shapes = {}
    for member in installation.members:
        pose = matmul(inverse, [list(row) for row in member.pose]+[[0., 0., 0., 1.]])
        shapes[member.name] = _mounted(_read(load(member.source)), pose[:3])
    sign = 1 if installation.face == "top" else -1
    seats = [m.name for m in installation.members if m.minimum_support_mm2]
    trials = []
    selected = None
    for trim in [None, *installation.trims]:
        proposal = result if not trim else resized(request, result["trial_code"], trim)
        method = proposal["methods"][result["trial_code"]]
        if not proposal["trial_steps"]:
            trials.append(dict(name=trim.name, holds=method["holds"], design=method))
            continue
        part = resolve_part(PartSpec.model_validate(proposal["trial_steps"][0]["spec"]))
        body = source if not trim else plate_body(part)
        if trim and _residual(body, source):
            raise ValueError("trim would add material to the trial")
        report = _report(part, body, request, installation, shapes, sign)
        report["trim_removed_mm3"] = _volume(source)-_volume(body)
        report["design"] = method
        trials.append(report)
        if access and not set(report["holds"]) - {"tool_obstruction"}:
            from .plate_access import screen_access

            # All trims preserve the axes, plate thickness and obstacles. A
            # different outline cannot fix a tool conflict on these axes.
            report["reference_tool_holds"] = report["holds"]
            report["access"] = screen_access(request, installation, access, part.thickness, shapes)
            if not report["access"]["feasible_kits"]:
                report["holds"] = ["no_feasible_kit"]
                break
            report["holds"] = []
            if fasteners:
                from .plate_fasteners import screen_fasteners

                check = screen_fasteners(fasteners, request, installation, access, part, shapes, load)
                report["fasteners"] = check
                if duty:
                    from ..plate_duty import review_duty

                    review = review_duty(duty, request, installation, report)
                    report["duty"] = review
                    check["geometry_trial"] = check["trial"]
                    check["trial"] = review["screws"]
                    if not check["trial"]:
                        report["holds"] = ["duty_"+review["status"]]
                        break
                if not check["trial"]:
                    report["holds"] = ["no_feasible_screw" if any(not g["feasible"] for g in check["groups"].values())
                                       else "select_trial_screw"]
                    break
        if not report["holds"]:
            selected = (proposal, part, body)
            break
    out = dict(ok=True, basis=installation.basis, plate_sha256=installation.plate.sha256, trials=trials,
               input_method=result["trial_code"], trial_steps=[], selected_trial=None,
               member_sha256={m.name: m.source.sha256 for m in installation.members},
               selection_review=dict(status="screening_only", preferred=[]), thread_verified=False,
               native_verified=False, motion_authorized=False, production_release=False, purchase_authorized=False,
               unresolved=["固定杆和配孔的牙型、紧固、头部承压及载荷", "手部、扳手转动及未登记邻件",
                           "整机工况、座面制造偏差及密封", "改尺寸后的成本、接口与安装复核"])
    if selected:
        proposal, part, body = selected
        out.update(selected_trial=part.name, trial_steps=proposal["trial_steps"])
        if export_step:
            from .adjustable_plate import export_plate

            out["trial_step"] = export_plate(request, proposal)
            shift = -part.thickness if sign == 1 else 0.
            out["assembly_step"] = _context_step(_mounted(body, translate(0., 0., shift)[:3]), shapes, seats)
            if fasteners:
                from .plate_fasteners import fastened_step

                out["fastened_step"] = fastened_step(trials[-1]["fasteners"], request, installation, body,
                                                     part.thickness, shapes)
    return out
