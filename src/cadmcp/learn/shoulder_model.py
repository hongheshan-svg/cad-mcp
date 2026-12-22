"""Build the parametric trial independently from the measured STEP modification."""
import math

from ..shoulder_plate import shoulder_specs
from .channel_export import _finish, _solid
from .spacer_fit import _bores, _box
from .step_pair import _bounds, _common, _mounted, _volume


def _machine(part):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from .step_access import _cylinder

    def subtract(body, tool):
        op = BRepAlgoAPI_Cut(body, tool)
        if not op.IsDone():
            raise ValueError("failed to machine shoulder plate")
        op.SimplifyResult(True, True)
        return _solid(op.Shape())

    if len(part.pockets) > 48 or sum(len(h.instances) for h in part.holes) > 128:
        raise ValueError("shoulder readback limited to 48 pockets and 128 holes")
    b = part.bbox
    body = _box((b.xmin, b.ymin, 0.), (b.xmax, b.ymax, b.zmax))
    for f in part.finishes:
        if f["edges"] == "outer_vertical":
            corners = [(x, y, b.zmax/2) for x in (b.xmin, b.xmax) for y in (b.ymin, b.ymax)]
            body = _finish(body, dict(f, edge_points=corners))
    for pocket in part.pockets:
        x, u, y, v = pocket["profile"].bbox2d
        body = subtract(body, _box((x, y, -1.), (u, v, pocket["depth"])))
    for h in part.holes:
        if (h.slot or h.at is not None or h.csink or h.intermediate_recesses or
                h.drill_point_exit_depth is not None):
            raise ValueError("require round straight bores, tapped pilots or single counterbores")
        for hole in h.instances:
            direction = tuple(-n for n in hole.normal)
            for diameter, length in [(h.drill, h.depth), *([h.cbore] if h.cbore else [])]:
                body = subtract(body, _cylinder(hole.xyz, direction, diameter/2, -1., length))
            if h.drill_point_depth:
                end = [x+n*h.depth for x, n in zip(hole.xyz, direction, strict=True)]
                axis = gp_Ax2(gp_Pnt(*end), gp_Dir(*direction))
                body = subtract(body, BRepPrimAPI_MakeCone(axis, h.drill/2, 0., h.drill_point_depth).Shape())
    for f in part.finishes:
        if f["edges"] == "points":
            body = _finish(body, f)
    return body


def verify_design(q, report, source, revised):
    record, part = shoulder_specs(q, report, _bounds(source))
    gauge = _mounted(_machine(part), record["drive_from_part_mm"][:3])
    amount = _volume(gauge)
    if (abs(amount-part.volume_mm3) > 1e-4 or abs(amount-report["revised_volume_mm3"]) > 1e-4 or
            math.dist(sum(_bounds(gauge), ()), sum(_bounds(revised), ())) > 1e-5 or
            _bores(gauge) != _bores(revised)):
        raise ValueError("parametric trial differs from measured volume, bounds or complete bores")
    # Equal volume and equal hole patterns alone cannot detect a moved window.
    difference = amount+_volume(revised)-2*_common(gauge, revised)
    if abs(difference) > 1e-4:
        raise ValueError("parametric trial and measured STEP stock differ")
    record.update(independent_volume_mm3=amount, symmetric_difference_mm3=max(0., difference),
                  comparison_tolerance_mm3=1e-4, thread_form_verified=False)
    return record
