"""Screen one cylindrical mating land against a contiguous stepped bore."""
from decimal import Decimal

from pydantic import Field, model_validator

from .axial_insertion import InsertionBand
from .ir.common import Strict
from .hollow_insert import HollowInsert, insert_profiles


class MatingLand(Strict):
    part: str = Field(min_length=1, max_length=80, pattern=r"\S")
    basis: str = Field(min_length=1, max_length=400, pattern=r"\S")
    bore: str = Field(pattern=r"^B[1-9][0-9]{0,2}$")
    start_mm: float = Field(ge=-100000, le=100000)
    end_mm: float = Field(ge=-100000, le=100000)
    diameter_mm: float = Field(ge=0.000001, le=100000)
    insertion_profile: list[InsertionBand] | None = Field(default=None, min_length=1, max_length=64)
    hollow_insert: HollowInsert | None = None
    required_radial_gap_mm: float = Field(default=0, ge=0, le=100000)
    max_diameter_mm: float | None = Field(default=None, ge=0.000001, le=100000)
    max_axis_offset_mm: float | None = Field(default=None, ge=0, le=100000)

    @model_validator(mode="after")
    def check_limits(self):
        if self.hollow_insert:
            insert_profiles(self)
        if self.start_mm >= self.end_mm:
            raise ValueError("mating land must have positive length")
        if self.max_diameter_mm is not None and self.max_diameter_mm < self.diameter_mm:
            raise ValueError("maximum diameter below nominal")
        return self


def _mm(value):
    return Decimal(str(value))


def _gap_budget(land, lower, indices):
    """Signed limits. Equality means contact unless a positive gap is specified."""
    goal = _mm(land.required_radial_gap_mm)
    budget = lower - _mm(land.diameter_mm) - 2*goal
    diameter = None if land.max_diameter_mm is None else _mm(land.max_diameter_mm)
    offset = None if land.max_axis_offset_mm is None else _mm(land.max_axis_offset_mm)
    diameter_limit = None if offset is None else lower - 2*(goal + offset)
    offset_limit = None if diameter is None else (lower - diameter)/2 - goal
    # Unknown consumption is nonnegative. Even a partial stack can rule out a target.
    best = budget
    if diameter is not None:
        best -= diameter - _mm(land.diameter_mm)
    if offset is not None:
        best -= 2*offset
    if best < 0 or (best == 0 and goal == 0):
        status = "insufficient"
    elif diameter is None or offset is None:
        status = "missing_limits"
    else:
        status = "within_rigid_budget"
    return dict(status=status, limiting_band_indices=indices, bore_min_mm=float(lower),
                required_radial_gap_mm=float(goal), strict=goal == 0,
                diameter_growth_plus_twice_offset_limit_mm=float(budget),
                diameter_limit_at_declared_offset_mm=None if diameter_limit is None else float(diameter_limit),
                offset_limit_at_declared_diameter_mm=None if offset_limit is None else float(offset_limit),
                radial_shortfall_lower_bound_mm=float(max(Decimal(0), -best/2)),
                production_release=False)


def screen_land(land, tolerances, rows):
    """Use pre-fillet stations. Never substitute nominal dimensions for absent bounds."""
    missing = [key for key in ("max_diameter_mm", "max_axis_offset_mm") if getattr(land, key) is None]
    limits = {t.diameter_mm: t.plus_minus_mm for t in tolerances if t.bore == land.bore}
    cursor = land.start_mm
    bands = []
    lowers = []
    for name, axis, _, a, b, d, end_d in rows:
        if name != land.bore:
            continue
        lo, hi = max(a, land.start_mm), min(b, land.end_mm)
        if hi <= lo:
            continue
        if lo != cursor or d != end_d or d not in limits:
            raise ValueError("mating_land_requires_contiguous_toleranced_cylinders")
        cursor = hi
        lower = _mm(d) - _mm(limits[d])
        lowers.append(lower)
        upper = _mm(d) + _mm(limits[d])
        trial = (lower - _mm(land.diameter_mm))/2
        bound = None if missing else (lower - _mm(land.max_diameter_mm))/2 - _mm(land.max_axis_offset_mm)
        bands.append(dict(axis=axis, start_mm=lo, end_mm=hi, bore_min_mm=float(lower),
                          bore_max_mm=float(upper), nominal_land_radial_gap_at_min_bore_mm=float(trial),
                          worst_radial_gap_mm=None if bound is None else float(bound)))
    if cursor != land.end_mm:
        raise ValueError("mating_land_outside_bore")
    trial_min = min(b["nominal_land_radial_gap_at_min_bore_mm"] for b in bands)
    worst = None if missing else min(b["worst_radial_gap_mm"] for b in bands)
    if missing:
        state = "missing_limits"
    elif worst < 0:
        state = "possible_interference"
    elif worst == 0:
        state = "possible_contact"
    else:
        state = "positive_rigid_gap"
    minimum = min(lowers)
    budget = _gap_budget(land, minimum, [i for i, lower in enumerate(lowers) if lower == minimum])
    return dict(status=state, missing=missing, bands=bands, worst_radial_gap_mm=worst, gap_budget=budget,
                nominal_land_radial_gap_at_min_bore_mm=trial_min, production_release=False)


def land_labels(land, report):
    trial = report["nominal_land_radial_gap_at_min_bore_mm"]
    first = f"{land.bore} 孔下限对名义 Φ{land.diameter_mm:g} 同轴段　最小单边 {trial:g} mm"
    if report["missing"]:
        names = {"max_diameter_mm": "外径上限", "max_axis_offset_mm": "最大偏心"}
        second = "待核"+"、".join(names[k] for k in report["missing"])+"，最坏间隙未定。"
    else:
        label = {"possible_interference": "可能干涉", "possible_contact": "可能接触",
                 "positive_rigid_gap": "有余隙"}[report["status"]]
        second = f"刚性试算　最坏单边 {report['worst_radial_gap_mm']:g} mm　{label}"
    span = f"{report['bands'][0]['axis']} {land.start_mm:g} 至 {land.end_mm:g}"
    budget = report["gap_budget"]
    limit = budget["diameter_growth_plus_twice_offset_limit_mm"]
    target = "避免接触" if budget["strict"] else f"单边至少 {land.required_radial_gap_mm:g}"
    sign = "<" if budget["strict"] else "≤"
    flag = "　条件不足" if budget["status"] == "insufficient" else ""
    third = f"刚性{target}　外径增量 + 2×偏心 {sign} {limit} mm{flag}"
    return [f"配合段 {span} mm　{first}", second, third]
