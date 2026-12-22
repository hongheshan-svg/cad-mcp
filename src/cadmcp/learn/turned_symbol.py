"""Check an end dimension against independent OD, thread-symbol and bore line pairs."""
from math import isclose

# Paper-space vector quantization only, never a machining allowance.
_EPS = .08


def _near(a, b):
    return abs(a-b) <= _EPS


def _pair(lines, left, right, diameter, axis=None):
    spans = [(y, z) for a, b, y in lines if _near(a, left) and _near(b, right)
             for c, d, z in lines if _near(c, left) and _near(d, right) and y < z
             and _near(z-y, diameter) and (axis is None or _near((y+z)/2, axis))]
    return spans[0] if len(spans) == 1 else None


def trace_symbol(record, total, segments, rows, thread, scale):
    """Recognise the simple two-diameter case only. Do not infer effective thread length."""
    outer = [r for r in rows if r[0] == "外圆"]
    bore = sorted((r for r in rows if r[0].startswith("B") and r[1] == "X" and r[2] == 0),
                  key=lambda r: r[3])
    if not total or not thread or len(outer) != 1 or len(bore) != 2:
        return None
    _, _, _, start, end, major, other = outer[0]
    u, v = bore
    if not (major == other == thread.diameter_mm and u[0] == v[0] and u[3] == start
            and v[4] == end and u[4] == v[3] and u[5] == u[6] and v[5] == v[6]
            and u[5] != v[5] and isclose(end-start, total["pdf_mm"], abs_tol=1e-6)):
        return None
    left, right, base = record["line_mm"]
    x0, x1, top = total["line_mm"]
    if top <= base or _near(left, x0) == _near(right, x1) or left < x0-_EPS or right > x1+_EPS:
        return None
    origin, stop = (left, right) if _near(left, x0) else (right, left)
    low = record["feature"].endswith("_low")
    direction = (1 if origin == left else -1)*(1 if low else -1)
    datum = start if low else end

    def project(x):
        return origin+direction*(x-datum)*scale

    # Require the drawing's actual tangent stations, including rounded bore edges.
    def tangent(x, diameter, kind):
        return next((r[3] for r in rows if r[0] == kind and r[4] == x and r[5] == diameter), x)

    lines = [(min(a, c), max(a, c), (b+d)/2) for (a, b), (c, d) in segments
             if abs(b-d) <= .04 and abs(c-a) >= 2 and base-2*major*scale < b < base
             and min(a, c) >= x0-_EPS and max(a, c) <= x1+_EPS]
    if len(lines) > 200:
        return None

    def walls(row, kind, axis=None):
        a, b = sorted(project(tangent(x, row[5], kind)) for x in row[3:5])
        return _pair(lines, a, b, row[5]*scale, axis)

    skin = walls(outer[0], "外圆角")
    if not skin:
        return None
    axis = sum(skin)/2
    if not all(walls(row, "内圆角", axis) for row in bore):
        return None
    # Measure the step from the large bore edge independently of the small bore fillet.
    large = max(bore, key=lambda row: row[5])
    shoulder = project(u[4])
    stations = [x for a, b, y in lines for x in (a, b)
                if _near(x, shoulder) and _near(abs(y-axis), large[5]*scale/2)]
    if len(stations) != 2 or _near(stop, shoulder):
        return None
    inner = [y for a, b, y in lines if _near(a, left) and _near(b, right)
             and large[5]*scale/2+_EPS < abs(y-axis) < major*scale/2-_EPS]
    if len(inner) != 2 or not _near(sum(inner)/2, axis):
        return None
    # Both thread lines must meet the vertical runout projected at the dimension witness.
    for y in inner:
        if not any(_near(a, stop) and _near(c, stop) and abs(b-d) > .01
                   and min(b, d)-_EPS <= y <= max(b, d)+_EPS
                   for (a, b), (c, d) in segments):
            return None
    return dict(symbol_span_mm=record["pdf_mm"], symbol_end_paper_x_mm=stop,
                shoulder_paper_x_mm=round(sum(stations)/2, 4), entry_paper_x_mm=origin,
                shoulder_projection_mm=round(abs(sum(stations)/2-origin)/scale, 4),
                step_depth_mm=round(abs(u[4]-datum), 6), effective_thread_length_verified=False)
