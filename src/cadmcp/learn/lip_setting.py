"""Choose one free lip height on a bounded adjustment grid, in millimetres."""
from decimal import Context, Decimal, localcontext
import math


def _number(value):
    if type(value) not in (int, float, Decimal):
        raise ValueError("expected a finite millimetre value")
    d = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    if not d.is_finite():
        raise ValueError("expected a finite millimetre value")
    if not d:
        return Decimal(0)
    _json_number(d)
    return d


def _json_number(d):
    value = float(d)
    if not math.isfinite(value) or (not value and d):
        raise ValueError("millimetre value outside the supported numeric range")
    return value


def _pair(values):
    if not isinstance(values, (tuple, list)) or len(values) != 2:
        raise ValueError("expected a [minimum, maximum] pair")
    lo, hi = map(_number, values)
    if lo > hi:
        raise ValueError("inverted input interval")
    return lo, hi


def _interval(lo, hi):
    return [_json_number(lo), _json_number(hi)] if lo <= hi else None


def solve_window(surfaces, compression_mm, z_error_mm, adjustment_mm, step_mm) -> dict:
    """Maximise the least compression slack over all surfaces and both Z error extremes.

    Heights, travel limits and compression limits are inclusive. Grid index zero
    is the lower travel limit, even when that limit is negative.
    """
    if not isinstance(surfaces, dict) or not surfaces:
        raise ValueError("expected named surface intervals")
    if any(not isinstance(key, str) or not key.strip() for key in surfaces):
        raise ValueError("expected nonempty surface names")
    bands = {name: _pair(pair) for name, pair in surfaces.items()}
    cmin, cmax = _pair(compression_mm)
    origin, stop = _pair(adjustment_mm)
    error, step = _number(z_error_mm), _number(step_mm)
    if cmin < 0 or error < 0 or step <= 0:
        raise ValueError("expected nonnegative compression and Z error, positive increment")

    # Span every decimal place including for the grid index, with guard digits
    # for sums. Do not inherit a caller's low precision at an inclusive limit.
    numbers = [origin, stop, step, error, cmin, cmax, *(d for pair in bands.values() for d in pair)]
    precision = max(d.adjusted() for d in numbers) - min(d.as_tuple().exponent for d in numbers) + 6
    with localcontext(Context(prec=precision)):
        limits = {name: (hi+error-cmax, lo-error-cmin) for name, (lo, hi) in bands.items()}
        cases = {
            name: dict(surface_mm=_interval(*bands[name]), allowed_lip_mm=_interval(lo, hi),
                       gap_mm=_json_number(max(0, lo-hi)), compression_mm=None, margin_mm=None)
            for name, (lo, hi) in limits.items()
        }
        lower = max(lo for lo, _ in limits.values())
        upper = min(hi for _, hi in limits.values())
        left, right = max(lower, origin), min(upper, stop)
        result = dict(passed=False, issue=None, lip_z_mm=None, margin_mm=None, cases=cases,
                      common_mm=_interval(lower, upper), window_mm=_interval(left, right),
                      lower_limit_mm=_json_number(lower), upper_limit_mm=_json_number(upper),
                      gap_mm=_json_number(max(0, left-right)), grid_mm=None)
        if left > right:
            result["issue"] = "no_common_compression_window" if lower > upper else "outside_adjustment"
            return result

        index, remainder = divmod(left-origin, step)
        first = origin + (index + bool(remainder))*step
        last = origin + ((right-origin)//step)*step
        if first > last:
            # last is below the window. first can be beyond the travel stop.
            miss = left-last
            if first <= stop:
                miss = min(miss, first-right)
            result.update(issue="no_grid_point", gap_mm=_json_number(miss),
                          adjacent_grid_mm=[_json_number(last), _json_number(first) if first <= stop else None])
            return result

        # Worst compression slack is min(z-lower, upper-z). Its peak is the
        # original midpoint, even if the machine travel clips one side.
        below = origin + ((lower+upper-2*origin)//(2*step))*step
        z = min(last, max(first, below))
        if z < last and lower+upper > 2*z + step:
            z += step
        for name, (lo, hi) in bands.items():
            low, high = lo-error-z, hi+error-z
            cases[name].update(compression_mm=_interval(low, high),
                               margin_mm=_json_number(min(low-cmin, cmax-high)))
        result.update(passed=True, grid_mm=_interval(first, last), lip_z_mm=_json_number(z),
                      margin_mm=_json_number(min(z-lower, upper-z)))
        return result
