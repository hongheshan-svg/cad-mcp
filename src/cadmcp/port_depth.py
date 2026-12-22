"""Process-grid search for one terminal cylindrical length, excluding its point."""
from decimal import Decimal
from typing import Annotated

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Source
from .port_body import Size

Angle = Annotated[float, Field(strict=True, ge=30, le=180)]


class PortDepthWindow(Strict):
    basis: Source
    port: Source
    shortest_mm: Size
    longest_mm: Size
    step_mm: Size
    error_mm: float = Field(strict=True, ge=0, le=10000)
    point_min_deg: Angle
    point_max_deg: Angle

    @model_validator(mode="after")
    def check_range(self):
        if self.shortest_mm > self.longest_mm or self.point_min_deg > self.point_max_deg:
            raise ValueError("reversed terminal length or point angle limits")
        if self.shortest_mm-self.error_mm < .001 or self.longest_mm+self.error_mm > 10000:
            raise ValueError("terminal length outside modelling limits")
        return self


def search_depth(req, window, evaluate):
    """A longer last band or a sharper drill adds material to the cut.

    Required intersections are monotone increasing, containment and isolation
    monotone decreasing. Search separately so a narrow window is not skipped.
    """
    target = next((p for p in req.ports if p.name == window.port), None)
    if not target or not window.point_min_deg <= target.point_deg <= window.point_max_deg:
        raise ValueError("check target port and nominal point angle")
    start, end, step, error = (Decimal(str(x)) for x in (
        window.shortest_mm, window.longest_mm, window.step_mm, window.error_mm))
    last = int((end-start)//step)
    nominal = Decimal(str(target.bands[-1].length_mm))
    samples = {}

    def at(i, deep):
        if (i, deep) not in samples:
            length = start+step*i
            actual = float(length+error if deep else length-error)
            angle = window.point_min_deg if deep else window.point_max_deg
            port = target.model_copy(update=dict(point_deg=angle, bands=[
                *target.bands[:-1], target.bands[-1].model_copy(update=dict(length_mm=actual))]))
            samples[i, deep] = dict(setting_mm=float(length), actual_mm=actual, point_deg=angle,
                                    **evaluate(port, deep))
        return samples[i, deep]

    def first_true(test):
        lo, hi = 0, last+1
        while lo < hi:
            mid = (lo+hi)//2
            if test(mid):
                hi = mid
            else:
                lo = mid+1
        return lo

    high = first_true(lambda i: not at(i, True)["passed"])-1
    # Test connection only within the contained range. Outside the stock
    # overlapping drill shapes could meet entirely in free space.
    low = first_true(lambda i: i > high or at(i, False)["passed"])
    report = dict(port=target.name, grid_count=last+1, window_mm=None, selected_mm=None,
                  next_deeper=at(high+1, True) if high < last else None,
                  next_shallower=at(min(low-1, high), False) if low and high >= 0 else None)
    if low > high:
        return None, report
    floor = int((max(nominal, start)-start)//step)
    i = min((max(low, min(high, k)) for k in (floor, floor+1)),
            key=lambda k: (abs(start+step*k-nominal), k))
    value = float(start+step*i)
    report.update(window_mm=[float(start+step*low), float(start+step*high)], selected_mm=value,
                  shallow=at(i, False), deep=at(i, True))
    if not report["shallow"]["passed"] or not report["deep"]["passed"]:
        raise ValueError("inconsistent depth bounds")
    revised = req.model_copy(deep=True)
    selected = next(p for p in revised.ports if p.name == target.name)
    selected.bands[-1] = selected.bands[-1].model_copy(update=dict(length_mm=value))
    return revised, report
