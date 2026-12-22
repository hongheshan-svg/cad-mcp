"""Axial sweep of a declared free-state stepped OD through a straight stepped bore."""
from decimal import Decimal

from pydantic import Field, model_validator

from .ir.common import Strict


class InsertionBand(Strict):
    start_mm: float = Field(ge=-100000, le=100000)
    end_mm: float = Field(ge=-100000, le=100000)
    diameter_mm: float = Field(ge=0.000001, le=100000)

    @model_validator(mode="after")
    def positive_length(self):
        if self.end_mm <= self.start_mm:
            raise ValueError("insertion band must have positive length")
        return self


def _dec(value):
    return Decimal(str(value))


def _sweep(profile, bore, limits, from_low):
    # q is remaining travel. Positions relative to final are -q from low, +q from high.
    travel = (_dec(profile[-1].end_mm)-_dec(bore[0][3]) if from_low else
              _dec(bore[-1][4])-_dec(profile[0].start_mm))
    pairs = []
    for i, band in enumerate(profile):
        s, t = _dec(band.start_mm), _dec(band.end_mm)
        for j, (_, _, _, start, end, diameter, _) in enumerate(bore):
            a, b = _dec(start), _dec(end)
            left, right = (s-b, t-a) if from_low else (a-t, b-s)
            lo, hi = max(Decimal(0), left), min(travel, right)
            if hi <= lo:
                continue  # A shoulder resting on an end face does not pass through it.
            gap = (_dec(diameter)-_dec(band.diameter_mm))/2
            margin = gap - _dec(limits[diameter])/2
            pairs.append(dict(profile_index=i, bore_index=j, nominal_radial_gap_mm=float(gap),
                              min_bore_radial_gap_mm=float(margin), overlaps_at_final=left < 0 < right,
                              travel_enter_mm=float(travel-hi), travel_exit_mm=float(travel-lo)))
    critical = min(pairs, key=lambda p: p["min_bore_radial_gap_mm"])
    nominal = min(p["nominal_radial_gap_mm"] for p in pairs)
    if nominal < 0:
        status = "nominal_interference"
    elif critical["min_bore_radial_gap_mm"] <= 0:
        status = "contact_risk"
    else:
        status = "nominal_land_clear_at_min_bore"
    return dict(status=status, travel_mm=float(travel), pairs=pairs, critical=critical,
                nominal_radial_gap_mm=nominal, min_bore_radial_gap_mm=critical["min_bore_radial_gap_mm"])


def insertion_review(land, tolerances, rows):
    profile = land.insertion_profile
    if not profile or any(a.end_mm != b.start_mm for a, b in zip(profile, profile[1:])):
        raise ValueError("insertion_profile_not_contiguous")
    if not any((p.start_mm, p.end_mm, p.diameter_mm) ==
               (land.start_mm, land.end_mm, land.diameter_mm) for p in profile):
        raise ValueError("insertion_profile_land_mismatch")
    bore = [r for r in rows if r[0] == land.bore]
    outer = [r for r in rows if r[0] == "外圆"]
    limits = {t.diameter_mm: t.plus_minus_mm for t in tolerances if t.bore == land.bore}
    if (not bore or not outer or bore[0][3] != outer[0][3] or bore[-1][4] != outer[-1][4]
            or any(a[4] != b[3] for a, b in zip(bore, bore[1:]))
            or any(axis != "X" or offset != 0 or a >= b or d != end_d or d not in limits
                   for _, axis, offset, a, b, d, end_d in bore)
            or land.start_mm < bore[0][3] or land.end_mm > bore[-1][4]):
        raise ValueError("insertion_requires_toleranced_axial_through_bore")
    return dict(x_min_mm=bore[0][3] or 0, x_max_mm=bore[-1][4], from_low_x=_sweep(profile, bore, limits, True),
                from_high_x=_sweep(profile, bore, limits, False),
                scope="declared_nominal_od_coaxial_pre_fillet", production_release=False)


def insertion_labels(review):
    captions = {"nominal_interference": "名义干涉", "contact_risk": "可能接触",
                "nominal_land_clear_at_min_bore": "同轴有隙"}
    for side, key in (("x_min_mm", "from_low_x"), ("x_max_mm", "from_high_x")):
        result = review[key]
        yield (f"从 X={review[side]:g} 端装入　{captions[result['status']]}　"
               f"孔下限对名义外径单边 {result['min_bore_radial_gap_mm']:g} mm")
