"""Output-side screening of one cycloidal rest-to-rest index per fixed cycle."""
import math
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Nonnegative, Positive, Source
from .rotary_drive import RotaryDrive, plan_rotary_drive
from .selection_order import screening_only

Milliseconds = Annotated[int, Field(strict=True, ge=1, le=86_400_000)]


class OutputEnvelope(Strict):
    """Derated bounds valid over the entire output speed range in both directions."""
    code: Source
    basis: Source
    inertia_kg_m2: Positive
    speed_rad_s: Positive
    peak_Nm: Positive
    rms_Nm: Positive
    holding_Nm: Positive
    power_W: Positive = Field(description="驱动与吸收两个方向均可用的输出轴机械功率限值")
    total_cost: Nonnegative | None = None

    @model_validator(mode="after")
    def consistent(self):
        if max(self.holding_Nm, self.rms_Nm) > self.peak_Nm:
            raise ValueError("holding and RMS limits cannot exceed peak torque")
        return self


class IndexCycle(Strict):
    load: RotaryDrive
    basis: Source
    law: Literal["cycloidal"]
    angle_rad: float = Field(strict=True, ge=1e-9, le=math.tau, description="单次分度角绝对值，rad")
    cycle_ms: Milliseconds
    move_ms: Milliseconds
    step_ms: Milliseconds
    minimum_dwell_ms: int = Field(strict=True, ge=0, le=86_400_000)
    additional_inertia_kg_m2: Nonnegative
    other_abs_Nm: Nonnegative = Field(description="全周期其余合力矩绝对上界，含补计负载的重力矩")
    options: list[OutputEnvelope] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def validate_cycle(self):
        if self.load.states:
            raise ValueError("use empty states for a prescribed cycloidal motion")
        if self.move_ms % self.step_ms or self.move_ms + self.minimum_dwell_ms > self.cycle_ms:
            raise ValueError("move must be on the timing grid and leave the required dwell")
        if len({o.code.strip().casefold() for o in self.options}) != len(self.options):
            raise ValueError("duplicate output option")
        return self


def _demand(angle, cycle_ms, inertia, bias, move_ms):
    duration = move_ms / 1000
    speed = 2 * angle / duration
    acceleration = math.tau * angle / duration**2
    amplitude = inertia * acceleration
    # Average |sin| = 2/pi and average sin² = 1/2 over the motion.
    rms = math.sqrt(bias**2 + (move_ms / cycle_ms) *
                    (4 / math.pi * bias * amplitude + amplitude**2 / 2))
    # Max |sin(x)|(1-cos(x)) = 3 sqrt(3)/4. Sum separate power bounds.
    power = speed * (bias + 3 * math.sqrt(3) / 8 * amplitude)
    return dict(move_ms=move_ms, dwell_ms=cycle_ms - move_ms, inertia_kg_m2=inertia,
                speed_rad_s=speed, acceleration_rad_s2=acceleration, peak_Nm=bias + amplitude,
                holding_Nm=bias if move_ms < cycle_ms else 0., rms_Nm=rms, power_W=power,
                kinetic_energy_J=.5 * inertia * speed**2)


def _failures(option, demand):
    return [key for key in ("inertia_kg_m2", "speed_rad_s", "peak_Nm", "rms_Nm", "holding_Nm", "power_W")
            if demand[key] > getattr(option, key)]


@screening_only
def plan_index_cycle(request: IndexCycle) -> dict:
    load = plan_rotary_drive(request.load)
    inertia = load["inertia_kg_m2"][1] + request.additional_inertia_kg_m2
    bias = load["gravity_amplitude_Nm"] + request.other_abs_Nm
    step = request.step_ms
    last = (request.cycle_ms - request.minimum_dwell_ms) // step

    def at(tick):
        return _demand(request.angle_rad, request.cycle_ms, inertia, bias, tick * step)

    initial = at(request.move_ms // step)
    slowest = at(last)
    options = []
    for option in request.options:
        failed = _failures(option, slowest)
        row = dict(code=option.code, basis=option.basis, total_cost=option.total_cost,
                   limits=option.model_dump(exclude={"code", "basis", "total_cost"}),
                   initial_failures=_failures(option, initial), remaining_failures=failed, trial=None)
        options.append(row)
        if failed:
            continue
        # With a fixed cycle, all upper bounds are non-increasing in move duration.
        lo, hi = request.move_ms // step, last
        while lo < hi:
            mid = (lo + hi) // 2
            if _failures(option, at(mid)):
                lo = mid + 1
            else:
                hi = mid
        row["trial"] = at(lo)
        if lo * step > request.move_ms:
            row["previous_step_failures"] = _failures(option, at(lo - 1))
    valid = [row for row in options if row["trial"]]
    priced = bool(valid) and all(row["total_cost"] is not None for row in valid)
    best = min(valid, key=lambda r: (r["total_cost"] if priced else 0, r["trial"]["move_ms"],
                                     r["code"]), default=None)
    return dict(status="review_only" if best else "conflict" if options else "demand_only",
                production_release=False, basis=request.basis, load_basis=request.load.basis,
                load_inertia_kg_m2=load["inertia_kg_m2"], gravity_amplitude_Nm=load["gravity_amplitude_Nm"],
                motion=request.model_dump(mode="json", exclude={"options", "load"}),
                initial=initial, slowest=slowest, options=options, cost_compared=priced and len(valid) > 1,
                trial_code=best["code"] if best else None,
                pending=["motion_law", "load_completeness", "output_limits", "transmission",
                         "braking_and_thermal", "dwell_and_clearance"])
