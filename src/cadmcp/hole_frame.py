"""Measure through-hole text against the frame actually printed on a single sheet."""

from __future__ import annotations

import math
import re
from collections import Counter
from contextlib import closing
from ctypes import c_void_p, cast
from pathlib import Path

from .pdf_delivery import (MM_PER_POINT, PRINT_REGISTRATION_MM, _drawing_lines, _PDFIUM_LOCK,
                           _printed_sheet_frame, _visible_pdf_text)

# Search limits for the usual 3.5 mm dimension text, not manufacturing tolerances.
_MAX_GLYPH_STEP_MM = 7.0  # includes a missing vector diameter symbol
_MAX_LABEL_OFFSET_MM = 12.0  # planned insertion point to centre of printed text


def _glyphs(page, paper):
    """Keep text order and tight glyph boxes, including rotated and split labels."""
    import pypdfium2.raw as raw

    with closing(page.get_textpage()) as text:
        visible = {cast(obj.raw, c_void_p).value
                   for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT], textpage=text)
                   if _visible_pdf_text(obj)}
        for index in range(text.count_chars()):
            code = raw.FPDFText_GetUnicode(text.raw, index)
            char = chr(code) if 0 < code <= 0x10FFFF else "\ufffd"
            if char.isspace():
                continue
            address = cast(raw.FPDFText_GetTextObject(text.raw, index), c_void_p).value
            if address not in visible:
                yield "\ufffd", None, None
                continue
            box = tuple(v * MM_PER_POINT - paper[i % 2] for i, v in enumerate(text.get_charbox(index)))
            if not all(map(math.isfinite, box)) or box[0] >= box[2] or box[1] >= box[3]:
                yield "\ufffd", None, None
                continue
            yield char, box, address


def _center(box):
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _candidates(extra, string, glyphs):
    label, spec = extra.get("label"), extra.get("through_diameter")
    if not isinstance(label, dict) or not isinstance(spec, dict) or extra.get("toleranced_diameter"):
        return
    at = label.get("text_at")
    count, diameter = spec.get("count"), spec.get("mm")
    if (not isinstance(at, (tuple, list)) or len(at) != 2
            or not all(type(x) in (int, float) and math.isfinite(x) for x in at)
            or type(count) is not int or count < 1 or type(diameter) not in (float, int)
            or not math.isfinite(diameter) or diameter <= 0):
        return
    prefix = f"{count}×" if count > 1 else ""
    suffix = "通均布" if spec.get("circular") else "通"
    value = str(diameter).removesuffix(".0")
    pattern = prefix + "[ΦφØ⌀]?" + re.escape(value) + (r"0*" if "." in value else r"(?:\.0+)?") + suffix
    for match in re.finditer(pattern, string):
        lo, hi = match.span()
        # Do not accept a substring of a different diameter or count.
        if ((lo and glyphs[lo - 1][2] == glyphs[lo][2])
                or (hi < len(glyphs) and glyphs[hi - 1][2] == glyphs[hi][2])):
            continue
        if lo and string[lo - 1] in "0123456789.×ΦφØ⌀" and math.dist(
                _center(glyphs[lo - 1][1]), _center(glyphs[lo][1])) <= _MAX_GLYPH_STEP_MM:
            continue
        boxes = [g[1] for g in glyphs[lo:hi]]
        # SW can emit the diameter symbol as geometry between two text runs.
        # Permit that space, but never stitch unrelated parts of the drawing.
        if any(math.dist(_center(a), _center(b)) > _MAX_GLYPH_STEP_MM for a, b in zip(boxes, boxes[1:])):
            continue
        bounds = (min(b[0] for b in boxes), min(b[1] for b in boxes),
                  max(b[2] for b in boxes), max(b[3] for b in boxes))
        if math.dist(at, _center(bounds)) <= _MAX_LABEL_OFFSET_MM:
            yield range(lo, hi), bounds


def check_hole_frame(path, plan) -> list[dict]:
    """Report signed glyph-to-frame clearance in sheet mm. Missing evidence stays unmeasured."""
    return replay_hole_frame(path, hole_frame_targets(plan))


