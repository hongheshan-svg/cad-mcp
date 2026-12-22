"""Common rear stop for straight trial pins across through and blind interfaces."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from typing import Annotated

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Nonnegative, Positive, Source

Signed = Annotated[float, Field(strict=True, ge=-1e12, le=1e12)]


class PinStation(Strict):
    name: Source
    through_mm: tuple[Positive, Positive] = Field(description="从背面到结合面的贯穿厚度上下限")
    gap_mm: tuple[Nonnegative, Nonnegative] = Field(description="两安装面之间间隙上下限")
    blind_wall_min_mm: Positive = Field(description="接收孔或槽的最短直壁深度，不含尖底")
    rear_clearance_mm: Nonnegative = Field(description="销尾相对于背面至少内缩量")
    through_overlap_min_mm: Positive
    blind_overlap_min_mm: Positive
    bottom_clearance_mm: Nonnegative


class TrialPin(Strict):
    name: Source
    length_mm: tuple[Positive, Positive] = Field(description="平端圆柱包络总长上下限")


class PinSpan(Strict):
    basis: Source
    inset_mm: Signed = Field(description="销尾相对贯穿件背面向内为正，负值表示突出")
    stop_error_mm: Nonnegative = Field(description="相对背面的双向等幅定位误差")
    increment_mm: Positive | None = Field(None, description="可选，工装从零起算的内缩刻度间距")
    stations: list[PinStation] = Field(min_length=1, max_length=2048)
    candidates: list[TrialPin] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_ranges(self):
        for group in (self.stations, self.candidates):
            if len({s.name.strip().casefold() for s in group}) != len(group):
                raise ValueError("duplicate station or candidate")
        if len(self.stations)*len(self.candidates) > 8192:
            raise ValueError("split oversized pin study")
        ranges = [b for s in self.stations for b in (s.through_mm, s.gap_mm)]
        if any(lo > hi for lo, hi in ranges + [p.length_mm for p in self.candidates]):
            raise ValueError("inverted pin study interval")
        return self


def _d(value):
    return Decimal(str(value))


def _grid_stop(low, high, pitch):
    first = (low/pitch).to_integral_value(rounding=ROUND_CEILING)
    last = (high/pitch).to_integral_value(rounding=ROUND_FLOOR)
    if first > last:
        return None
    center = ((low+high)/(2*pitch)).to_integral_value(rounding=ROUND_HALF_UP)
    return min(last, max(first, center))*pitch


def _candidate(req, pin):
    length_min, length_max = map(_d, pin.length_mm)
    stop, error = _d(req.inset_mm), _d(req.stop_error_mm)
    rows = []
    for s in req.stations:
        thin, thick = map(_d, s.through_mm)
        gap_min, gap_max = map(_d, s.gap_mm)
        # Penetration = total length + rear inset - through thickness - gap.
        near = length_min - thick - gap_max - error
        far = length_max - thin - gap_min + error
        lower = max(_d(s.rear_clearance_mm)+error, _d(s.blind_overlap_min_mm)-near)
        upper = min(thin-error-_d(s.through_overlap_min_mm),
                    _d(s.blind_wall_min_mm)-_d(s.bottom_clearance_mm)-far)
        margins = dict(rear=stop-error-_d(s.rear_clearance_mm),
                       through=thin-stop-error-_d(s.through_overlap_min_mm),
                       blind=near+stop-_d(s.blind_overlap_min_mm),
                       bottom=_d(s.blind_wall_min_mm)-far-stop-_d(s.bottom_clearance_mm))
        rows.append(dict(station=s.name, lower_mm=lower, upper_mm=upper,
                         penetration_mm=[float(near+stop), float(far+stop)],
                         margins_mm={k: float(v) for k, v in margins.items()},
                         violations=[k for k, v in margins.items() if v < 0]))
    low = max(r["lower_mm"] for r in rows)
    high = min(r["upper_mm"] for r in rows)
    grid = {}
    if req.increment_mm is not None:
        setting = _grid_stop(low, high, _d(req.increment_mm))
        grid["grid_trial"] = None
        if setting is not None and _d(float(setting)) == setting:
            reserve = min(setting-low, high-setting)
            grid["grid_trial"] = dict(inset_mm=float(setting), reserve_mm=float(reserve),
                                      rearward_allowance_mm=float(setting-low),
                                      forward_allowance_mm=float(high-setting))
    for row in rows:
        for k in ("lower_mm", "upper_mm"):
            row[k] = float(row[k])
    return dict(**grid, name=pin.name, stations=rows, common_inset_mm=[float(low), float(high)] if low <= high else None,
                center_inset_mm=float((low+high)/2) if low <= high else None,
                status="no_common_stop" if low > high else "trial_only" if low <= stop <= high else "adjust_stop")


def plan_pin_span(req: PinSpan) -> dict:
    with localcontext() as ctx:
        ctx.prec = 48
        results = [_candidate(req, pin) for pin in req.candidates]
    out = dict(basis=req.basis, production_release=False, candidates=results,
                pending=["diameter_and_fit", "lead_in_and_retention", "assembly_access",
                         "native_interference", "load_and_deformation"])
    if req.increment_mm is not None:
        trials = [r for r in results if r["grid_trial"] and r["grid_trial"]["reserve_mm"] > 0]
        out.update(increment_mm=req.increment_mm, preferred_trial=None)
        if trials:
            best = max(trials, key=lambda r: r["grid_trial"]["reserve_mm"])
            setting = best["grid_trial"]["inset_mm"]
            pin = next(p for p in req.candidates if p.name == best["name"])
            with localcontext() as ctx:
                ctx.prec = 48
                checked = _candidate(req.model_copy(update={"inset_mm": setting}), pin)
            out["preferred_trial"] = checked
    return out
