"""Check a row of rectangular infill panels against measured opening and divider planes.

Use a common assembly frame (mm). Input x follows the row, y spans the opening
and z is normal to the panels. A signed gap describes the nominal envelope
only. It cannot prove clearance at the grooves of an extrusion or safe fit.
"""
import argparse
import json
import math
from pathlib import Path


def _interval(values):
    if (not isinstance(values, (list, tuple)) or len(values) != 2
            or not all(type(x) in (float, int) and math.isfinite(x) for x in values)
            or values[0] >= values[1]):
        raise ValueError("expected two increasing finite plane coordinates")
    return values


def check(data):
    """Measure each exposed edge; never divide a total free span equally by assumption."""
    x0, x1 = _interval(data["opening_x_mm"])
    y0, y1 = _interval(data["opening_y_mm"])
    panels, dividers = data["panels"], data["dividers"]
    if not panels or len(panels) != len(dividers) + 1:
        raise ValueError("expected one panel per bay")
    ids = set()
    for item in [*panels, *dividers]:
        name = item["instance"]
        if not isinstance(name, str) or not name.strip() or name in ids:
            raise ValueError("expected unique instance names")
        ids.add(name)
        for axis in ("x_mm", "y_mm", "z_mm"):
            _interval(item[axis])
    panels = sorted(panels, key=lambda p: p["x_mm"][0])
    dividers = sorted(dividers, key=lambda p: p["x_mm"][0])
    splits = []
    left = x0
    for i, divider in enumerate(dividers):
        a, b = divider["x_mm"]
        lo, hi = divider["y_mm"]
        if not left < a < b < x1 or lo > y0 or hi < y1:
            raise ValueError("divider must separate adjacent bays across their full height")
        left = b
        first, second = panels[i:i + 2]
        for neighbor in (first, second):
            near, far = divider["z_mm"]
            p, q = neighbor["z_mm"]
            if max(p, near) >= min(q, far):
                raise ValueError("panel and divider do not overlap in depth")
        end, start = first["x_mm"][1], second["x_mm"][0]
        splits.append(dict(instance=divider["instance"], panel_span_mm=start - end,
                           first_gap_mm=a - end, divider_width_mm=b - a, second_gap_mm=start - b))
    gaps = []
    for i, panel in enumerate(panels):
        a, b = panel["x_mm"]
        lo, hi = panel["y_mm"]
        low = dividers[i - 1]["x_mm"][1] if i else x0
        high = dividers[i]["x_mm"][0] if i < len(dividers) else x1
        if max(low, a) >= min(high, b) or max(y0, lo) >= min(y1, hi):
            raise ValueError("panel cannot be assigned to its bay")
        gaps.append(dict(instance=panel["instance"], x_min_mm=a - low, x_max_mm=high - b,
                         y_min_mm=lo - y0, y_max_mm=y1 - hi))
    minimum = min(row[k] for row in gaps for k in ("x_min_mm", "x_max_mm", "y_min_mm", "y_max_mm"))
    return dict(edge_gaps=gaps, divider_spans=splits, minimum_mm=minimum,
                state="overlap" if minimum < 0 else "contact" if minimum == 0 else "separated")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    print(json.dumps(check(json.loads(args.file.read_text(encoding="utf-8-sig"))),
                     ensure_ascii=False, indent=2, allow_nan=False))
