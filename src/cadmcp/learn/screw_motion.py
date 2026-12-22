"""Validate registered screw-motion points and find interior witnesses on the fixed solid."""
import math
import struct

from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import apply
from ..screw_motion import witness
from .locator_walls import _items
from .step_pair import _mounted, _read
from .translation import _gap


def _points(q, data):
    if q.configuration:
        from .sw_saved_bounds import _display, saved_part_bounds

        snapshot = saved_part_bounds(data, configuration=q.configuration, expected_sha256=q.moving.sha256)
        display = _display(data)
        if not snapshot["display_sha256"]:
            raise ValueError("unconfirmed saved display stream")
        for item in q.points.values():
            if item.display_offset+12 > len(display):
                raise ValueError("display point outside captured stream")
            sample = struct.unpack_from("<3f", display, item.display_offset)
            coords = tuple(x*1000 for x in sample)
            if not math.dist(coords, item.local_mm) <= 1e-5:
                raise ValueError("display point differs from registered coordinate")
        return "saved_display_coordinates", 1e-5

    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_VERTEX

    solid = _read(data)
    points = [BRep_Tool.Pnt_s(v).Coord() for v in _items(solid, TopAbs_VERTEX, "Vertex")]
    if not all(any(math.dist(pt, item.local_mm) <= 1e-5 for pt in points) for item in q.points.values()):
        raise ValueError("no such STEP vertex")
    return "step_vertices", 1e-5+BRep_Tool.MaxTolerance_s(solid, TopAbs_VERTEX)


def _solid_check(q, data, obstacle, guard):
    from itertools import product

    from OCP.BRep import BRep_Tool
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_VERTEX

    from ..screw_motion import body_sweep, sweep_bounds
    from .step_pair import _bounds
    from .translation import _box_gap, _distance

    shape = _mounted(_read(data), q.moving_pose[:3])
    guard += max(BRep_Tool.MaxTolerance_s(shape, k) for k in (TopAbs_VERTEX, TopAbs_EDGE, TopAbs_FACE))
    direction = gp_Dir(*q.axis)
    axis = gp_Ax1(gp_Pnt(*q.axis_origin_mm), direction)
    # Distance to the axis is convex. The box corners bound every point, including curved faces.
    bounds, radius = sweep_bounds(q, product(*zip(*_bounds(shape))))
    lower = _box_gap(bounds, _bounds(obstacle), (0.,)*3, (0.,)*3)-guard
    if lower > q.solid_clearance_mm:
        return dict(method="swept_box", status="clear", hit=None, checks=0, pending_intervals=0,
                    closest_sample=None, clearance_lower_mm=lower, guard_mm=guard,
                    required_mm=q.solid_clearance_mm, radius_bound_mm=radius, swept_bounds_mm=bounds)

    def measure(t):
        transform = gp_Trsf()
        transform.SetRotation(axis, math.tau*t*(1 if q.spin == "positive" else -1))
        transform.SetTranslationPart(gp_Vec(transform.TranslationPart()).Added(
            gp_Vec(direction).Multiplied(q.lead_mm*t)))
        frame = [[transform.Value(i, j) for j in range(1, 5)] for i in range(1, 4)]
        return _distance(_mounted(shape, frame, copy=False), obstacle, (0., 0., 0.))

    return dict(method="intervals", **body_sweep(q, radius, measure, guard))


def check_motion(q, moving, obstacle):
    from OCP.BRep import BRep_Tool
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_IN, TopAbs_OUT, TopAbs_SHELL, TopAbs_VERTEX
    from OCP.gp import gp_Pnt

    mode, margin = _points(q, moving) if q.points else ("step_solid", 0.)
    solid = _mounted(_read(obstacle), q.obstacle_pose[:3])
    tolerance = max(BRep_Tool.MaxTolerance_s(solid, k) for k in (TopAbs_VERTEX, TopAbs_EDGE, TopAbs_FACE))
    guard = q.position_error_mm+margin+tolerance+1e-6
    shells = list(_items(solid, TopAbs_SHELL, "Shell"))
    classifier = BRepClass3d_SolidClassifier(solid)

    def signed(pt):
        p = gp_Pnt(*pt)
        classifier.Perform(p, 1e-7)
        state = classifier.State()
        if state not in (TopAbs_IN, TopAbs_OUT):
            return 0.
        vertex = BRepBuilderAPI_MakeVertex(p).Vertex()
        depth = min(_gap(vertex, shell) for shell in shells)
        return -depth if state == TopAbs_IN else depth

    reports = {name: witness(q, apply(q.moving_pose, point.local_mm), signed, guard)
               for name, point in q.points.items()}
    status = ("blocked" if any(r["hit"] for r in reports.values()) else
              "unresolved" if any(r["status"] == "unresolved" for r in reports.values()) else "points_only")
    body = None
    if q.solid_clearance_mm is not None:
        body = _solid_check(q, moving, solid, q.position_error_mm+tolerance+1e-6)
        if status != "blocked":
            status = "blocked" if body["hit"] else "unresolved" if status == "unresolved" else body["status"]
    return dict(status=status, basis=q.basis, input_sha256=spec_digest(q.model_dump(mode="json")),
                points=reports, solid=body, evidence=mode, guard_mm=guard, whole_body_verified=status == "clear",
                motion_authorized=False, production_release=False)
