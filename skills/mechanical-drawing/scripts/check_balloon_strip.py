"""Check circular BOM marks against a user-identified dimension line and parallel outline.

Coordinates are sheet mm from lower left. Choose x for two vertical lines, y for
horizontal lines. This only measures the stated strip, not arbitrary drawing ink.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path

from cadmcp.pdf_delivery import drawing_view_strokes


def check_strip(page, lines, items, *, axis, dimension, outline, station, min_span, clearance):
    if (axis not in ("x", "y") or not items or len(set(items)) != len(items)
            or not all(math.isfinite(v) for v in (dimension, outline, station, min_span, clearance))
            or min_span <= 0 or clearance < 0 or abs(dimension - outline) <= .2):
        raise ValueError("need distinct items, finite coordinates and two different lines")
    k = 0 if axis == "x" else 1

    def locate(target):
        matches = [((a[k]+b[k])/2, min(a[1-k], b[1-k]), max(a[1-k], b[1-k])) for a, b in lines
                   if abs(a[k]-target) <= .1 and abs(a[k]-b[k]) < .01 and abs(a[1-k]-b[1-k]) >= min_span
                   and min(a[1-k], b[1-k]) <= station <= max(a[1-k], b[1-k])]
        if len(matches) != 1:
            raise ValueError(f"missing or ambiguous reference at {target} mm")
        return matches[0]

    dim, bottom, top = locate(dimension)
    edge, _, _ = locate(outline)
    lo, hi = sorted((dim, edge))
    sign = 1 if edge > dim else -1
    rows = []
    for item in items:
        mark, = [m for m in page["balloons"] if m["item"] == item]
        if (mark["status"] != "clear" or mark["printed_item"]["status"] != "verified"
                or mark["printed_item"]["text"] != item or not mark.get("radial_stroke_mm")
                or not math.dist(mark["radial_stroke_mm"][1], mark["native_tip_mm"]) <= .1):
            raise ValueError(f"unverified leader for {item}")
        box = mark["circle_bounds_mm"]
        center = (box[1-k]+box[3-k])/2
        inside = bottom <= center <= top
        gap = min(box[k]-lo, hi-box[k+2])
        leader = min(sign*(pt[k]-dim) for pt in mark["radial_stroke_mm"])
        if not math.isfinite(gap) or not math.isfinite(leader):
            raise ValueError("invalid geometry")
        rows.append(dict(item=item, circle_gap_mm=round(gap, 4), leader_to_dimension_mm=round(leader, 4),
                         within_dimension_span=inside, clear=inside and gap >= clearance and leader >= clearance))
    return dict(axis=axis, dimension_mm=dim, outline_mm=edge, minimum_mm=clearance, items=rows,
                strip_clear=all(r["clear"] for r in rows), production_release=False)


def check(evidence, sha256, drawing, items, **limits):
    raw = evidence.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError("review digest changed")
    row, = [d for d in json.loads(raw)["drawings"] if d["name"] == drawing]
    pdf = row["pdf"]
    path = (evidence.parent / pdf["file"]).resolve()
    if (path.parent != evidence.parent.resolve() or path.suffix.lower() != ".pdf"
            or pdf["status"] != "verified" or row["native"]["status"] != "verified" or pdf["page_count"] != 1
            or hashlib.sha256(path.read_bytes()).hexdigest() != pdf["sha256"]):
        raise ValueError("expected the original single-page verified print")
    page, = pdf["balloon_frame_print_checks"]
    if page["page"] != 1 or page.get("leader_conflicts"):
        raise ValueError("resolve leader conflicts on the selected sheet first")
    lines = drawing_view_strokes(path, 0, [-1, -1, 10000, 10000])
    result = check_strip(page, lines, items, **limits)
    if hashlib.sha256(path.read_bytes()).hexdigest() != pdf["sha256"]:
        raise ValueError("print changed during measurement")
    return dict(result, drawing=drawing, pdf_sha256=pdf["sha256"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("drawing")
    parser.add_argument("items", nargs="+")
    parser.add_argument("--axis", choices=("x", "y"), required=True)
    for key in ("dimension", "outline", "station", "min-span", "clearance"):
        parser.add_argument("--"+key, type=float, required=True)
    result = check(**vars(parser.parse_args()))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["strip_clear"] else 1)
