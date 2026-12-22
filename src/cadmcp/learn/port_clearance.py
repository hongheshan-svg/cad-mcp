"""Bound external clearance of a port bank with independent drive and elbow errors."""
import math
from dataclasses import dataclass
from types import SimpleNamespace

from ..ir.assembly_resolve import apply
from .channel_guide_fit import EPS, angular_gap
from .fitting_index import _rotation
from .seated_rotation import _frame, _split
from .step_pair import _bounds, _mounted
from .translation import _box_gap, _distance

ZERO = (0., 0., 0.)


@dataclass(frozen=True)
class Member:
    shape: object
    angle_loss: float
    gap: float
    owner: int | None = None
    drive_loss: float = 0.
    profile_loss: float = 0.

    def required(self, other):
        # A common rigid motion cancels, but independent indexing errors remain.
        shift = 0. if self.owner == other.owner else self.drive_loss+other.drive_loss
        return (max(self.gap, other.gap)+self.angle_loss+other.angle_loss+shift
                + max(self.profile_loss, other.profile_loss))


def _radius(shape):
    lo, hi = _bounds(shape)
    return math.hypot(*(max(abs(a), abs(b)) for a, b in zip(lo[:2], hi[:2])))


def _loss(radius, degrees):
    return 2*radius*math.sin(math.radians(degrees)/2)


class BankClearance:
    def __init__(self, q, alignment, groups, fixed):
        self.fit = q.fit
        self.angle = q.angle_error_deg
        self.frames, self.bands = [], []
        self.obstacles = {}
        for row in alignment:
            m = row["pose_mm"]
            origin = apply(m, [a+b*q.fit.split_offset_mm for a, b in zip(q.axis_point_mm, q.axis_direction)])
            axis = [math.fsum(a*b for a, b in zip(r, q.axis_direction)) for r in m[:3]]
            frame = _frame(SimpleNamespace(shoulder_mm=origin, axis=axis))
            self.frames.append(frame)
            seat = _mounted(fixed["base/"+row["seat"]], frame)
            self.bands.append(_split(seat))
        for h, group in enumerate(groups):
            for key, shape in group.items():
                self.obstacles[key] = self.member(h, shape, 0., 0.)
        for key, shape in fixed.items():
            if key not in self.obstacles:
                self.obstacles[key] = Member(shape, 0., 0.)
        self.boxes = {k: _bounds(o.shape) for k, o in self.obstacles.items()}

    def member(self, h, shape, angle_loss, gap):
        radius = _radius(_mounted(shape, self.frames[h], copy=False))
        shift = self.fit.radial_play_mm+self.fit.registration_mm+_loss(radius, self.fit.roll_error_deg)
        return Member(shape, angle_loss, gap, h, shift, self.fit.profile_loss_mm)

    def _seat(self, part, port, radius):
        h = part.owner
        frame = self.frames[h]
        below, above, residual = self.bands[h]
        local = _mounted(part.shape, frame, copy=False)
        raw_gap = min(_distance(local, s, ZERO)[0] for s in (below, above))
        floor_max = _bounds(below)[1][2]
        if raw_gap < part.gap:
            return dict(status="insufficient", nominal_gap_mm=raw_gap, region="nominal")

        # The whole lower solid lies on one side of a plane normal to the
        # cylinder axis. Rolling or floating radially cannot alter axial height.
        def height(delta):
            moved = _mounted(part.shape, _rotation(port["point_mm"], port["outward"], delta), copy=False)
            return max(0., _bounds(_mounted(moved, frame, copy=False))[0][2] - floor_max)

        axial = angular_gap(self.angle, radius, self.fit.registration_mm+part.profile_loss,
                            part.gap, height, budget=self.fit.interval_budget, refine=False)

        # First rotate the nominal shape with its carrier. Applying the elbow
        # error before that rotation moves it at most one more indexing chord.
        def separation(delta):
            moved = _mounted(local, _rotation(ZERO, (0., 0., 1.), delta), copy=False)
            gap, overlap = _distance(moved, above, ZERO)
            return 0. if overlap else gap

        loss = self.fit.registration_mm+self.fit.radial_play_mm+part.profile_loss+part.angle_loss
        walls = angular_gap(self.fit.roll_error_deg, _radius(local), loss, part.gap, separation,
                            budget=self.fit.interval_budget, refine=False)
        clear = axial["status"] == walls["status"] == "clear"
        result = dict(status="clear" if clear else "unresolved", nominal_gap_mm=raw_gap,
                      axial_projection=axial, raised_region=walls, split_volume_error_mm3=residual)
        if clear:
            result["gap_lower_mm"] = min(axial["gap_lower_mm"], walls["gap_lower_mm"])
            result["margin_mm"] = result["gap_lower_mm"]-part.gap
        return result

    def check(self, part, seat, valve, radius, *, stem):
        result = self._seat(part, valve["port"], radius)
        failures = [] if result["status"] == "clear" else ["seat_clearance"]
        checks = []
        box = _bounds(part.shape)
        for name, obstacle in self.obstacles.items():
            if name == seat or (stem and name == valve["host"]):
                continue
            required = part.required(obstacle)
            if _box_gap(box, self.boxes[name], ZERO, ZERO) > required+EPS:
                continue
            gap, overlap = _distance(part.shape, obstacle.shape, ZERO)
            if overlap or gap < required+EPS:
                failures.append("external_clearance")
            checks.append(dict(member=name, required_mm=required, gap_mm=gap, overlap_mm3=overlap))
        return dict(seat=result, checks=checks, failures=sorted(set(failures)))
