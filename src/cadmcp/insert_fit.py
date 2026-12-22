"""Free dimensions of a cylindrical insert fully seated against a flat floor."""
import math
from decimal import Decimal

from .insert_cover import COVER_INPUTS, cover_overlap


_SIZES = ("bore", "insert", "depth", "length")
_REQUIRED = {f"{key}{suffix}_mm" for key in _SIZES for suffix in ("", "_lower", "_upper")}
_REQUIREMENTS = {"require_positive_projection": "always_proud", "require_positive_clearance": "positive_clearance"}


def insert_fit(params: dict) -> dict:
    """Independent worst-case limits, signed deviations, positive projection outwards."""
    if not isinstance(params, dict) or not _REQUIRED <= params.keys():
        raise ValueError("bore, insert, depth and length each require nominal, lower and upper values in mm")
    if params.keys() - _REQUIRED - COVER_INPUTS - {"offset_bound_mm"} - _REQUIREMENTS.keys():
        raise ValueError("unknown insert_fit input")
    for key in params.keys() & _REQUIREMENTS.keys():
        if type(params[key]) is not bool:
            raise ValueError(f"{key} must be boolean")
    params = {k: v for k, v in params.items() if k not in _REQUIREMENTS}
    for key, value in params.items():
        try:
            valid = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError(f"{key} must be a finite dimension")
    # Decimal input arithmetic distinguishes exact tangency from a small
    # positive gap even when decimal deviations are not binary fractions.
    values = {k: Decimal(str(v)) for k, v in params.items()}
    offset = values.get("offset_bound_mm", Decimal(0))
    if offset < 0:
        raise ValueError("offset_bound_mm must be nonnegative")
    limits = {}
    for key in _SIZES:
        nominal = values[key + "_mm"]
        lo = nominal + values[key + "_lower_mm"]
        hi = nominal + values[key + "_upper_mm"]
        if nominal <= 0 or not 0 < lo <= hi:
            raise ValueError(f"invalid {key} nominal or signed deviations")
        limits[key] = (lo, hi)
    bore, insert, depth, length = (limits[k] for k in _SIZES)
    dmin, dmax = bore[0] - insert[1], bore[1] - insert[0]
    pmin, pmax = length[0] - depth[1], length[1] - depth[0]
    remaining = dmin / 2 - offset
    for num in (dmin, dmax, dmin / 2, dmax / 2, pmin, pmax, remaining, values["length_mm"] - values["depth_mm"]):
        if not math.isfinite(float(num)) or (num and not float(num)):
            raise ValueError("insert fit exceeds numeric range")
    fit = dict(diametral_min_mm=float(dmin), diametral_max_mm=float(dmax),
               radial_min_mm=float(dmin / 2), radial_max_mm=float(dmax / 2),
               offset_bound_mm=float(offset), remaining_min_mm=float(remaining),
               nominal_projection_mm=float(values["length_mm"] - values["depth_mm"]),
               projection_min_mm=float(pmin), projection_max_mm=float(pmax),
               positive_clearance=remaining > 0, always_proud=pmin > 0, geometry_only=True)
    if values.keys() & COVER_INPUTS:
        fit.update(cover_overlap(values, limits, fit))
    return fit


def unmet_requirements(report: dict) -> list[str]:
    """Apply only design conditions explicitly requested in this calculation."""
    if report["kind"] != "insert_fit":
        return []
    return [name for name, result in _REQUIREMENTS.items()
            if report["inputs"].get(name) and not report["result"][result]]
