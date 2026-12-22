"""Compare located horizontal purchase dimensions to the nominated axial features."""
import math
import re
from typing import Literal

from pydantic import Field

from .ir.common import Strict
from .learn.thread_symbols import _paths
from .pdf_delivery import MM_PER_POINT


class AxialCallout(Strict):
    feature: Literal["overall", "flat_length", "flat_from_low", "flat_from_high",
                     "step_from_low", "step_from_high", "thread_from_low", "thread_from_high"]
    line_midpoint_mm: tuple[float, float]
    scale: float = Field(gt=0, le=100)
    basis: str = Field(min_length=1, max_length=200, pattern=r"\S")


def _locate(mark, segments, text):
    x, y = mark.line_midpoint_mm
    found = [(min(a, c), max(a, c), b) for (a, b), (c, d) in segments
             if abs(b-d) < .04 and abs((a+c)/2-x) < .2 and abs(b-y) < .2 and abs(a-c) >= 4]
    if len(found) != 1:
        raise ValueError("ambiguous_dimension_line")
    left, right, base = found[0]
    for end in (left, right):
        if not any(abs(a-end) < .08 and abs(c-end) < .08 and min(b, d) <= base-2
                   and max(b, d) >= base+.1 for (a, b), (c, d) in segments):
            raise ValueError("missing_dimension_extension")
    # Include the whole space between the witnesses. Never search for a matching substring.
    raw = text.get_text_bounded(left/MM_PER_POINT, (base+.45)/MM_PER_POINT,
                                right/MM_PER_POINT, (base+4.55)/MM_PER_POINT).strip()
    if not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,6})?", raw):
        raise ValueError("ambiguous_dimension_text")
    value = float(raw)
    if value <= 0 or abs(right-left-value*mark.scale) > .10:
        raise ValueError("dimension_line_scale_mismatch")
    return dict(feature=mark.feature, pdf_mm=value, line_mm=[round(v, 4) for v in (left, right, base)])


def locate_callouts(marks, page, text, lines, rows=(), thread=None):
    segments = [(a, b) for path in _paths(page) for a, b in zip(path, path[1:])]
    scales = [int(m[1])/int(m[2]) for line in lines
              if (m := re.fullmatch(r"([1-9][0-9]{0,3})\s*[:∶]\s*([1-9][0-9]{0,3})", line))]
    result = []
    for mark in marks:
        if len(scales) != 1 or not math.isclose(scales[0], mark.scale):
            raise ValueError("purchase_scale_unverified")
        record = _locate(mark, segments, text)
        if any(r["line_mm"] == record["line_mm"] or r["feature"] == mark.feature for r in result):
            raise ValueError("duplicate_dimension_binding")
        result.append(record)
    from .learn.turned_symbol import trace_symbol

    total = next((r for r in result if r["feature"] == "overall"), None)
    for mark, record in zip(marks, result):
        if mark.feature.startswith(("step_", "thread_")):
            trace = trace_symbol(record, total, segments, rows, thread, mark.scale)
            if trace:
                record["symbol_trace"] = trace
            elif mark.feature.startswith("thread_"):
                raise ValueError("thread_symbol_not_verified")
    return result


def compare_callouts(records, rows):
    if not records:
        return []
    outer = [r for r in rows if r[0] == "外圆"]
    a, b = outer[0][3], outer[-1][4]
    values = {"overall": b-a}
    flats = sorted(r for r in rows if r[0].startswith("F"))
    if len(flats) == 2:
        _, _, _, lo, hi, z, end = flats[0]
        if z == end and z < 0 and tuple(flats[1][3:]) == (lo, hi, -z, -z):
            values.update(flat_length=hi-lo, flat_from_low=lo-a, flat_from_high=b-hi)
    bores = [r for r in rows if r[0].startswith("B") and r[1] == "X" and r[2] == 0]
    if len(bores) == 2:
        u, v = bores
        if (u[0] == v[0] and u[3] == a and v[4] == b and u[4] == v[3]
                and u[5] == u[6] and v[5] == v[6] and u[5] != v[5]):
            values.update(step_from_low=u[4]-a, step_from_high=b-u[4])
    for r in records:
        if "symbol_trace" in r:
            status = "symbol_span_only" if r["feature"].startswith("thread_") else "binding_rejected"
            r.update(status=status, step_mm=None, delta_mm=None)
            continue
        if r["feature"] not in values:
            raise ValueError("unsupported_dimension_binding")
        nominal = round(values[r["feature"]], 6)
        delta = round(nominal-r["pdf_mm"], 6)
        r.update(step_mm=nominal, delta_mm=delta, status="nominal_match" if delta == 0 else "review_required")
    return records


def symbol_notes(records):
    for r in records:
        if trace := r.get("symbol_trace"):
            if r["status"] == "binding_rejected":
                yield "孔深绑定已驳回，禁止按该读数标注孔深。"
            yield (f"外螺纹符号段 {trace['symbol_span_mm']:g}　孔肩投影约 "
                   f"{trace['shoulder_projection_mm']:g}　有效牙长待核")
