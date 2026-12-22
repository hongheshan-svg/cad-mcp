"""Measure the nearest through walls, then certify four common bearing strips."""
import base64
import hashlib
import math

from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import invert_rigid, matmul
from ..selection_order import screening_only
from ..slot_bridge import envelope, job, lengths
from ..slot_pattern_motion import SlotPatternMotion, plan_slot_pattern_motion
from .bench_export import _roundtrip
from .channel_export import _solid
from .locator_walls import _items, _matches, _profile, _TOL
from .pad_support import _area, _boolean
from .step_change import _cut_shape, _difference
from .step_pair import _bounds, _mounted, _overlap, _read, _volume


def _mouths(body):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE

    result = []
    for face in _items(body, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != GeomAbs_Plane:
            continue
        plane = surf.Plane()
        sign = -1 if (face.Orientation() == TopAbs_REVERSED) == plane.Direct() else 1
        normal = sign*plane.Axis().Direction().Z()
        if abs(normal) < 1-1e-12:
            continue
        outer = BRepTools.OuterWire_s(face)
        for wire in _items(face, TopAbs_WIRE, "Wire"):
            if not wire.IsSame(outer) and (profile := _profile(wire)):
                result.append((profile, normal, face, wire))
    return result


def _wall(body, mouths, x, z, rod, kind):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.TopAbs import TopAbs_SHELL
    from OCP.gp import gp_Vec
    from .slot_revision import _pair

    def match(row):
        if row["kind"] != kind or abs(row["center_mm"][2]-z) > _TOL:
            return False
        if kind == "slot":
            return _matches(row, (x, 0., z), rod)
        return math.dist(row["center_mm"], (x, 0., z)) <= _TOL and row["width_mm"] < rod

    hits = [(row, face, wire) for row, n, face, wire in mouths if n > 0 and match(row)]
    if len(hits) != 1:
        raise ValueError(f"missing or ambiguous {kind} mouth at {x}, {z}")
    start, plane, wire = hits[0]
    if kind == "slot" and any(abs(v[0]-x) > _TOL for v in start["end_centers_mm"]):
        raise ValueError("need centered parallel slots along local Y")
    depths = [z-row["center_mm"][2] for row, n, _, _ in mouths if n < 0 and row["kind"] == kind
              and row["center_mm"][2] < z-_TOL and _pair(start, row, (0., 0., row["center_mm"][2]-z))]
    if not depths:
        raise ValueError("no corresponding exit on the far side")
    # Opposed ears have four coaxial rims. Never jump across the empty gap.
    depth = min(depths)
    vec = gp_Vec(0., 0., -depth)
    shell, = _items(body, TopAbs_SHELL, "Shell")
    sleeve = BRepPrimAPI_MakePrism(wire, vec).Shape()
    area = _area(_boolean(BRepAlgoAPI_Common(shell, sleeve)))
    void = BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(wire).Face(), vec).Shape()
    if (not math.isclose(area, _area(sleeve), abs_tol=1e-5, rel_tol=1e-7)
            or _overlap(body, void)[0]):
        raise ValueError("incomplete straight wall or blocked passage")
    return dict(start, depth_mm=depth), plane


def _box(x0, x1, y0, y1, z0, z1):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(x0, y0, z0), x1-x0, y1-y0, z1-z0).Solid()


def _strips(q, dims, xs, plane):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.gp import gp_Pln, gp_Dir, gp_Pnt

    a, b = q.travel_mm
    e = q.error_mm
    y = q.strip_span_mm/2
    flat = gp_Pln(gp_Pnt(0., 0., 0.), gp_Dir(0., 0., 1.))
    results = []
    for x in xs:
        for sign in (-1, 1):
            lo, hi = sorted(x+sign*dims[k] for k in ("inner_mm", "outer_mm"))
            # The required strip is stationary. Express its whole stroke in
            # slider coordinates and grow it by the in-plane uncertainty box.
            rectangle = BRepBuilderAPI_MakeFace(flat, lo-e, hi+e, -y-b-e, y-a+e).Face()
            missing = _area(_boolean(BRepAlgoAPI_Cut(rectangle, plane)))
            results.append(dict(x_mm=[lo, hi], y_mm=[-y, y], swept_mm2=_area(rectangle),
                                uncovered_mm2=missing))
    return results


def _trial(q, dims, xs):
    from .step_access import _cylinder

    plan = job(q, dims)
    l, w = dims["length_mm"]/2, dims["width_mm"]/2
    part = _box(-l, l, -w, w, 0., q.thickness_mm)
    for x in xs:
        drill = _cylinder((x, 0., 0.), (0., 0., 1.), q.hole_mm/2, -.1, q.thickness_mm+.1)
        part = _solid(_cut_shape(part, drill))
    back, data = _roundtrip({"bridge": part})
    if (not math.isclose(_volume(part), plan["volume_mm3"], rel_tol=1e-8)
            or not _difference(part, back["bridge"])["same_solid"]):
        raise ValueError("bridge changed at STEP export")
    return dict(job=plan, pose=q.pose, step_base64=base64.b64encode(data).decode("ascii"),
                sha256=hashlib.sha256(data).hexdigest(), production_release=False)


