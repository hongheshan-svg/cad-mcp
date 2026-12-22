"""Swept installation envelopes in the turned body's local frame at zero travel."""
from fractions import Fraction
import math

from pydantic import Field, model_validator

from .approach import validate_boxes
from .ir.common import Strict
from .joint_preload import Source
from .port_body import Position
from .port_shaft import FittingShaft, shaft_clearance
from .port_tip import AxialTip, tip_clearance

Box = tuple[Position, Position, Position, Position, Position, Position]


class PortInstallation(Strict):
    basis: Source
    axial_tip: AxialTip | None = None
    fitting_shaft: FittingShaft | None = None
    travel_x_mm: tuple[Position, Position]
    clearance_mm: float = Field(strict=True, ge=0, le=10000)
    fitting_box_mm: Box = Field(description="原面距下接头包围盒，坐标均在零位零件系")
    stationary_mm: dict[Source, Box] = Field(min_length=1, max_length=128)
    fitting_neighbours_mm: dict[Source, Box] = Field(default_factory=dict, max_length=128,
        description="随连杆同程、仅需对接头查间距的邻件")

    @model_validator(mode="after")
    def check(self):
        if self.fitting_shaft and self.fitting_shaft.obstacle not in self.fitting_neighbours_mm:
            raise ValueError("shaft must name a co-moving neighbour")
        if self.axial_tip and self.axial_tip.obstacle not in self.stationary_mm:
            raise ValueError("tip must name a stationary obstacle")
        if self.travel_x_mm[0] > self.travel_x_mm[1]:
            raise ValueError("reversed travel")
        if self.stationary_mm.keys() & self.fitting_neighbours_mm.keys():
            raise ValueError("ambiguous neighbour motion")
        validate_boxes({"fitting": self.fitting_box_mm})
        validate_boxes({**self.stationary_mm, **self.fitting_neighbours_mm})
        return self


def _q(value):
    return Fraction(str(value))


def screen_installation(spec, length, diameter, side, original, setting, error, *, ports=()):
    """Sweep X and the fitting's Z offset independently, including their endpoints."""
    fixed = validate_boxes(spec.stationary_mm)
    moving = validate_boxes(spec.fitting_neighbours_mm) if spec.fitting_neighbours_mm else {}
    half, radius = _q(length)/2, _q(diameter)/2
    body = (-half, half, -radius, radius, -radius, radius)
    fitting = list(map(_q, spec.fitting_box_mm))
    shift = (_q(setting)-_q(original))*(1 if side == "+Z" else -1)
    fitting[4] += shift-_q(error)
    fitting[5] += shift+_q(error)
    low, high = map(_q, spec.travel_x_mm)
    threshold = _q(spec.clearance_mm)**2
    profile = None
    if spec.axial_tip:
        tip = spec.axial_tip
        profile = tip_clearance(tip, fixed[tip.obstacle], ports, length, low, high, threshold)
    shaft = None
    if spec.fitting_shaft:
        item = spec.fitting_shaft
        shaft = shaft_clearance(item, moving[item.obstacle], fitting, threshold)
    conflicts, nearest = [], {}
    for part, box in (("body", body), ("fitting", fitting)):
        swept = (box[0]+low, box[1]+high, *box[2:])
        closest = None
        for name, obstacle in sorted({**fixed, **(moving if part == "fitting" else {})}.items()):
            relative = name in moving
            check = box if relative else swept
            gap2 = sum(max(0, obstacle[i]-check[i+1], check[i]-obstacle[i+1])**2 for i in (0, 2, 4))
            if closest is not None and gap2 >= closest and gap2 > threshold:
                continue
            # The projected X intervals are closest throughout this clamped range.
            def clamp(x):
                return float(min(high, max(low, x)))

            interval = list(spec.travel_x_mm) if relative else [
                clamp(obstacle[0]-box[1]), clamp(obstacle[1]-box[0])]
            row = dict(part=part, obstacle=name, co_moving=relative, min_box_gap_mm=math.sqrt(gap2),
                       closest_travel_mm=interval)
            if closest is None or gap2 < closest:
                closest, nearest[part] = gap2, row
            if gap2 <= threshold:
                if part == "body" and profile and profile["obstacle"] == name and profile["passed"]:
                    continue
                if part == "fitting" and shaft and shaft["obstacle"] == name and shaft["passed"]:
                    continue
                conflicts.append(row)
    return dict(passed=not conflicts, nearest=nearest, review=conflicts,
                pairs=len(fixed)*2+len(moving), scope="boxes_and_profiles" if shaft else "boxes_and_tip" if profile else "swept_boxes_only",
                fitting_shaft=shaft,
                axial_tip=profile, production_release=False)
