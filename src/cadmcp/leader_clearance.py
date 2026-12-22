"""Replay local leader checks on the printed sheet, with coordinates in mm."""
import math
from contextlib import closing

from .detailing import _leaders_cross, _seg_point_dist, _view_box
from .hole_frame import _center, _glyphs
from .pdf_delivery import (MM_PER_POINT, PRINT_REGISTRATION_MM, _drawing_lines,
                           _PDFIUM_LOCK, _printed_circle_outlines)


def leader_targets(plan):
    """Persist only the geometry needed for a reprint, without retaining the model."""
    views = {v.type: v for v in getattr(plan, "views", ())}
    targets = []
    for dim in getattr(plan, "dims", ()):
        ex = dim.extra or {}
        if (getattr(plan, "balloons", None) and (dim.ref or "").startswith("overall_")
                and ex.get("orient") in ("h", "v") and ex.get("sheet_pts") and ex.get("sheet_pos")):
            axis = int(ex["orient"] == "v")
            ends = [list(point) for point in ex["sheet_pts"]]
            for end in ends:
                end[1-axis] = ex["sheet_pos"][1-axis]
            targets.append(dict(kind="overall", ref=dim.ref, ends=ends))
        if (boss := ex.get("individual_boss")) and "center_mm" in boss and ex.get("label"):
            targets.append(dict(kind="boss", ref=dim.ref, text=dim.text.replace(" ", ""),
                                at=ex["label"]["text_at"], center=boss["center_mm"], radius=boss["radius_mm"],
                                view_box=_view_box(views[dim.view]), view=dim.view))
    for dim in getattr(plan, "dims", ()):
        ex = dim.extra or {}
        if ((ex.get("through_diameter") or {}).get("count", 0) > 1
                and (ex.get("label") or {}).get("dir") == 1
                and any(t.get("view") == dim.view and t["kind"] == "boss" for t in targets)):
            targets.append(dict(kind="shoulder", ref=dim.ref, view=dim.view))
    return targets


def _matches(line, ends):
    return all(math.dist(p, q) <= PRINT_REGISTRATION_MM for p, q in zip(line, ends, strict=True))


def _dimension(target, lines, rows):
    ends = target["ends"]
    strokes = [s for s in lines if _matches(s, ends) or _matches(s[::-1], ends)]
    leaders = [(r["item"], r["radial_stroke_mm"]) for r in rows if r.get("radial_stroke_mm")]
    items = [i for i, (a, b) in leaders if any(_leaders_cross(a, b, c, d) for c, d in strokes)]
    return dict(status="conflict" if items else "clear" if strokes and leaders and len(leaders) == len(rows)
                else "unmeasured", items=items, leaders=len(leaders), printed=bool(strokes))


def _boss_text(t, glyphs, lines):
    label = t["text"]
    text = "".join(g[0] for g in glyphs)
    boxes = []
    for i in range(len(text)):
        if not text.startswith(label, i):
            continue
        run = [g[1] for g in glyphs[i:i+len(label)]]
        if not all(run) or any(math.dist(_center(a), _center(b)) > 7 for a, b in zip(run, run[1:])):
            continue
        box = [func(k[j] for k in run) for j, func in enumerate((min, min, max, max))]
        if math.dist(_center(box), t["at"]) <= 12:
            boxes.append(box)
    if len(boxes) != 1:
        return dict(status="unmeasured")
    x0, y0, x1, y1 = boxes[0]
    left, bottom, right, top = t["view_box"]
    # The opposite edge alone cannot establish clearance from the nearer edge.
    y = min((bottom, top), key=lambda edge: abs((y0+y1)/2-edge))
    edge = [(left, y), (right, y)]
    printed = [a[1] for a, b in lines if _matches((a, b), edge) or _matches((b, a), edge)]
    if len(set(printed)) != 1 or min(x1, right) <= max(x0, left):
        return dict(status="unmeasured")
    gap = min(max(y0-y, y-y1) for y in printed)
    return dict(status="conflict" if gap <= PRINT_REGISTRATION_MM else "clear",
                bounds_mm=[round(k, 3) for k in boxes[0]], edge_gap_mm=round(gap, 3))


def _shoulder(t, lines, circles, bosses, hole_checks):
    bounds = [r["bounds_mm"] for r in hole_checks if r["ref"] == t["ref"] and r.get("bounds_mm")]
    if len(bounds) != 1:
        return dict(status="unmeasured")
    x, y, right, _ = bounds[0]
    shoulders = [(a, b) for a, b in lines if abs(a[1]-b[1]) < .05 and 0 <= y-a[1] <= 1.5
                 and 0 <= x-min(a[0], b[0]) <= 6 and 0 <= max(a[0], b[0])-right <= 6]
    if len(shoulders) != 1:
        return dict(status="unmeasured")
    routes = [(a, b) for a, b in lines if abs(a[1]-b[1]) > .1 and math.dist(a, b) > 1
              and any(math.dist(end, p) < .1 for end in shoulders[0] for p in (a, b))]
    if len(routes) != 1:
        return dict(status="unmeasured")
    gaps = {}
    for boss in bosses:
        if boss["view"] != t["view"]:
            continue
        matches = [c for c in circles if math.dist(_center(c), boss["center"]) <= PRINT_REGISTRATION_MM
                   and abs((c[2]-c[0])/2-boss["radius"]) <= PRINT_REGISTRATION_MM]
        if len(matches) != 1:
            continue
        circle, = matches
        gaps[boss["ref"]] = _seg_point_dist(_center(circle), *routes[0]) - (circle[2]-circle[0])/2
    conflict = any(g <= PRINT_REGISTRATION_MM for g in gaps.values())
    complete = len(gaps) == sum(b["view"] == t["view"] for b in bosses)
    return dict(status="conflict" if conflict else "clear" if gaps and complete else "unmeasured",
                boss_gaps_mm={k: round(v, 3) for k, v in gaps.items()})


def inspect_leaders(path, targets, inspection):
    if not targets:
        return []
    rows = [dict(ref=t["ref"], kind=t["kind"], status="unmeasured") for t in targets]
    bosses = [t for t in targets if t["kind"] == "boss"]
    try:
        import pypdfium2 as pdfium

        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as pdf:
            if len(pdf) != 1:
                return rows
            with closing(pdf[0]) as page:
                paper = tuple(v * MM_PER_POINT for v in page.get_bbox())
                lines = [tuple((x-paper[0], y-paper[1]) for x, y in segment)
                         for segment in _drawing_lines(page, paper, crossing=True)]
                glyphs = list(_glyphs(page, paper)) if bosses else []
    except (ImportError, OSError, ValueError, RuntimeError, OverflowError):
        return rows
    circles = dict(_printed_circle_outlines(lines)) if bosses else {}
    frames = inspection.get("balloon_frame_print_checks") or [inspection.get("balloon_frame_print", {})]
    balloons = frames[0].get("balloons", ()) if len(frames) == 1 else ()
    for row, target in zip(rows, targets, strict=True):
        if row["kind"] == "overall":
            row.update(_dimension(target, lines, balloons))
        elif row["kind"] == "boss":
            row.update(_boss_text(target, glyphs, lines))
        elif row["kind"] == "shoulder":
            row.update(_shoulder(target, lines, circles, bosses, inspection.get("through_hole_frame_checks", ())))
    return rows
