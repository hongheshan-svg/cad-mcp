"""Check a vertical SolidWorks groove dimension with two stacked positive limits.

The nominal is an integer in mm. Supply the dimension line midpoint in paper
millimeters, measured from the lower left. No model or CAD process is modified.
"""
import argparse
import hashlib
import io
import json
import math
from pathlib import Path

import pypdfium2 as pdf

from cadmcp.pdf_delivery import MM_PER_POINT, _drawing_lines


def check_geometry(glyphs, segments, *, x, y, scale, nominal, lower, upper):
    if not (all(math.isfinite(v) for v in (x, y, scale, nominal, lower, upper))
            and 0 < lower < upper and nominal > 0 and scale > 0 and int(nominal) == nominal):
        raise ValueError("expected a positive integer nominal and two increasing positive deviations")
    span = nominal * scale
    lines = [a for (a, b), (c, d) in segments if abs(a - c) < .05 and x - 25 <= a <= x + .1
             and min(b, d) <= y - span / 2 + .1 and max(b, d) >= y + span / 2 - .1]
    if not any(abs(a - x) <= .1 for a in lines):
        raise ValueError("missing full groove dimension line at the planned paper position")
    inside = [(ch, left, bottom, right, top) for ch, left, bottom, right, top in glyphs
              if x - 9 < (left + right) / 2 < x and abs((bottom + top) / 2 - y) < span / 2]
    others = [a for a in lines if a < x - .1]
    if not inside:
        raise ValueError("missing groove limits")
    gap = min(left for _, left, *_ in inside) - max(others) if others else None
    if gap is not None and gap < 1:
        raise ValueError("outer dimension line overlaps or crowds the tolerance text")
    # Rotated text runs bottom to top. The high limit lies left of the low
    # limit. PDF streams may emit both '+' glyphs before either numeric run.
    def column(high):
        chars = [(bottom, ch) for ch, left, bottom, right, top in inside if ((left + right) / 2 < x - 4.5) == high]
        return "".join(ch for _, ch in sorted(chars))

    high, low = column(True), column(False)
    if high != f"{upper:+g}" or low != f"{nominal:g}{lower:+g}":
        raise ValueError(f"unexpected printed nominal or limits: {high!r}, {low!r}")
    return dict(nominal_mm=nominal, upper_mm=upper, lower_mm=lower,
                nearest_outer_line_gap_mm=round(gap, 3) if gap is not None else None)


def verify(path, **params):
    data = Path(path).read_bytes()
    x, y = params["x"], params["y"]
    half = params["nominal"] * params["scale"] / 2
    with pdf.PdfDocument(io.BytesIO(data)) as doc:
        if len(doc) != 1:
            raise ValueError("supply a single drawing sheet")
        page = doc[0]
        tp = page.get_textpage()
        glyphs = []
        for i in range(tp.count_chars()):
            box = tuple(v * MM_PER_POINT for v in tp.get_charbox(i))
            if x - 12 < box[0] < x and y - half - 3 < box[1] < y + half:
                ch = tp.get_text_range(index=i, count=1).strip()
                if ch:
                    glyphs.append((ch, *box))
        lines = _drawing_lines(page, (x - 25, y - half, x + 1, y + half), crossing=True)
        result = check_geometry(glyphs, lines, **params)
    return dict(status="verified", sha256=hashlib.sha256(data).hexdigest(), **result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    for field in ("x", "y", "nominal", "lower", "upper", "scale"):
        parser.add_argument("--" + field, type=float, required=True)
    print(json.dumps(verify(**vars(parser.parse_args())), indent=2))
