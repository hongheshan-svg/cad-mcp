"""Travel of a rigid bolt pattern rotating relative to fixed, measured arc slots."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length

Angle = Annotated[float, Field(strict=True, ge=-360., le=360., allow_inf_nan=False)]


class ArcPin(Strict):
    name: Label
    center_mm: tuple[Coordinate, Coordinate] = Field(description="相对槽板零位时杆中心的两坐标，按 plane_axes")
    max_diameter_mm: Length


class ArcAdjustment(Strict):
    basis: Label
    pivot_mm: tuple[Coordinate, Coordinate] = Field(description="固定旋转中心，按指定正轴的右手平面")
    pins: list[ArcPin] = Field(min_length=1, max_length=64)
    allowance_mm: Length = Field(description="单边预留合计，含净距、杆心位置、槽形和回转误差")
    required_deg: tuple[Angle, Angle] = Field(description="杆组相对槽板的有符号转角范围，须包含零位")

    @model_validator(mode="after")
    def validate_pattern(self):
        a, b = self.required_deg
        if a > 0 or b < 0 or not 0 < b-a < 360:
            raise ValueError("require an ordered sweep through zero of less than one turn")
        if len({p.name for p in self.pins}) != len(self.pins):
            raise ValueError("duplicate pin name")
        if any(math.dist(p.center_mm, self.pivot_mm) < .001 for p in self.pins):
            raise ValueError("pin on rotation axis")
        return self


def _fit(q, pin, slot):
    # The centre of the true slot may be offset from the rotation pivot.
    # Pay that entire offset by triangle inequality at every orientation.
    eccentricity = math.dist(slot["center_mm"], q.pivot_mm)
    free = slot["width_mm"]/2-pin.max_diameter_mm/2-q.allowance_mm-eccentricity-1e-5
    radius = math.dist(pin.center_mm, q.pivot_mm)
    r = slot["radius_mm"]
    if free <= abs(radius-r) or free >= r:
        return None
    # In either round end, the centre-to-end chord must fit the free radius.
    cap = math.degrees(2*math.asin(math.sqrt((free**2-(radius-r)**2)/(4*r*radius))))
    dx, dy = (a-b for a, b in zip(pin.center_mm, q.pivot_mm))
    mid = (slot["start_deg"]+slot["end_deg"])/2
    angle = mid+math.remainder(math.degrees(math.atan2(dy, dx))-mid, 360.)
    window = [slot["start_deg"]-cap-angle, slot["end_deg"]+cap-angle]
    if not window[0] <= 0 <= window[1]:
        return None
    return dict(interval_deg=window, center_offset_mm=eccentricity, pin_radius_from_pivot_mm=radius,
                cap_extension_deg=cap, radial_margin_mm=free-abs(radius-r))


def screen_adjustment(q: ArcAdjustment, slots):
    rows, issues, occupied = [], [], set()
    for pin in q.pins:
        fits = [dict(slot_index=i, **item) for i, slot in enumerate(slots)
                if slot.get("through") and (item := _fit(q, pin, slot))]
        rows.append(dict(pin=pin.name, candidates=fits))
        if len(fits) != 1:
            issues.append(dict(pin=pin.name, reason="ambiguous" if fits else "zero_pose_unproven"))
        elif fits[0]["slot_index"] in occupied:
            issues.append(dict(pin=pin.name, reason="shared_slot"))
        else:
            occupied.add(fits[0]["slot_index"])
    result = dict(status="hold", issues=issues, rows=rows, required_deg=q.required_deg,
                  scope="in_plane_pin_pattern_only", motion_authorized=False, production_release=False,
                  required_interval_covered=False, common_deg=None)
    if not issues:
        low, high = zip(*(row["candidates"][0]["interval_deg"] for row in rows))
        a, b = max(low), min(high)
        result.update(common_deg=[a, b], lower_limit_pin=q.pins[low.index(a)].name,
                      upper_limit_pin=q.pins[high.index(b)].name)
        if a > q.required_deg[0] or b < q.required_deg[1]:
            issues.append(dict(reason="insufficient_common_travel"))
        else:
            result["required_interval_covered"] = True
    return result
