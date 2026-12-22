"""Axial stack for a screw seated against a counterbore in a blind tapped joint."""
from fractions import Fraction
import math


SIZES = ("length", "grip", "thread_depth", "pilot_depth")
NOMINAL = {s + "_mm" for s in SIZES}
DEVIATIONS = {s + suffix for s in SIZES for suffix in ("_lower_mm", "_upper_mm")}
INPUTS = NOMINAL | DEVIATIONS | {"min_projection_mm", "min_thread_margin_mm"}


def blind_screw(params: dict) -> dict:
    """Grip includes washers and any gap, measured down to the tapped part.

    Projection is measured to the tip, *not* to the last full thread. The
    drill point never adds usable depth. All limits vary independently.
    """
    if not isinstance(params, dict) or not NOMINAL <= params.keys() <= INPUTS:
        raise ValueError("expected length, grip, thread_depth and pilot_depth in mm")
    limits = bool(DEVIATIONS & params.keys())
    if limits and not DEVIATIONS <= params.keys():
        raise ValueError("supply both signed deviations for all four dimensions")
    for key, value in params.items():
        if type(value) not in (int, float) or not -1e9 <= value <= 1e9:
            raise ValueError(f"invalid dimension {key}")
    values = {key: Fraction(str(v)) for key, v in params.items()}
    minimum = values.get("min_projection_mm")
    margin = values.get("min_thread_margin_mm", 0)
    if (minimum is not None and minimum <= 0) or margin < 0:
        raise ValueError("minimum projection must be positive and margin nonnegative")

    def interval(key):
        nominal = values[key + "_mm"]
        lo = nominal + values.get(key + "_lower_mm", 0)
        hi = nominal + values.get(key + "_upper_mm", 0)
        if nominal <= 0 or not 0 < lo <= hi:
            raise ValueError(f"invalid {key} interval")
        return lo, hi

    length, grip, thread, pilot = map(interval, SIZES)
    low, high = length[0] - grip[1], length[1] - grip[0]
    spare = thread[0] - high
    straight = pilot[0] - high
    failures = []
    if thread[1] > pilot[0]:
        failures.append("thread_beyond_pilot")
    if low <= 0 or (minimum is not None and low < minimum):
        failures.append("insufficient_projection")
    if spare < margin:
        failures.append("thread_depth_exceeded" if spare < 0 else "thread_margin")
    if straight <= 0:
        failures.append("no_straight_pilot_reserve")

    # Vary one nominal at a time, keeping signed deviations fixed.
    # Thread reserve permits equality, straight pilot reserve never does.
    def window(lower, upper, lower_closed, upper_closed):
        if thread[1] > pilot[0]:
            return None
        lower_closed = lower_closed and lower > 0
        lower = max(lower, 0)
        upper_closed = upper_closed or upper > 10**9
        upper = min(upper, 10**9)
        # Match the decimal values that can be sent back through JSON.
        lo_json, hi_json = Fraction(str(float(lower))), Fraction(str(float(upper)))
        if lo_json != lower:
            lower_closed = lo_json > lower
        if hi_json != upper:
            upper_closed = hi_json < upper
        if lower > upper or (lo_json == hi_json and not (lower_closed and upper_closed)):
            return None
        return dict(min_mm=float(lower), max_mm=float(upper),
                    min_inclusive=lower_closed, max_inclusive=upper_closed)

    stop = min(thread[0] - margin, pilot[0])
    closed = stop < pilot[0]
    length_window = grip_window = None
    if minimum is not None:
        length_window = window(values["length_mm"] + minimum - low,
                               values["length_mm"] + stop - high, True, closed)
        # A positive nominal grip must also remain positive at its lower limit.
        grip_floor = values["grip_mm"] - grip[0]
        lower = values["grip_mm"] + high - stop
        grip_window = window(max(lower, grip_floor), values["grip_mm"] + low - minimum,
                             closed and lower > grip_floor, True)
    result = dict(projection_min_mm=low, projection_max_mm=high,
                  thread_margin_min_mm=spare, straight_pilot_margin_min_mm=straight)
    if any(not math.isfinite(float(v)) or (v and not float(v)) for v in result.values()):
        raise ValueError("result out of range")
    return dict(**{key: float(v) for key, v in result.items()}, failures=failures,
                length_window=length_window, grip_window=grip_window,
                basis="limits" if limits else "nominal", minimum_projection_specified=minimum is not None,
                status="conflict" if failures else "review", geometry_only=True, production_release=False)
