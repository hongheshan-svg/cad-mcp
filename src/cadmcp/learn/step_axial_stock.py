"""Nominal axial material immediately beyond a matched blind drill point."""
import math

from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
from OCP.StdFail import StdFail_NotDone
from OCP.TopAbs import TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.gp import gp_Ax2, gp_Dir, gp_Lin, gp_Pnt

from .step_pair import _bounds, _mounted
from .step_wall_distance import _segment, _TOL


def _along(origin, direction, distance):
    return [x+distance*n for x, n in zip(origin, direction)]


def _local_frame(axis):
    # Map the drill point to zero and the feed direction to local positive Z.
    origin = axis.Location().Coord()
    result = []
    for direction in (axis.XDirection(), axis.YDirection(), axis.Direction()):
        row = direction.Coord()
        result.append([*row, -math.fsum(x*y for x, y in zip(origin, row))])
    return result


def axial_stock(shape, site, drill):
    """Compare the first centreline crossing with the first void in a full disk sweep."""
    try:
        return _measure(shape, site, drill)
    except StdFail_NotDone:
        return dict(status="unresolved_geometry")


def _measure(shape, site, drill):
    apex = drill["apex_mm"]
    radius = site.drill_diameter_mm/2
    axis = gp_Ax2(gp_Pnt(*apex), gp_Dir(*site.inward))
    direction = axis.Direction().Coord()
    depth = math.dist(site.entry_mm, apex)
    if (depth <= drill["straight_mm"] or radius <= _TOL
            or math.dist(_along(site.entry_mm, direction, depth), apex) > _TOL):
        return dict(status="inconsistent_tip")
    length = math.dist(*_bounds(shape))+1.
    line = IntCurvesFace_ShapeIntersector()
    line.Load(shape, 1e-7)
    line.Perform(gp_Lin(axis.Location(), axis.Direction()), _TOL, length)
    if not line.IsDone() or not line.NbPnt():
        return dict(status="no_axis_exit")
    distance = min(line.WParameter(i+1) for i in range(line.NbPnt()))
    if not math.isfinite(distance) or distance <= _TOL:
        return dict(status="unresolved_axis")
    end = _along(apex, direction, distance)
    if _segment(shape, apex, end) != "inside_sample_no_crossing":
        return dict(status="unresolved_axis")
    # Any empty volume inside the swept cylinder limits the nominal full-width stock.
    # Continue beyond the part so even a flat, uninterrupted back face leaves a solid.
    probe = BRepPrimAPI_MakeCylinder(axis, radius, length).Shape()
    cut = BRepAlgoAPI_Cut(probe, shape)
    if not cut.IsDone() or cut.Shape().IsNull() or not BRepCheck_Analyzer(cut.Shape()).IsValid():
        return dict(status="unresolved_sweep")
    voids = TopExp_Explorer(cut.Shape(), TopAbs_SOLID)
    frame = _local_frame(axis)
    gaps = []
    while voids.More():
        low, high = _bounds(_mounted(voids.Current(), frame))
        if not all(map(math.isfinite, [*low, *high])) or high[2] <= low[2]:
            return dict(status="unresolved_sweep")
        gaps.append(low[2])
        voids.Next()
    if not gaps or not -_TOL <= min(gaps) <= distance+_TOL:
        return dict(status="inconsistent_sweep")
    stock = max(0., min(distance, min(gaps)))
    return dict(status="measured" if stock > _TOL else "no_full_disk_at_tip",
                scope="nominal_pilot_disk_beyond_apex", diameter_mm=2*radius,
                axis_mm=distance, axis_exit_mm=end, full_disk_mm=stock,
                off_axis_loss_mm=distance-stock, production_release=False)
