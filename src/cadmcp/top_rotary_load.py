"""Point-mass acceleration envelope for a loaded turn about the top plate normal."""
import math

from pydantic import Field

from .drawing_delivery import Label
from .ir.common import Strict
from .model_payload import Positive
from .pickup_vacuum import CupVacuum, load_case, pressure_screen
from .stepped_joint import _numbers


class TurnDuty(Strict):
    basis: Label = Field(description="带件回转、制动及失源工况的角速度和角加速度上界依据")
    max_speed_deg_s: Positive = Field(description="全程最大角速度绝对值，度/秒")
    max_accel_deg_s2: Positive = Field(description="含紧急制动的最大角加速度绝对值，度/秒²")


def review_turn(turn: TurnDuty, duty, vacuum: CupVacuum, row, *, pitch_mm, pivot_xy_mm,
                position_error_mm, outer_radius_mm) -> dict:
    """Screen the same carried mass as the translation trial, in its cup-pair frame.

    X joins the cups, Z is the vertical turn axis (drive +X). The axis position
    is relative to the cup midpoint. Speed, acceleration and translation peaks
    may coincide in either direction, including during a loss of supply.
    """
    px, py = _numbers(pivot_xy_mm, 2)
    _numbers([pitch_mm, position_error_mm, outer_radius_mm], 3)
    if (duty.vertical_axis != "X" or min(pitch_mm, outer_radius_mm) <= 0
            or position_error_mm < 0 or position_error_mm < row.get("maximum_play_mm", 0.)
            or (vacuum.effective_diameter_mm or 0.) > 2*outer_radius_mm):
        raise ValueError("expected a vertical turn, registered cup dimensions and full position error")
    if "local_x_mm" in row:
        a, b = _numbers(row["local_x_mm"], 2)
        if not math.isclose(b-a, pitch_mm, abs_tol=1e-8, rel_tol=0.):
            raise ValueError("turn pitch does not match the trial pair")
    mass = row["loads"]["mass"]
    if mass["sha256"] != duty.step_sha256:
        raise ValueError("turn mass and shared duty refer to different products")
    cx, cy, cz = _numbers(mass["center_mm"], 3)
    dx, dy, dz = _numbers(mass["center_error_mm"], 3)
    lo, hi = _numbers(mass["center_z_bounds_mm"], 2)
    if lo > cz-dz or hi < cz+dz:
        raise ValueError("turn height bounds exclude the registered center uncertainty")

    # In the rotating frame the additional acceleration at r is
    # (-omega² rx - alpha ry, -omega² ry + alpha rx). Bound the components
    # separately, without cancelling terms or counting them on the vertical axis.
    rx = abs(cx-px)+dx+position_error_mm
    ry = abs(cy-py)+dy+position_error_mm
    omega, alpha = math.radians(turn.max_speed_deg_s), math.radians(turn.max_accel_deg_s2)
    radial = [omega**2*rx, omega**2*ry, 0.]
    tangent = [alpha*ry, alpha*rx, 0.]
    added = [a+b for a, b in zip(radial, tangent, strict=True)]
    horizontal, vertical = duty.horizontal_accel_mm_s2, duty.vertical_accel_mm_s2

    def combined(h, v):
        return [h+added[0], h+added[1], v]

    motions = {"normal": combined(horizontal, vertical), "holding": [0., 0., 0.]}
    for name, stop in duty.loss_cases.items():
        motions["stop:"+name] = combined(max(horizontal, stop.horizontal_accel_mm_s2),
                                         max(vertical, stop.vertical_accel_mm_s2))
    cases = {}
    for name, accel in motions.items():
        case = load_case(duty, accel, mass, pitch_mm, position_error_mm, vacuum.capacity)
        cases[name] = dict(case, accel_abs_mm_s2=accel)
    pressure = pressure_screen(vacuum, cases, outer_radius_mm)
    if vacuum.loss and any(vacuum.loss.required_ms < stop.supported_ms for stop in duty.loss_cases.values()):
        pressure["issues"].append("loss_horizon_shorter_than_shared_duty")
    issues = list(dict.fromkeys([issue for c in cases.values() for issue in c["issues"]]+pressure["issues"]))
    return dict(scope="point_mass_turn_about_vertical_plate_normal", source=turn.model_dump(mode="json"),
                pivot_xy_mm=[px, py], center_to_axis_abs_upper_mm=[rx, ry], pitch_mm=pitch_mm,
                position_error_mm=position_error_mm, centripetal_accel_mm_s2=radial,
                tangential_accel_mm_s2=tangent, added_accel_mm_s2=added,
                cases=cases, pressure=pressure, issues=issues,
                pending=["distributed_inertia", "yaw_torque", "combined_rotary_capacity",
                         "seal", "loss_retention", "actual_stop_profile"],
                lifting_verified=False, motion_authorized=False, production_release=False)
