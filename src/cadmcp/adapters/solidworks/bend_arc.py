"""A single constant-section bend from XY into negative Z about an offset -X axis."""
from __future__ import annotations

import math

from ..native import NativeOp


def _number(x):
    if not isinstance(x, (float, int)) or isinstance(x, bool) or not math.isfinite(x):
        raise ValueError("expected a finite bend coordinate or parameter")
    return float(x)


def _limits(outline, radius, angle):
    if not (0 < angle <= 90 and radius > 0):
        raise ValueError("expected a positive bend radius and 0 < angle_deg <= 90")
    if len(outline) < 3 or len(set(outline)) != len(outline):
        raise ValueError("expected distinct outline vertices without a repeated closing point")
    xs, ys = zip(*outline)
    if min(ys) <= -radius:
        raise ValueError("bend section touches or crosses the axis")
    # Sweep volume = angle times the first area moment about the offset axis.
    moments = []
    for (x, y), (u, v) in zip(outline, outline[1:] + outline[:1]):
        if math.hypot(x-u, y-v) < 1e-5:
            raise ValueError("bend section contains a sub-resolution segment")
        moments.append((x*v-u*y)*(3*radius+y+v))
    radians = math.radians(angle)
    volume = abs(math.fsum(moments))*radians/6
    bounds = [min(xs), (radius+min(ys))*math.cos(radians)-radius, -(radius+max(ys))*math.sin(radians),
              max(xs), max(ys), 0.]
    if not volume > 0 or not all(map(math.isfinite, [volume, *bounds])):
        raise ValueError("degenerate bend section")
    return dict(bounds_mm=bounds, volume_mm3=volume)


def bend_arc_ops(outline, radius_mm, angle_deg) -> list[NativeOp]:
    """Model operations only. The caller supplies an empty part in the existing session."""
    xy = [(_number(x), _number(y)) for x, y in outline]
    radius, angle = _number(radius_mm), _number(angle_deg)
    limits = _limits(xy, radius, angle)
    low, _, _, high, _, _ = limits["bounds_mm"]
    axis = [[high+1, -radius, 0.], [low-1, -radius, 0.]]
    sketch = "SK_BendArc"
    return [
        NativeOp("sketch_on_plane", dict(sketch=sketch, plane="Front Plane")),
        NativeOp("sketch_polyline_3d", dict(sketch=sketch, points=[[x, y, 0.] for x, y in xy],
                                           centerline=axis, exact=True)),
        NativeOp("revolve", dict(feature="BendArc", sketch=sketch, angle=angle, cut=False,
                                 bend=dict(axis_mm=[p[:] for p in axis], **limits))),
    ]


def _measures_match(bend, bounds, volume):
    return (len(bounds) == len(bend["bounds_mm"]) == 6
            and all(math.isclose(v, w, abs_tol=1e-5, rel_tol=0) for v, w in zip(bounds, bend["bounds_mm"]))
            and math.isclose(volume, bend["volume_mm3"], abs_tol=1e-6, rel_tol=1e-7))


def replay_bend_arc(ops):
    """Replay the actual ordered endpoints and degrees. No implicit axis or SW session."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeRevol
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Vec
    from ...learn.step_pair import _bounds, _require_solid, _volume

    if [op.op for op in ops] != ["sketch_on_plane", "sketch_polyline_3d", "revolve"]:
        raise ValueError("expected exactly one bend sketch and revolve")
    plane, profile, feature = (op.args for op in ops)
    if (set(plane) != {"sketch", "plane"} or plane["plane"] != "Front Plane"
            or set(profile) != {"sketch", "points", "centerline", "exact"} or profile["exact"] is not True
            or set(feature) != {"sketch", "feature", "angle", "cut", "bend"} or feature["cut"] is not False
            or not feature["feature"] or not plane["sketch"]
            or not plane["sketch"] == profile["sketch"] == feature["sketch"]):
        raise ValueError("invalid bend sketch plane, binding or operation")
    start, end = profile["centerline"]
    x, y, z = map(_number, start)
    u, v, w = map(_number, end)
    if not (x > u and y == v < 0 and z == w == 0):
        raise ValueError("expected a -X bend axis at negative Y in the sketch plane")
    points = [tuple(map(_number, p)) for p in profile["points"]]
    if any(len(p) != 3 or p[2] != 0 for p in points):
        raise ValueError("bend points must lie in the XY plane")
    angle = _number(feature["angle"])
    limits = _limits([p[:2] for p in points], -y, angle)
    if feature["bend"] != dict(axis_mm=profile["centerline"], **limits):
        raise ValueError("inconsistent bend axis, angle or section limits")
    polygon = BRepBuilderAPI_MakePolygon()
    for p in points:
        polygon.Add(gp_Pnt(*p))
    polygon.Close()
    face = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
    if not BRepCheck_Analyzer(face).IsValid():
        raise ValueError("invalid bend section face")
    a, b = gp_Pnt(*start), gp_Pnt(*end)
    axis = gp_Ax1(a, gp_Dir(gp_Vec(a, b)))
    solid = _require_solid(BRepPrimAPI_MakeRevol(face, axis, math.radians(angle)).Shape())
    lo, hi = _bounds(solid)
    if not _measures_match(limits, [*lo, *hi], _volume(solid)):
        raise ValueError("revolved bend does not match the directed sweep")
    return solid


def select_axis(ex, sketch, bend):
    """FeatureRevolve2 requires the profile at mark 0 and its axis at mark 4."""
    from .executor import MM, OpFailed

    profile = ex._qi(ex.features[sketch].GetSpecificFeature2(), "Sketch")
    axes = [seg for item in profile.GetSketchSegments() or ()
            if (seg := ex._qi(item, "SketchSegment")).ConstructionGeometry]
    if len(axes) != 1 or axes[0].GetType() != ex._k("swSketchLINE", 0):
        raise OpFailed(f"{sketch}: expected one construction line as bend axis")
    line = ex._qi(axes[0], "SketchLine")
    for raw, xyz in zip((line.GetStartPoint2(), line.GetEndPoint2()), bend["axis_mm"], strict=True):
        vertex = ex._qi(raw, "SketchPoint")
        point = ex.math.CreatePoint([v*MM for v in xyz]).MultiplyTransform(profile.ModelToSketchTransform)
        if not math.dist((vertex.X, vertex.Y, vertex.Z), point.ArrayData) <= 1e-8:
            raise OpFailed(f"{sketch}: reversed or displaced bend axis")
    manager = ex.model.SelectionManager
    data = manager.CreateSelectData()
    data.Mark = 4
    if (not axes[0].Select4(True, data) or manager.GetSelectedObjectCount2(4) != 1
            or manager.GetSelectedObjectCount2(0) != 1):
        raise OpFailed(f"{sketch}: could not select the bend axis and profile")


def measure_bend(ex, bend):
    """Check the actual material side, angular extent and volume before saving."""
    from .executor import MM, OpFailed
    from .plate import _exact_box

    solids = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(solids) != 1:
        raise OpFailed("Expected a single revolved bend body")
    body = ex._qi(solids[0], "Body2")
    bounds = [v/MM for v in _exact_box(ex, body)]
    volume = body.GetMassProperties(1.)[3]*1e9
    if not _measures_match(bend, bounds, volume):
        raise OpFailed("SolidWorks bend axis, direction, extent or volume differs from the planned sweep")
    return dict(bounds_mm=bounds, volume_mm3=volume)
