"""Bracket rigid first contact from a separated pose, independently of the saved process state."""
import math
from typing import Literal

from pydantic import Field

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.step_pair import _bounds, _mounted, _overlap, _volume
from .learn.tripod import _centroid


class ClosureStudy(Strict):
    basis: Label
    operation_anchor: Label = Field(description="合件或改变形态的工序，必须在每条相关路径中先于当前工序或就是当前工序")
    separation_axis: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"] = Field(
        description="工艺坐标中主体离开固定共用件的方向，靠近时反向移动")
    resolution_mm: float = Field(strict=True, ge=.0001, le=1, allow_inf_nan=False,
                                 description="首次接触包围区间的最大宽度，仅作数值筛查")


def regions(intersection):
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    found = []
    it = TopExp_Explorer(intersection, TopAbs_SOLID)
    while it.More():
        if len(found) >= 256:
            raise ValueError("too many separate product intersections")
        body = it.Current()
        low, high = _bounds(body)
        found.append(dict(volume_mm3=_volume(body), centroid_mm=_centroid(body), low_mm=low, high_mm=high))
        it.Next()
    return sorted(found, key=lambda r: (-r["volume_mm3"], r["centroid_mm"]))


def _shift(body, axis, distance):
    return _mounted(body, [[int(i == j) for j in range(3)]+[distance if i == axis else 0.]
                           for i in range(3)], copy=False)


def _approach(moving, fixed, study, *, budget=16):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.ShapeAnalysis import ShapeAnalysis_ShapeTolerance

    axis = "XYZ".index(study.separation_axis[1])
    sign = 1 if study.separation_axis[0] == "+" else -1
    width = study.resolution_mm
    tol = sum(ShapeAnalysis_ShapeTolerance().Tolerance(s, 1) for s in (moving, fixed))
    if not math.isfinite(tol) or tol < 0:
        raise ValueError("invalid STEP tolerance")
    guard = max(5e-6, 2*tol)
    trace = []
    result = dict(status="unresolved", numerical_guard_mm=guard, trace=trace)
    if width <= 2*guard:
        return dict(result, reason="step_tolerance")
    # Start clear on the selected side regardless of intervening ledges or cavities.
    extreme = 1 if sign > 0 else 0
    separation = sign*(_bounds(fixed)[extreme][axis]-_bounds(moving)[1-extreme][axis])
    offset = max(0., separation)+max(.1, width)
    for _ in range(budget):
        pose = _shift(moving, axis, sign*offset)
        query = BRepExtrema_DistShapeShape(pose, fixed)
        if not query.IsDone() or not query.NbSolution() or query.InnerSolution():
            return dict(result, reason="distance_query")
        gap = query.Value()
        if not math.isfinite(gap) or gap < 0:
            return dict(result, reason="invalid_gap")
        trace.append(dict(offset_mm=offset, distance_mm=gap))
        # Distance between sets decreases by at most the translation length.
        # Never bisect on overlap: it need not be monotone along insertion.
        if gap > offset+guard:
            return dict(result, status="clear_to_saved_pose")
        if gap > 1.01*guard:
            offset = max(0., offset-(gap-guard))
            continue
        if gap <= 1e-7:
            return dict(result, reason="lost_outer_clearance")
        inner = max(0., offset-width)
        volume, common = _overlap(_shift(moving, axis, sign*inner), fixed)
        if not volume:
            return dict(result, reason="no_inner_penetration")
        return dict(result, status="bracketed", first_contact_offset_mm=[inner, offset],
                    inner_overlap_mm3=volume, inner_regions=regions(common),
                    near_moving_mm=list(query.PointOnShape1(1).Coord()),
                    near_fixed_mm=list(query.PointOnShape2(1).Coord()))
    return dict(result, reason="distance_budget")
