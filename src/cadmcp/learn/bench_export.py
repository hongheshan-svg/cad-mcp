"""Bounded in-memory STEP readback of an isolated, stationary two-gauge trial."""
import base64
import hashlib
import math

from ..ir.assembly_resolve import matmul, rotate_xyz, translate
from ..locknut_access import EPS, _blank, _pose
from .body_motion import _match
from .step_leaf import _measure
from .step_pair import _bounds, _mounted, _volume, _write_step
from .translation import _distance


class ChangedVolume(ValueError):
    """The default STEP transfer changed at least one measured volume."""


def _roundtrip(objects, *, max_bytes=8 << 20, preserve_first=None):
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS_Compound

    if len(objects) > 64:
        raise ValueError("limit a bench STEP to 64 solids")
    compound, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(compound)
    for shape in objects.values():
        builder.Add(compound, shape)
    data = _write_step(compound)
    if preserve_first is not None and len(data) <= max_bytes:
        from .step_preserve import preserve_first_solid

        data = preserve_first_solid(data, preserve_first)
    if len(data) > max_bytes:
        raise ValueError(f"bench STEP exceeds {max_bytes >> 20} MiB")
    reopened = []
    _measure(len(objects), data, _capture=reopened)
    bindings = _match(reopened, [sum(_bounds(s), ()) for s in objects.values()])
    actual = {k: reopened[i] for k, i in zip(objects, bindings, strict=True)}
    if any(not math.isclose(_volume(obj), _volume(actual[k]), abs_tol=1e-5, rel_tol=1e-6)
           for k, obj in objects.items()):
        raise ChangedVolume("changed solid volume in bench STEP")
    return actual, data


def export_bench(q, pose, report, bodies, backoff):
    if not any(r["rod_deg"] == pose.rod_deg and r["nut_deg"] == pose.nut_deg
               for r in report["spatial_candidates"]):
        raise ValueError("select a screened pair from the requested bench group")
    if pose.loose and not backoff:
        raise ValueError("a loose pose requires a backoff hypothesis")
    shapes = bodies.copy()
    for key, role, tool, angle in (("RodGauge", "rod", q.counterhold, pose.rod_deg),
                                    ("NutGauge", "nut", q, pose.nut_deg)):
        frame = _pose(tool, report[role]["axis_mm"], angle)
        shapes[key] = _mounted(_blank(tool, report[role]["opening_mm"]), frame[:3])
    travel = backoff["axial_backoff_mm"] if pose.loose else 0.
    if pose.loose:
        move = matmul(translate(-travel, 0., 0.), rotate_xyz(backoff["delta_angle_deg"], 0., 0.))
        for key in ("Nut", "NutGauge"):
            shapes[key] = _mounted(shapes[key], move[:3])
    frame = report["assembly_from_seat_mm"]
    placed = {k: _mounted(s, frame[:3]) for k, s in shapes.items()}
    reopened, data = _roundtrip(placed)
    gap = _distance(reopened["Nut"], reopened["Bridge"], (0., 0., 0.))[0]
    if abs(gap-travel) > EPS:
        raise ValueError("unexpected nut seat gap in bench STEP")
    gaps = {}
    for gauge, target, tool in (("RodGauge", "Rod", q.counterhold), ("NutGauge", "Nut", q)):
        gaps[gauge] = {}
        for k, other in reopened.items():
            if k == gauge:
                continue
            distance = _distance(reopened[gauge], other, (0., 0., 0.))[0]
            if distance <= EPS + (0. if k == target else tool.clearance_mm):
                raise ValueError("gauge clearance lost in bench STEP")
            gaps[gauge][k] = distance
    return dict(scope="isolated_nominal_gauges", pose=pose.model_dump(mode="json"), seat_gap_mm=gap,
                gauge_gaps_mm=gaps, solid_count=len(reopened), member_bounds_mm={k: _bounds(s) for k, s in reopened.items()},
                sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                motion_authorized=False, production_release=False, mounting_route_verified=False)
