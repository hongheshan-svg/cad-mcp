"""Compare a plate's projected vector circles with independently measured holes.

Run with the repository Python environment. Coordinates originate at the model's
lower left. The projected view needs full straight bottom and right edges.
"""
import argparse
import hashlib
import io
import json
import math
import re
from pathlib import Path

import pypdfium2 as pdf

from cadmcp.pdf_delivery import MM_PER_POINT, _drawing_lines


# Paper registration allowance for line coordinates, never a machining tolerance.
PAPER_MM = 0.08


def outline(lines, width, height):
    """Locate the view by two joined edges, independently of the holes."""
    bottom, right = set(), set()
    for (x, y), (u, v) in lines:
        if abs(y - v) < .01 and abs(abs(u - x) - width) <= PAPER_MM:
            bottom.add((min(x, u), y, max(x, u)))
        if abs(x - u) < .01 and abs(abs(v - y) - height) <= PAPER_MM:
            right.add((x, min(y, v), max(y, v)))
    boxes = {(x, y, r, t) for x, y, r in bottom for u, v, t in right
             if math.dist((r, y), (u, v)) <= PAPER_MM}
    if len(boxes) != 1:
        raise ValueError(f"Expected one bottom/right outline, found {len(boxes)}")
    return boxes.pop()


def circles(lines, box):
    """Accept closed, finely tessellated strokes. Keep duplicate counts."""
    left, bottom, right, top = box
    chain, found = [], {}
    for a, b in lines:
        if not chain or chain[-1] != a:
            chain = [a]
        chain.append(b)
        if b != chain[0]:
            continue
        points, chain = chain[:-1], []
        if len(points) < 12:
            continue
        xs, ys = zip(*points)
        if not (left < min(xs) and max(xs) < right and bottom < min(ys) and max(ys) < top):
            continue
        center = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
        diameter = (max(xs) - min(xs) + max(ys) - min(ys)) / 2
        if diameter < 1 or any(abs(math.dist(p, center) - diameter / 2) > PAPER_MM for p in points):
            continue
        # A partial arc closed by a chord does not define a complete hole.
        angles = sorted(math.atan2(y - center[1], x - center[0]) for x, y in points)
        if max(v - u for u, v in zip(angles, angles[1:] + [angles[0] + math.tau])) > math.pi / 4:
            continue
        key = tuple(round(v, 4) for v in (*center, diameter))
        found[key] = found.get(key, 0) + 1
    return found


def _quarter_round(lines, center, radius):
    """Follow connected chords from the lower tangent to the right tangent."""
    x, y = center
    start, end = (x, y - radius), (x + radius, y)
    links = {}
    for a, b in lines:
        if a[0] > b[0]:
            a, b = b, a
        if a[0] >= b[0] or a[1] >= b[1] or a[0] < x - PAPER_MM or b[1] > y + PAPER_MM:
            continue
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        if all(abs(math.dist(p, center) - radius) <= PAPER_MM for p in (a, mid, b)):
            links.setdefault(a, set()).add(b)
    pending = [p for p in links if math.dist(p, start) <= PAPER_MM]
    visited = set()
    while pending:
        point = pending.pop()
        if math.dist(point, end) <= PAPER_MM:
            return True
        if point not in visited:
            visited.add(point)
            pending.extend(links.get(point, ()))
    return False


def _profile(lines, box, width, height, scale, notch):
    left, bottom = box[:2]
    points = [(0, 0), (width, 0), (width, height)]
    if notch is not None:
        u, depth, radius = notch
        if (any(type(v) not in (float, int) or not math.isfinite(v) for v in notch)
                or not (0 < radius < min(u, depth) and u < width and depth < height and radius * scale >= .5)):
            raise ValueError("Expected a top-left notch with interior tangencies and printed radius >= 0.5 mm")
        h = height - depth
        points.extend([(u, height), (u, h + radius), (u - radius, h), (0, h)])
    else:
        points.append((0, height))
    corners = [(left + x * scale, bottom + y * scale) for x, y in points]
    errors = []
    for i, (a, b) in enumerate(zip(corners, corners[1:] + corners[:1])):
        if notch is not None and i == 4:
            continue  # These two tangent points must be joined by an arc.
        errors.append(min(min(max(math.dist(a, p), math.dist(b, q)),
                              max(math.dist(b, p), math.dist(a, q))) for p, q in lines))
    result = dict(edge_errors_mm=[round(v, 4) for v in errors], matched=max(errors) <= PAPER_MM)
    if notch is not None:
        center = (left + (u - radius) * scale, bottom + (h + radius) * scale)
        result["quarter_round"] = _quarter_round(lines, center, radius * scale)
        result["matched"] &= result["quarter_round"]
    return result


