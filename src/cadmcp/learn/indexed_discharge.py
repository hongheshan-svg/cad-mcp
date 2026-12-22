"""Fixed-attitude release above a translating selector. No impact or slide model."""
import math

from ..discharge_bins import bin_trial
from ..ir.assembly_resolve import matmul, translate
from .indexed_landing import _move, _scene, _unit
from .locator_walls import _items
from .step_pair import _bounds, _mounted
from .translation import _gap

_EPS = 1e-6
_SKIN = .001


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b, strict=True))


def _plane(tray, down):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepGProp import BRepGProp
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    options = []
    for face in _items(tray, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        n = plane.Axis().Direction()
        if face.Orientation() == TopAbs_REVERSED:
            n.Reverse()
        if _dot(n.Coord(), down) >= -1e-5:
            continue
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(face, props)
        options.append((props.Mass(), face, n.Coord(), plane.Location().Coord()))
    options.sort(key=lambda o: -o[0])
    if not options or (len(options) > 1 and math.isclose(options[0][0], options[1][0], abs_tol=_EPS)):
        return None
    return options[0]


def _covered(rect, surface, tray, down, height, *, check_trim=True):
    from OCP.BRepBuilderAPI import (BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon,
                                    BRepBuilderAPI_MakeVertex)
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec
    from OCP.TopAbs import TopAbs_WIRE

    _, face, n, origin = surface

    def point(x, y):
        return gp_Pnt(x, y, (_dot(n, origin)-n[0]*x-n[1]*y)/n[2])

    (x, y), (a, b) = rect
    center = BRepBuilderAPI_MakeVertex(point((x+a)/2, (y+b)/2)).Vertex()
    if check_trim and _gap(center, face) > _EPS:
        return False
    polygon = BRepBuilderAPI_MakePolygon()
    for u, v in ((x, y), (a, y), (a, b), (x, b)):
        polygon.Add(point(u, v))
    polygon.Close()
    patch = BRepBuilderAPI_MakeFace(polygon.Wire(), True).Face()
    # A connected patch containing an interior point must avoid ALL trim loops.
    if check_trim and any(_gap(patch, wire) <= _EPS for wire in _items(face, TopAbs_WIRE, "Wire")):
        return False
    above = _move(patch, tuple(-d*_SKIN for d in down))
    approach = BRepPrimAPI_MakePrism(above, gp_Vec(0., 0., -down[2]*(height+1))).Shape()
    return _gap(approach, tray) > _EPS


def _outlet(rect, surface, tray, down, height, shift):
    """Check support to a straight downhill edge and overhead clearance through runout."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE

    _, face, n, _ = surface
    axis = int(abs(n[1]) > abs(n[0]))
    cross = 1-axis
    if abs(n[cross]) > 1e-9 or abs(n[axis]) < 1e-5:
        return dict(issue="require_axis_aligned_slope")
    end = int(n[axis] > 0)
    sign = 2*end-1
    lip = _bounds(face)[end][axis]
    for edge in _items(face, TopAbs_EDGE, "Edge"):
        if BRepAdaptor_Curve(edge).GetType() != GeomAbs_Line:
            continue
        a, b = _bounds(edge)
        if (max(abs(x[axis]-lip) for x in (a, b)) < _EPS
                and a[cross]+_EPS < rect[0][cross] and b[cross]-_EPS > rect[1][cross]):
            break
    else:
        return dict(issue="no_spanning_lip")
    report = dict(axis=axis, sign=sign, lip_mm=lip+shift[axis], lip_skin_mm=_SKIN,
                  tangent=abs(n[axis]/n[2]), corridor_clear=False)
    patch = [list(r) for r in rect]
    patch[end][axis] = lip-sign*_SKIN
    if (sign*(patch[end][axis]-rect[end][axis]) < 0
            or not _covered(patch, surface, tray, down, height)):
        return dict(report, issue="interrupted_support")
    patch[end][axis] = lip+sign*(rect[1][axis]-rect[0][axis])
    if not _covered(patch, surface, tray, down, height, check_trim=False):
        return dict(report, issue="obstructed_outlet")
    return dict(report, corridor_clear=True)


def _window(test, q, reverse=False):
    # The swept rectangle grows monotonically from the chosen endpoint.
    end = q.stroke_mm

    def passes(width):
        return test(end-width, end) if reverse else test(0., width)

    if not passes(0.):
        return None
    lo, hi = 0., end
    if passes(end):
        lo = end
    while hi-lo > q.resolution_mm:
        mid = (lo+hi)/2
        if passes(mid):
            lo = mid
        else:
            hi = mid
    return [end-lo, end] if reverse else [0., lo]


def _first(product, tray, surface, down, shift):
    _, _, n, origin = surface
    u = [-n[2], 0., n[0]]
    u = [x/math.hypot(*u) for x in u]
    v = [n[(i+1)%3]*u[(i+2)%3]-n[(i+2)%3]*u[(i+1)%3] for i in range(3)]
    rotation = [(*row, 0.) for row in (u, v, n)]
    level = _dot(n, origin)+_dot(n, shift)
    distances = {k: (_bounds(_mounted(s, rotation))[0][2]-level)/(-_dot(n, down))
                 for k, s in product.items()}
    key = min(distances, key=distances.get)
    drop = distances[key]
    at_hit = {k: _move(s, [d*drop for d in down]) for k, s in product.items()}
    moved = _move(tray, shift)
    if drop < 0 or _gap(at_hit[key], moved) > 1e-5:
        raise ValueError("selector contact disagrees with nominal drop")
    return at_hit, moved, dict(component=key, drop_mm=drop, plane_drop_mm=distances)


def _screen(q, product, tray, down, landing):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    axis = _unit(q.toward)
    bounds = {k: _bounds(s) for k, s in product.items()}
    low, high = _bounds(tray)
    xy = [[(min if j == 0 else max)(b[j][i] for b in bounds.values())
           +(2*j-1)*(q.allowance_xy_mm[i]+q.clearance_mm) for i in range(2)] for j in range(2)]
    result = dict(status="hold", diagnostic_only=True, trajectory_verified=False, motion_authorized=False,
                  production_release=False, release_bounds_mm=bounds, expanded_xy_mm=xy,
                  toward=q.toward, stroke_mm=q.stroke_mm, resolution_mm=q.resolution_mm,
                  approach_skin_mm=_SKIN, bypass_mm=None, catch_mm=None, first_contact=None,
                  basis=q.basis, receiver_sha256=q.receiver.source.sha256)
    if min(down[2]*z[2] for z in (low, high)) <= max(down[2]*z[2] for b in bounds.values() for z in b):
        return dict(result, issue="release_not_above_receiver")

    def rectangle(a, b):
        # Work in the receiver's rest frame and sweep the footprint backwards.
        return [[xy[j][i]-(max if j == 0 else min)(axis[i]*a, axis[i]*b)
                 for i in range(2)] for j in range(2)]

    def clear(a, b):
        left, right = rectangle(a, b)
        prism = BRepPrimAPI_MakeBox(gp_Pnt(*left, low[2]-1), gp_Pnt(*right, high[2]+1)).Shape()
        return _gap(prism, tray) > _EPS

    result["bypass_mm"] = _window(clear, q)
    surface = _plane(tray, down)
    if surface is None:
        return dict(result, issue="no_unique_receiving_plane")
    result.update(normal_world=surface[2], area_mm2=surface[0],
                  slope_deg=math.degrees(math.acos(min(1., abs(surface[2][2])))))
    result["catch_mm"] = _window(lambda a, b: _covered(rectangle(a, b), surface, tray, down,
                                                       high[2]-low[2]), q, reverse=True)
    if result["catch_mm"] is None:
        return dict(result, issue="catch_endpoint_unproven")
    shift = [a*q.stroke_mm for a in axis]
    hit, moved, contact = _first(product, tray, surface, down, shift)
    result["first_contact"] = contact
    if getattr(q, "bins", None):
        outlet = _outlet(rectangle(q.stroke_mm, q.stroke_mm), surface, tray, down, high[2]-low[2], shift)
        hit_z = [z[2]+down[2]*contact["drop_mm"] for b in bounds.values() for z in b]
        result["bins"] = bin_trial(q.bins, xy, hit_z, down[2], max(down[2]*z[2] for z in (low, high)),
                                   outlet, result["bypass_mm"] is not None)
    if q.export_step:
        tag = "Receiver"
        while tag in product:
            tag += "_"
        reopened, diagnostic = _scene(hit, {tag: moved}, landing)
        gap = _gap(reopened[contact["component"]], reopened[tag])
        if gap > 1e-5:
            raise ValueError("lost initial contact on selector STEP reopen")
        result["diagnostic"] = dict(diagnostic, origin_world_mm=[0., 0., 0.], receiver=tag, reopened_gap_mm=gap)
    return result


def discharge_trial(pickup, landing, frames, slide, offset, solids, receiver):
    q = pickup.discharge
    down = _unit(landing.down)
    if offset:
        total = [a+b for a, b in zip(offset["tool_offset_world_mm"], offset["residual_world_mm"], strict=True)]
        if math.dist(total, slide) > _EPS:
            raise ValueError("second head offset and residual disagree with seating shift")
    # The shared traverse preserves the actual workpiece offset, even on a revised seat.
    start, finish = landing.start.origin_world_mm, landing.finish.origin_world_mm
    release = [b+(b-a)+s-d*q.release_above_mm for a, b, s, d in zip(start, finish, slide, down, strict=True)]
    product = {k: _mounted(solids[pickup.product_names[k]], matmul(translate(*release), pose)[:3])
               for k, pose in frames.items()}
    tray = _mounted(receiver, q.receiver.pose_mm[:3])
    return dict(_screen(q, product, tray, down, landing), release_origin_world_mm=release)
