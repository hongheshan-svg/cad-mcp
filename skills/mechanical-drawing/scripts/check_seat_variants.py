"""Compare one open cylinder-seat channel in two local part frames, in mm.

The channel opens to +X, is centered on Y=0, and ends in two equal 90°
internal rounds parallel to Z. Native cylindrical faces and the cylinders
array must have the same traversal order. Supply the original part readback
and the procurement STEP face export, optionally the width read from the PDF.
This checks the channel only. It cannot approve a revision or a mounting fit.
"""
import argparse
import json
import math
from pathlib import Path


EPS = 1e-6  # Numerical comparison of nominal CAD data, not a machining allowance.


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("expected a finite number")
    return value


def _xyz(value):
    if not isinstance(value, list) or len(value) != 3:
        raise ValueError("expected three coordinates")
    return tuple(_number(v) for v in value)


def _vertical(axis):
    x, y, z = _xyz(axis)
    return max(abs(x), abs(y), abs(abs(z) - 1)) <= EPS


def _native_rows(data):
    areas = [_number(f["area"]) for f in data["faces"] if f["type"] == "cylinder"]
    if len(areas) != len(data["cylinders"]):
        raise ValueError("cylinder and area counts differ")
    for index, (row, area) in enumerate(zip(data["cylinders"], areas, strict=True)):
        if not _vertical(row["axis"]):
            continue
        x, y, _ = _xyz(row["origin_mm"])
        radius = _number(row["radius_mm"])
        rims = row["circular_rims"]
        if radius <= EPS or len(rims) != 2:
            raise ValueError("expected two rim circles and a positive radius")
        ends = []
        for rim in rims:
            a, b, z = _xyz(rim["center_mm"])
            if (not _vertical(rim["axis"]) or math.hypot(x - a, y - b) > EPS
                    or abs(_number(rim["radius_mm"]) - radius) > EPS):
                raise ValueError("inconsistent cylinder rims")
            ends.append(z)
        lo, hi = sorted(ends)
        if hi - lo <= EPS:
            raise ValueError("zero cylinder span")
        # Full bores also have two circular rims. Require a quarter of the lateral area.
        if abs(area - math.pi * radius * (hi - lo) / 2) <= EPS:
            yield index, x, y, radius, lo, hi


def _step_rows(data):
    for index, face in enumerate(data["faces"]):
        if face["surface"] != "CYLINDRICAL_SURFACE" or not _vertical(face["axis"]):
            continue
        x, y, _ = _xyz(face["center_mm"])
        radius, = map(_number, face["parameters"])
        vertices = [_xyz(v) for v in face["vertices_mm"]]
        if radius <= EPS or len(vertices) != 4:
            raise ValueError("expected two arc endpoints at each height")
        lo, hi = min(v[2] for v in vertices), max(v[2] for v in vertices)
        if hi - lo <= EPS:
            raise ValueError("zero STEP cylinder span")
        side = 1 if y > 0 else -1
        expected = [(a, b, z) for z in (lo, hi) for a, b in ((x - radius, y), (x, y + side * radius))]
        if all(any(math.dist(v, target) <= EPS for v in vertices) for target in expected):
            yield index, x, y, radius, lo, hi


def _channel(rows):
    rows = sorted(rows, key=lambda row: row[2])
    if len(rows) != 2:
        raise ValueError(f"expected one pair of root rounds, found {len(rows)} candidates")
    (_, x, y0, r, lo, hi), (_, other_x, y1, other_r, low, high) = rows
    if (y0 >= -EPS or y1 <= EPS
            or max(abs(y0 + y1), abs(x - other_x), abs(r - other_r), abs(lo - low), abs(hi - high)) > EPS):
        raise ValueError("rounds must be symmetric with equal radii and a shared X and Z span")
    # Suppress floating-point noise from converting native metres to millimetres.
    return dict(indices=[a[0] for a in rows], center_x_mm=round(x, 10),
                centers_y_mm=[round(y0, 10), round(y1, 10)], radius_mm=round(r, 10),
                z_span_mm=[round(lo, 10), round(hi, 10)], width_mm=round(_number(y1 - y0 + r + other_r), 10))


def check(data):
    """Compare native and purchase_step records. Return JSON-compatible evidence."""
    result = dict(status="insufficient_evidence", matched=False, issues=[], epsilon_mm=EPS)
    for key, extract in (("native", _native_rows), ("purchase_step", _step_rows)):
        try:
            result[key] = _channel(extract(data[key]))
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            result["issues"].append(f"{key}: {error}")
    if result["issues"]:
        return result
    native, step = result["native"], result["purchase_step"]
    code = data["native"].get("code")
    source = data["purchase_step"].get("source")
    if not isinstance(code, str) or not code.strip() or not isinstance(source, str) or not source.strip():
        result["issues"].append("missing part code or STEP source")
        return result
    result.update(code=code, step_source=source)
    if Path(source).stem.split()[:1] != [code]:
        result["issues"].append("part_code_mismatch")
        return result
    delta = step["width_mm"] - native["width_mm"]
    result["purchase_minus_native_mm"] = delta
    if "drawing_width_mm" in data:
        try:
            printed = _number(data["drawing_width_mm"])
            if printed <= 0:
                raise ValueError("expected a positive width")
        except (ValueError, OverflowError) as error:
            result["issues"].append(f"drawing_width_mm: {error}")
            return result
        result["drawing_width_mm"] = printed
        if abs(printed - step["width_mm"]) > EPS:
            result["issues"].append("purchase_pdf_step_width_mismatch")
    for field in ("width_mm", "radius_mm", "center_x_mm"):
        if abs(native[field] - step[field]) > EPS:
            result["issues"].append(f"native_step_{field}_mismatch")
    if math.dist(native["z_span_mm"], step["z_span_mm"]) > EPS:
        result["issues"].append("native_step_z_span_mismatch")
    result["matched"] = not result["issues"]
    result["status"] = "channel_match" if result["matched"] else "variant_conflict"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("native", type=Path)
    parser.add_argument("purchase_step", type=Path)
    parser.add_argument("--drawing-width-mm", type=float)
    args = parser.parse_args()
    try:
        data = {k: json.loads(getattr(args, k).read_text(encoding="utf-8-sig")) for k in ("native", "purchase_step")}
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.drawing_width_mm is not None:
        data["drawing_width_mm"] = args.drawing_width_mm
    result = check(data)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if result["matched"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