def hole_frame_targets(plan):
    """Store the minimal print targets for a later export from the same release."""
    from .detailing import _view_box

    views = {v.type: v for v in getattr(plan, "views", ())}
    targets = []
    for d in plan.dims:
        if "through_diameter" not in (d.extra or {}):
            continue
        label = d.extra.get("label") or {}
        target = dict(ref=d.ref, through_diameter=d.extra["through_diameter"],
                      toleranced_diameter=bool(d.extra.get("toleranced_diameter")),
                      label={"text_at": list(label.get("text_at") or ())})
        # Grouped dimensions with a right-facing leader have a horizontal shoulder.
        view = views.get(getattr(d, "view", None))
        if (view and view.size_mm and label.get("dir") == 1 and not target["toleranced_diameter"]
                and target["through_diameter"]["count"] > 1):
            target["view_box_mm"] = list(_view_box(view))
        targets.append(target)
    return targets


def _printed_edge_check(box, view, horizontal):
    """Compare the printed ink with a witnessed straight upper/lower view edge."""
    left, bottom, right, top = view
    x0, y0, x1, y1 = box
    tol = PRINT_REGISTRATION_MM
    if min(right, x1) <= max(left, x0):
        return None
    edges = [(abs(y - (y0 + y1) / 2), side, y)
             for a, b, y in horizontal if abs(a - left) <= tol and abs(b - right) <= tol
             for side, expected in (("top", top), ("bottom", bottom)) if abs(y - expected) <= tol]
    if not edges:
        return None
    _, side, edge = min(edges)
    # The underline extends just beyond the text at both ends. A full-width
    # part edge cannot also serve as evidence for a separate underline.
    shoulders = [y for a, b, y in horizontal
                 if 0 <= x0 - a <= 6 and 0 <= b - x1 <= 6 and 0 <= y0 - y <= 1.5
                 and not (abs(a - left) <= tol and abs(b - right) <= tol)]
    text_gap = max(y0 - edge, edge - y1, 0.)
    shoulder_gap = abs(shoulders[0] - edge) if len(shoulders) == 1 else None
    conflict = text_gap <= tol or (shoulder_gap is not None and shoulder_gap <= tol)
    return dict(side=side, edge_y_mm=round(edge, 3), text_gap_mm=round(text_gap, 3),
                shoulder_gap_mm=None if shoulder_gap is None else round(shoulder_gap, 3),
                status="conflict" if conflict else "clear" if shoulder_gap is not None else "unmeasured")


def replay_hole_frame(path, targets):
    checks = [dict(ref=d["ref"], status="unmeasured", bounds_mm=None, frame_gap_mm=None) for d in targets]
    if not targets:
        return checks
    try:
        import pypdfium2 as pdfium

        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(Path(path))) as document:
            if len(document) != 1:
                return checks
            with closing(document[0]) as page:
                paper = tuple(v * MM_PER_POINT for v in page.get_bbox())
                horizontal = []
                check_edges = any(t.get("view_box_mm") for t in targets)

                def strokes():
                    for start, end in _drawing_lines(page, paper, crossing=True):
                        if check_edges and abs(start[1] - end[1]) < .05:
                            a, b = sorted((start[0] - paper[0], end[0] - paper[0]))
                            horizontal.append((a, b, (start[1] + end[1]) / 2 - paper[1]))
                        yield start, end

                frame = _printed_sheet_frame(strokes(), paper)
                if frame is None:
                    return checks
                glyphs = list(_glyphs(page, paper))
    except (ImportError, AttributeError, OSError, ValueError, TypeError, RuntimeError, OverflowError):
        return checks
    string = "".join(g[0] for g in glyphs)
    matches = [list(_candidates(d, string, glyphs)) for d in targets]
    used = Counter(i for options in matches for indices, _ in options for i in indices)
    for check, options, target in zip(checks, matches, targets, strict=True):
        if len(options) != 1:
            continue
        indices, box = options[0]
        if any(used[i] != 1 for i in indices):
            continue
        gap = min(box[0] - frame[0], box[1] - frame[1], frame[2] - box[2], frame[3] - box[3])
        check.update(status="outside_frame" if gap < 0 else "clear",
                     bounds_mm=[round(v, 3) for v in box], frame_gap_mm=round(gap, 3))
        if view := target.get("view_box_mm"):
            if result := _printed_edge_check(box, view, horizontal):
                check["view_edge"] = result
                if gap >= 0 and result["status"] == "conflict":
                    check["status"] = "view_edge_conflict"
    return checks