@screening_only
def design_bridge(q, load):
    transform = invert_rigid(q.pose)

    def local(ref):
        return _mounted(_read(load(ref.part)), matmul(transform, ref.pose)[:3])

    slider, receiver = local(q.slider), local(q.receiver)
    openings, bores = _mouths(slider), _mouths(receiver)
    xs = (-q.pitch_mm/2, q.pitch_mm/2)
    slots, pilots, planes = [], [], []
    for x in xs:
        slot, plane = _wall(slider, openings, x, 0., q.rod_max_mm, "slot")
        pilot, _ = _wall(receiver, bores, x, -slot["depth_mm"], q.rod_min_mm, "round")
        slots.append(slot)
        pilots.append(pilot)
        planes.append(plane)
    if not planes[0].IsSame(planes[1]) or any(
            abs(rows[0][k]-rows[1][k]) > _TOL for rows in (slots, pilots) for k in ("depth_mm", "width_mm")):
        raise ValueError("expected two matched slots on one seat and a common receiver depth")
    dims = envelope(q, max(row["width_mm"] for row in slots))
    patterns = [dict(name=str(i), angle_deg=90, width_min_mm=row["width_mm"],
                     pitch_min_mm=math.dist(*row["end_centers_mm"]), rod_max_mm=q.rod_max_mm,
                     rod_minus_slot_mm=[xs[i]-row["center_mm"][0], -row["center_mm"][1]],
                     position_error_mm=q.error_mm, clearance_mm=_TOL) for i, row in enumerate(slots)]
    travel = plan_slot_pattern_motion(SlotPatternMotion(basis=q.basis, slots=patterns,
                                                        directions=[(0., 1.)]))["directions"][0]
    a, b = q.travel_mm
    allowed = travel["interval_mm"]
    issues = []
    if not allowed or allowed[0] > a or allowed[1] < b:
        issues.append("slot_travel")
    if q.hole_mm-q.rod_max_mm <= 2*q.error_mm:
        issues.append("hole_clearance")
    if q.head_mm-q.hole_mm <= 2*(dims["axis_play_mm"]+q.error_mm):
        issues.append("head_land")
    strips = _strips(q, dims, xs, planes[0])
    if any(r["uncovered_mm2"] > 1e-6 for r in strips):
        issues.append("strip_breakout")
    margin = dims["outer_drift_mm"]+q.error_mm
    l, w = dims["length_mm"]/2+margin, dims["width_mm"]/2+margin

    def blocked(body, moving):
        lo, hi = (-w-b, w-a) if moving else (-w, w)
        top = max(q.thickness_mm, _bounds(body)[1][2]+1.)
        return bool(_overlap(body, _box(-l, l, lo, hi, 0., top))[0])

    if blocked(receiver, False):
        issues.append("receiver_entry")
    if blocked(slider, True):
        issues.append("slider_entry")
    from .contact_sweep import contact_sweep
    from .step_access import _cylinder

    def sweep(moving, fixed):
        return [contact_sweep(moving, fixed, (0., d, 0.), curve_budget=64) for d in sorted({a, b})]

    def clear(rows):
        return all(row["status"] in ("box_separated", "no_nominal_overlap") for row in rows)

    motion = sweep(slider, receiver)
    if not clear(motion):
        issues.append("slider_receiver_motion")
    neighbors = {}
    for name, ref in q.neighbors.items():
        piece = local(ref)
        moving = name in q.carried
        travel_check = sweep(piece, receiver) if moving else sweep(slider, piece)
        same_group = _overlap(piece, slider if moving else receiver)[0]
        entry = blocked(piece, moving)
        shank = []
        for x in xs:
            # Conservative swept box for moving surroundings, excluding the
            # nominal threaded material in the separately registered receiver.
            radius = q.rod_max_mm/2+q.error_mm
            start = q.thickness_mm-max(q.lengths_mm)-q.axial_loss_mm
            end = q.thickness_mm
            probe = (_box(x-radius, x+radius, -radius-b, radius-a, start, end) if moving else
                     _cylinder((x, 0., 0.), (0., 0., 1.), radius, start, end))
            if _overlap(piece, probe)[0]:
                shank.append(x)
        neighbors[name] = dict(motion=travel_check, same_group_overlap_mm3=same_group,
                               blocks_entry=entry, shank_conflicts_mm=shank)
        if not clear(travel_check) or same_group or entry or shank:
            issues.append(f"neighbor:{name}")
    options = lengths(q, [r["depth_mm"] for r in slots], min(r["depth_mm"] for r in pilots))
    if not any(r["eligible"] for r in options):
        issues.append("no_length")
    return dict(status="hold", basis=q.basis, input_sha256=spec_digest(q.model_dump(mode="json")),
                slots=slots, pilots=pilots, dimensions=dims, slot_travel=travel, issues=issues,
                bearing_strips=strips, lengths=options, motion=motion, neighbors=neighbors,
                trial=None if issues else _trial(q, dims, xs),
                motion_authorized=False, thread_verified=False, strength_verified=False,
                surrounding_assembly_verified=False)