def check(lines, *, size_mm, holes_mm, scale, mirror_x=False, verify_rectangle=False, top_left_notch_mm=None):
    width, height = size_mm
    if (not holes_mm or type(mirror_x) is not bool
            or any(type(x) not in (float, int) or not math.isfinite(x) or x <= 0
                   for x in (width, height, scale))):
        raise ValueError("Invalid plate size, scale, orientation or empty hole list")
    if type(verify_rectangle) is not bool or (verify_rectangle and top_left_notch_mm is not None):
        raise ValueError("Choose a rectangle or a notched plate")
    # A mirrored top-left cut interrupts the printed right edge. Reflect it
    # back for registration, keeping all reported hole coordinates on paper.
    reflected = mirror_x and top_left_notch_mm is not None
    strokes = [((-x, y), (-u, v)) for (x, y), (u, v) in lines] if reflected else lines
    box = outline(strokes, width * scale, height * scale)
    profile = None
    if verify_rectangle or top_left_notch_mm is not None:
        profile = _profile(strokes, box, width, height, scale, top_left_notch_mm)
    if reflected:
        box = (-box[2], box[1], -box[0], box[3])
    remaining = circles(lines, box)
    matches, missing = [], []
    for x, y, diameter in holes_mm:
        if (any(type(n) not in (int, float) or not math.isfinite(n) for n in (x, y, diameter))
                or diameter * scale < 1 or min(x, width - x, y, height - y) <= diameter / 2):
            raise ValueError("Expected interior full holes with printed diameter at least 1 mm")
        expected = (box[0] + (width - x if mirror_x else x) * scale, box[1] + y * scale)
        candidates = [c for c in remaining if math.dist(c[:2], expected) <= PAPER_MM
                      and abs(c[2] - diameter * scale) <= PAPER_MM]
        if len(candidates) != 1:
            missing.append([x, y, diameter])
            continue
        actual = candidates[0]
        matches.append(dict(model_mm=[x, y, diameter], printed_mm=actual,
                            center_error_on_sheet_mm=round(math.dist(actual[:2], expected), 4),
                            strokes=remaining.pop(actual)))
    ok = not missing and not remaining and (profile is None or profile["matched"])
    return dict(status="matched" if ok else "review", bounds_on_sheet_mm=box, scale=scale,
                mirror_x=mirror_x, matches=matches, unmatched_model_mm=missing,
                unexpected_on_sheet_mm=list(remaining), **({"profile": profile} if profile else {}))


def _slashed_circle(lines, box):
    """A single complete circle and a rising slash through its center."""
    left, bottom, right, top = box
    strokes = [seg for seg in lines if all(left < x < right and bottom < y < top for x, y in seg)]
    if not strokes:
        return False
    start, end = sorted(strokes.pop(max(range(len(strokes)), key=lambda i: math.dist(*strokes[i]))))
    if (len(strokes) < 12 or strokes[-1][1] != strokes[0][0]
            or any(a[1] != b[0] for a, b in zip(strokes, strokes[1:]))):
        return False
    rings = circles(strokes, box)
    if len(rings) != 1:
        return False
    x, y, diameter = next(iter(rings))
    dx, dy = end[0] - start[0], end[1] - start[1]
    return (rings[x, y, diameter] == 1 and dx > .15 * diameter and dy > .6 * diameter
            and 1.1 * diameter <= math.dist(start, end) <= 2 * diameter
            and math.dist((start[0] + dx / 2, start[1] + dy / 2), (x, y)) <= PAPER_MM)


def _through_note(text, lines, holes):
    """One simple through-hole group per page. Don't infer a glyph from an empty gap."""
    raw = text.get_text_range(0, text.count_chars())
    matches = list(re.finditer(
        r"(?m)^[ \t]*(\d+)[ \t]*(×)[ \t]*([Ø⌀Φφ]?)[ \t]*(\d+(?:\.\d+)?)[ \t]*(?:通|贯穿)[ \t]*\r?$", raw))
    if len(matches) != 1 or len({h[2] for h in holes}) != 1:
        return {"status": "unmeasured"}
    note, = matches
    if int(note[1]) != len(holes) or float(note[4]) != holes[0][2]:
        return {"status": "mismatch", "printed": note[0].strip()}
    evidence = {"count": len(holes), "diameter_mm": holes[0][2]}
    if note[3]:
        return dict(evidence, status="verified", symbol="text")
    i, j = note.start(2), note.start(4)
    if text.get_text_range(i, 1) != "×" or text.get_text_range(j, 1) != note[4][0]:
        return dict(evidence, status="unmeasured")
    a, b = [tuple(v * MM_PER_POINT for v in text.get_charbox(k)) for k in (i, j)]
    if min(a[3], b[3]) <= max(a[1], b[1]) or b[0] <= a[2]:
        return dict(evidence, status="unmeasured")
    pad = .3 * (b[3] - b[1])
    box = (a[2], min(a[1], b[1]) - pad, b[0], max(a[3], b[3]) + pad)
    if not _slashed_circle(lines, box):
        return dict(evidence, status="unverified_symbol")
    return dict(evidence, status="verified", symbol="vector", symbol_region_mm=box)


def inspect(path, page=1, verify_through_note=False, **spec):
    data = path.read_bytes()
    if type(verify_through_note) is not bool:
        raise ValueError("verify_through_note must be boolean")
    if type(page) is not int or page < 1:
        raise ValueError("Page numbering starts at 1")
    with pdf.PdfDocument(io.BytesIO(data)) as document:
        sheet = document[page - 1]
        width, height = (x * MM_PER_POINT for x in sheet.get_size())
        lines = list(_drawing_lines(sheet, (0, 0, width, height), crossing=True))
        result = check(lines, **spec)
        if verify_through_note:
            note = _through_note(sheet.get_textpage(), lines, spec["holes_mm"])
            result["through_note"] = note
            if note["status"] != "verified":
                result["status"] = "review"
    return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest(), page=page, **result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    results = []
    for row in json.loads(args.manifest.read_text(encoding="utf-8-sig")):
        try:
            path = args.manifest.parent / row["file"]
            results.append(inspect(path, **{k: v for k, v in row.items() if k != "file"}))
        except (ValueError, TypeError, KeyError, OSError, IndexError, pdf.PdfiumError) as error:
            results.append(dict(file=row.get("file") if isinstance(row, dict) else None,
                                status="unmeasured", reason=str(error)))
    print(json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if results and all(row["status"] == "matched" for row in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
