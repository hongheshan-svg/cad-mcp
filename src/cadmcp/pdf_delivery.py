"""Verify that engineering drawings can be printed and reviewed."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import closing
from difflib import SequenceMatcher
from itertools import combinations, groupby
from operator import itemgetter
from pathlib import Path
from threading import Lock

from .drawing_quality import rectangular_sheet_frame
from .ir.drawing import view_paper_bounds, view_paper_overflow

MM_PER_POINT = 25.4 / 72
SHEET_TOLERANCE_MM = 1.0  # Some CAD PDF writers round paper dimensions to whole points.
PRINT_REGISTRATION_MM = 0.35
PRINT_EDGE_JOIN_MM = 0.05  # PDF coordinate rounding can separate the ends of a split border.
PRINT_BALLOON_OVERLAP_MM = 0.1
_PDFIUM_LOCK = Lock()  # The native renderer must serialize calls across documents.


class BomPrintError(ValueError):
    def __init__(self, issues: list[str], checks: list[dict]):
        super().__init__(" and ".join(issues))
        self.checks = checks


class BalloonFramePrintError(ValueError):
    def __init__(self, issues: list[str], checks: list[dict]):
        super().__init__(" · ".join(issues))
        self.checks = checks


class TechnicalNotePrintError(ValueError):
    def __init__(self, checks: list[dict]):
        issues = []
        for block in checks:
            if block.get("role") == "face_note" and block["status"] in {"different", "missing"}:
                issues.append(f"page {block['page']} {block['view']} face note {block['name']!r}")
                continue
            wrong = [str(row["line"]) for row in block.get("lines", ()) if row["status"] in {"missing", "mismatch"}]
            if wrong:
                issues.append(f"page {block['page']} note {block['name']!r} lines {', '.join(wrong)}")
        super().__init__("printed technical requirements differ at " + " · ".join(issues))
        self.checks = checks


_HOLE_PRINT_FAILURES = {"missing", "mismatch", "symbol_missing"}


class HoleNotePrintError(ValueError):
    def __init__(self, checks: list[dict]):
        locations = [f"page {row['page']} {row['view']} {row['name']!r} ({row['status']})"
                     for row in checks if row["status"] in _HOLE_PRINT_FAILURES]
        super().__init__("printed hole notes differ at " + " · ".join(locations))
        self.checks = checks


class PocketFloorPrintError(ValueError):
    def __init__(self, checks: list[dict]):
        locations = [f"page {row['page']} {row['name']!r} ({row['status']}, Ra {row['ra_um']:g})"
                     for row in checks if row["status"] in {"mismatch", "missing_leader"}]
        super().__init__("printed pocket floor roughness differs at " + " · ".join(locations))
        self.checks = checks


def has_pdf_signature(path: Path) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(5) == b"%PDF-" and bool(stream.read(1))


def drawing_print_views(plan, *, check_broken_tube: bool = False) -> list[dict]:
    """Describe printable views and the projected geometry checked in a native export."""
    views = [{"type": view.type, "label": view.label, "origin_on_sheet": list(view.origin_on_sheet),
              "size_mm": list(view.size_mm), **({"section_outline_samples_mm": view.section_outline_samples_mm}
                                                if getattr(view, "section_outline_samples_mm", None) else {})}
             for view in plan.views]
    if check_broken_tube:
        from .detailing import ISO_FACTOR, _project

        for entry, view in zip(views, plan.views, strict=True):
            for dim in getattr(plan, "dims", ()):
                extra = getattr(dim, "extra", None) or {}
                if (extra.get("pitch") and extra.get("orient") in ("h", "v") and dim.view == view.type
                        and dim.ref.endswith(".pitch") and extra.get("sheet_pos")):
                    entry.setdefault("pitch_notes", []).append(dict(
                        ref=dim.ref, text=dim.text, center_mm=list(extra["sheet_pos"]), orient=extra["orient"]))
            if getattr(view, "channel_rims", None):
                entry["channel_rims"] = view.channel_rims
            for cut in getattr(plan, "sections", ()):
                if getattr(cut, "view", None) == view.type:
                    for key in ("channel_walls", "channel_clearances"):
                        for wall in getattr(cut, "geometry", {}).get(key, ()):
                            points = [_project(view, cut, point) for point in wall["points"]]
                            entry.setdefault(key, []).append(dict(wall, points=points, section=cut.label))
                if getattr(cut, "counterbore_column", False) and cut.parent == view.type:
                    b = cut.bbox
                    cx, cy = view.origin_on_sheet
                    entry["counterbore_cut"] = {
                        "label": cut.label,
                        "ends": [(cx + (x - (b.xmin + b.xmax) / 2) * view.scale,
                                  cy + (z - (b.zmin + b.zmax) / 2) * view.scale)
                                 for x, _, z in cut.cut_points],
                    }
            if panels := getattr(view, "panel_outlines_mm", None):
                entry["panel_outlines_mm"] = panels
            if plan.model_kind == "assembly" and view.type in ("left", "right"):
                entry["native_side_scale"] = view.scale
            if view.type == "iso":
                entry["native_iso_scale"] = view.scale * ISO_FACTOR
                if boxes := getattr(view, "panel_boxes_mm", None):
                    entry["panel_boxes_mm"] = boxes
    if not check_broken_tube or plan.model_kind != "part" or plan.layout != "shaft" or not plan.views:
        return views
    front = plan.views[0]
    bore = next((d for d in plan.dims if d.ref == "bore0_dia"), None)
    steps = [d for d in plan.dims if d.kind == "diameter" and d.ref.startswith("step")]
    if front.full_section or len(front.breaks) != 1 or bore is None or len(steps) != 1:
        return views

    from .detailing import ISO_FACTOR, shaft_sx

    start, end = front.breaks[0]
    views[0]["broken_tube"] = {"break_mm": [shaft_sx(front, None, z) for z in (start, end)],
                               "bore_mm": bore.value * front.scale}
    length = (front.size_mm[0] - front.break_gap_mm) / front.scale + end - start
    for pdf_view, view in zip(views, plan.views, strict=True):
        if view.type == "iso":
            scale = view.scale * ISO_FACTOR
            pdf_view.pop("native_iso_scale", None)
            pdf_view["tube_isometric"] = {"projected_length_mm": length * scale * math.sqrt(2 / 3),
                                          "diameter_mm": front.size_mm[1] * scale / front.scale}
    return views


def drawing_view_with_native_outline(view, bounds):
    left, bottom, right, top = bounds
    return {**view, "origin_on_sheet": [(left + right) / 2, (bottom + top) / 2],
            "size_mm": [right - left, top - bottom], "native_outline_mm": list(bounds),
            "layout_size_mm": view["size_mm"]}


def bind_saved_print_views(views, saved):
    result = []
    for view in views:
        if "native_iso_scale" in view:
            matches = [row for row in saved if row.get("role", "iso") == "iso"
                       and math.isclose(row["scale"], view["native_iso_scale"], rel_tol=0, abs_tol=1e-6)
                       and math.dist(row["position_mm"], view["origin_on_sheet"]) <= .05]
            if len(matches) != 1:
                raise ValueError("Could not locate a unique saved SolidWorks isometric view at the planned position and scale")
            view = drawing_view_with_native_outline(view, matches[0]["bounds_mm"])
            if samples := matches[0].get("native_outline_samples_mm"):
                view["native_outline_samples_mm"] = samples
        elif "native_side_scale" in view:
            matches = [row for row in saved if row.get("role") == view["type"]
                       and math.isclose(row["scale"], view["native_side_scale"], rel_tol=0, abs_tol=1e-6)
                       and math.dist(row["position_mm"], view["origin_on_sheet"]) <= .05]
            # Optional support for sparse side projections. Never resize the planned region.
            if len(matches) == 1 and (samples := matches[0].get("native_outline_samples_mm")):
                view = dict(view, native_outline_samples_mm=samples)
        result.append(view)
    return result


def drawing_view_strokes(path: Path, page_index: int, bounds) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Read printed line segments within a drawing view in sheet millimetres."""
    import pypdfium2 as pdfium

    with (_PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document,
          closing(document[page_index]) as page):
        return list(_drawing_lines(page, bounds))


def inspect_broken_tube_print(path: Path, center_mm, size_mm, break_mm, bore_mm: float) -> dict:
    """Check the printed outline gap and dashed bore on both retained portions of a uniform tube."""
    cx, cy = center_mm
    width, diameter = size_mm
    lo, hi = cx - width / 2, cx + width / 2
    break_left, break_right = break_mm
    expected_gap = break_right - break_left
    tolerance = min(.6, (diameter - bore_mm) / 5, bore_mm / 5)
    strokes = drawing_view_strokes(path, 0, (lo - 2, cy - diameter / 2 - 2, hi + 2, cy + diameter / 2 + 2))

    def intervals(y, start, end):
        candidates = sorted((max(start, min(x0, x1)), min(end, max(x0, x1)))
                            for (x0, y0), (x1, y1) in strokes
                            if abs(y0 - y1) < .05 and abs((y0 + y1) / 2 - y) <= tolerance)
        merged = []
        for left, right in candidates:
            if right - left < .05:
                continue
            if merged and left <= merged[-1][1] + .08:
                merged[-1][1] = max(right, merged[-1][1])
            else:
                merged.append([left, right])
        return merged

    left_mid, right_mid = (lo + break_left) / 2, (hi + break_right) / 2
    outlines = []
    for side in (-1, 1):
        y = cy + side * diameter / 2
        printed = intervals(y, left_mid, right_mid)
        if len(printed) != 2 or printed[0][0] > left_mid + .1 or printed[1][1] < right_mid - .1:
            raise ValueError(f"Printed tube outline is missing its {'lower' if side < 0 else 'upper'} break")
        a, b = printed[0][1], printed[1][0]
        measured = b - a
        if abs(measured - expected_gap) > min(.35, expected_gap * .3):
            raise ValueError(f"Printed tube break is {measured:.2f} mm, expected {expected_gap:g} mm")
        outlines.append({"y_mm": y, "break_edges_mm": [round(a, 3), round(b, 3)], "gap_mm": round(measured, 3)})
    middle = sum(sum(row["break_edges_mm"]) for row in outlines) / 4
    if abs(middle - (break_left + break_right) / 2) > .65:
        raise ValueError(f"Printed tube break is misplaced at x={middle:.2f} mm")

    walls = []
    for side in (-1, 1):
        y = cy + side * bore_mm / 2
        sections = []
        for label, (a, b) in zip(("left", "right"), ((lo, break_left), (break_right, hi)), strict=True):
            margin = min(4., (b - a) * .12)
            start, end = a + margin, b - margin
            spans = intervals(y, start, end)
            blanks = [r[0] - l[1] for l, r in zip(spans, spans[1:])]
            coverage = sum(right - left for left, right in spans) / (end - start)
            if (sum(blank >= .14 for blank in blanks) < 2 or not .35 <= coverage <= .87
                    or max(spans[0][0] - start, end - spans[-1][1], *blanks) > max(2.5, (end - start) * .15)):
                raise ValueError(f"Printed tube has no complete dashed {'lower' if side < 0 else 'upper'} bore wall on the {label}")
            sections.append({"side": label, "dash_count": len(spans), "ink_fraction": round(coverage, 3)})
        walls.append({"y_mm": y, "retained_portions": sections})
    return {"page": 1, "planned_break_gap_mm": round(expected_gap, 3), "outline_breaks": outlines, "bore_walls": walls}


def inspect_tube_isometric_print(path: Path, center_mm, size_mm, projected_length_mm, diameter_mm) -> dict:
    """Use the two long isometric silhouette edges to recognize a thin tube."""
    x, y = center_mm
    w, h = size_mm
    lines = []
    for start, end in drawing_view_strokes(path, 0, (x - w / 2 - 1, y - h / 2 - 1, x + w / 2 + 1, y + h / 2 + 1)):
        if start[0] > end[0]:
            start, end = end, start
        dx, dy = end[0] - start[0], end[1] - start[1]
        length = math.hypot(dx, dy)
        if length >= .9 * projected_length_mm and abs(abs(dy) / length - .5) <= .025:
            along = ((start[0] + end[0]) / 2 - x, (start[1] + end[1]) / 2 - y)
            lines.append((length, dy / dx, (dx * along[1] - dy * along[0]) / length, along))
    for a, b in combinations(lines, 2):
        separation = abs(b[2] - a[2])
        midpoint = math.hypot(*((v + u) / 2 for v, u in zip(a[3], b[3], strict=True)))
        if abs(a[1] - b[1]) < .03 and midpoint <= 1 and abs(separation - diameter_mm) <= .45:
            return {"view": "iso", "origin_on_sheet_mm": list(center_mm), "planned_size_mm": list(size_mm),
                    "silhouette_edge_lengths_mm": [round(a[0], 3), round(b[0], 3)],
                    "silhouette_separation_mm": round(separation, 3)}
    raise ValueError("Missing or incomplete printed tube isometric silhouette")


def _drawing_lines(page, bounds, *, crossing=False):
    from ctypes import byref, c_int

    import pypdfium2.raw as raw

    left, bottom, right, top = bounds
    for path in page.get_objects(filter=[raw.FPDF_PAGEOBJ_PATH]):
        x0, y0, x1, y1 = (coordinate * MM_PER_POINT for coordinate in path.get_bounds())
        if crossing:
            if x1 < left or right < x0 or y1 < bottom or top < y0:
                continue
            fill, stroke = c_int(), raw.FPDF_BOOL()
            if not raw.FPDFPath_GetDrawMode(path.raw, byref(fill), byref(stroke)) or not stroke.value:
                continue
        elif not (left <= x0 <= x1 <= right and bottom <= y0 <= y1 <= top):
            continue
        yield from _path_segments(path)


def _path_segments(path, *, straight_only=False):
    from ctypes import byref, c_float

    import pypdfium2.raw as raw

    a, b, c, d, e, f = path.get_matrix().get()
    start = previous = None
    x, y = c_float(), c_float()
    for index in range(raw.FPDFPath_CountSegments(path.raw)):
        segment = raw.FPDFPath_GetPathSegment(path.raw, index)
        kind = raw.FPDFPathSegment_GetType(segment)
        if not raw.FPDFPathSegment_GetPoint(segment, byref(x), byref(y)):
            if straight_only:
                raise ValueError("unreadable PDF path segment")
            previous = None
            continue
        point = ((a*x.value + c*y.value + e) * MM_PER_POINT, (b*x.value + d*y.value + f) * MM_PER_POINT)
        if kind == raw.FPDF_SEGMENT_MOVETO:
            start = point
        elif kind == raw.FPDF_SEGMENT_LINETO:
            if previous is not None and point != previous:
                yield previous, point
            if straight_only and raw.FPDFPathSegment_GetClose(segment) and start is not None:
                yield point, start
        elif straight_only:
            raise ValueError("PDF path contains curves")
        previous = point if kind in (raw.FPDF_SEGMENT_LINETO, raw.FPDF_SEGMENT_MOVETO) else None


def _printed_table_border(lines, bounds):
    """Match a segment of each side before trusting native-to-PDF coordinates."""
    for axis in (0, 1):
        along = 1 - axis
        low, high = bounds[along], bounds[along + 2]
        for side in (bounds[axis], bounds[axis + 2]):
            if not any(
                max(abs(start[axis] - side), abs(end[axis] - side)) <= PRINT_REGISTRATION_MM
                and low - PRINT_REGISTRATION_MM <= min(start[along], end[along])
                and max(start[along], end[along]) <= high + PRINT_REGISTRATION_MM
                and abs(start[along] - end[along]) >= 2
                for start, end in lines
            ):
                return False
    return True


def _plan_label_moves(tags, bounds, hits, lines, obstacles, page):
    """Translate measured ink locally. Keep old boxes occupied for partial retries."""
    from .detailing import _box_hit, _leader_enters_box

    rims = {t["text"]: t.get("hole_rim_mm") for t in tags if not t.get("origin")}
    if not hits or not rims or len(rims) > 128 or not all(rims.values()):
        return {}
    if page.get_rotation():
        return {}
    sheet = next((t["view_box_mm"] for t in tags if t.get("origin") and t.get("view_box_mm")),
                 (0, 0, *(v * MM_PER_POINT for v in page.get_size())))
    occupied = [*obstacles, *bounds.values()]
    moves = {}
    for tag in tags:
        key = tag["text"]
        if key not in hits or key not in rims:
            continue
        x, y, r = rims[key]
        x0, y0, x1, y1 = bounds[key]
        w, h = (x1-x0)/2, (y1-y0)/2
        # Eight directions around this hole, ordered by minimum displacement.
        options = []
        for i, j in ((1, 1), (1, -1), (-1, 1), (-1, -1), (0, 1), (0, -1), (1, 0), (-1, 0)):
            for clearance in (.55, 1.25, 2.0):
                gap = (r+clearance)/math.hypot(i, j)
                dx = round(x+i*(gap+w)-x0-w, 2)
                dy = round(y+j*(gap+h)-y0-h, 2)
                for shift in (0, -1, 1, -2, 2):
                    u, v = round(dx-j*shift, 2), round(dy+i*shift, 2)
                    options.append((math.hypot(u, v), u, v))
        local_lines = [(a, b) for a, b in lines
                       if max(a[0], b[0]) >= x0-11 and min(a[0], b[0]) <= x1+11
                       and max(a[1], b[1]) >= y0-11 and min(a[1], b[1]) <= y1+11]
        probes = 0
        for distance, dx, dy in sorted(set(options)):
            if distance > 10:
                continue
            center = x0+w+dx, y0+h+dy
            own = math.dist(center, (x, y))
            if any(math.dist(center, rim[:2]) <= own+.2 for other, rim in rims.items() if other != key):
                continue
            box = x0+dx-.25, y0+dy-.25, x1+dx+.25, y1+dy+.25
            if not (sheet[0] < box[0] and sheet[1] < box[1] and box[2] < sheet[2] and box[3] < sheet[3]):
                continue
            if any(_box_hit(box, b) for b in occupied):
                continue
            if any(math.hypot(max(box[0]-a, 0, a-box[2]), max(box[1]-b, 0, b-box[3])) <= radius
                   for a, b, radius in rims.values()):
                continue
            if any(_leader_enters_box(a, b, box) for a, b in local_lines):
                continue
            # Catch visible arcs, raster content and strokes missed by path extraction.
            if probes >= 8:
                break
            probes += 1
            image = _render_print_region(page, box)
            if image is None or image.getextrema()[0] < 245:
                continue
            moves[key] = dict(at_mm=[round(tag["at"][0]+dx, 2), round(tag["at"][1]+dy, 2)],
                              delta_mm=[dx, dy], hole_center_mm=[x, y])
            occupied.append(box)
            break
    return moves


def _label_rim_review(tags, bounds):
    """Screen printed ink against its planned hole, even if the PDF uses arcs or short strokes."""
    margin = .25  # paper mm, same gap as the retry's expanded text box
    gaps, skipped = {}, []
    for tag in tags:
        if tag.get("origin"):
            continue
        key = tag["text"]
        if not tag.get("hole_rim_mm") or key not in bounds:
            skipped.append(key)
            continue
        x, y, radius = tag["hole_rim_mm"]
        left, bottom, right, top = bounds[key]
        gaps[key] = math.hypot(max(left-x, 0, x-right), max(bottom-y, 0, y-top)) - radius
    hits = sorted(k for k, gap in gaps.items() if gap <= margin)
    status = "review" if hits else "unmeasured" if skipped or not gaps else "no_hit"
    return dict(status=status, gaps_mm=gaps, margin_mm=margin, hits=hits, skipped=skipped)


def _label_line_review(lines, labels):
    """Screen stroked straight segments against text boxes, without inferring occlusion."""
    margin = .3
    hits, skipped = {}, []
    for label, bounds in labels.items():
        if min(bounds[2] - bounds[0], bounds[3] - bounds[1]) <= 2 * margin:
            skipped.append(label)
            continue
        crossings = _print_crossings(lines, bounds, margin)
        if crossings:
            hits[label] = {"count": len(crossings), "examples_mm": sorted(crossings)[:3]}
    status = "review" if hits else "unmeasured" if not lines or not labels or skipped else "no_hit"
    return dict(status=status, inset_mm=margin, segments=len(lines), hits=hits, skipped=skipped)


def _print_crossings(lines, bounds, interior_margin):
    from .detailing import _leader_enters_box

    left, bottom, right, top = bounds
    inner = (left + interior_margin, bottom + interior_margin, right - interior_margin, top - interior_margin)
    return {tuple(sorted((start, end))) for start, end in lines
            if any(x < left - 1 or x > right + 1 or y < bottom - 1 or y > top + 1 for x, y in (start, end))
            and _leader_enters_box(start, end, inner)}


def _segment_samples(segments):
    return [[[round(value, 3) for value in point] for point in segment] for segment in sorted(segments)[:12]]


def _printed_cell_border(lines, bounds, *, tolerance=PRINT_REGISTRATION_MM):
    for axis in (0, 1):
        along = 1 - axis
        low, high = bounds[along], bounds[along + 2]
        for side in (bounds[axis], bounds[axis + 2]):
            intervals = sorted((min(start[along], end[along]), max(start[along], end[along]))
                               for start, end in lines
                               if max(abs(start[axis] - side), abs(end[axis] - side)) <= tolerance)
            covered = low + tolerance
            for start, end in intervals:
                if start > covered:
                    return False
                if end >= high - tolerance:
                    break
                covered = max(covered, end + PRINT_EDGE_JOIN_MM)
            else:
                return False
    return True


def _contained_print_text(page, bounds):
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    left, bottom, right, top = bounds
    with closing(page.get_textpage()) as text_page:
        for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT], textpage=text_page):
            x0, y0, x1, y1 = (value * MM_PER_POINT for value in obj.get_bounds())
            if not (left <= x0 < x1 <= right and bottom <= y0 < y1 <= top) or not _visible_pdf_text(obj):
                continue
            try:
                value = obj.extract().strip()
            except (pdfium.PdfiumError, UnicodeError):
                value = None
            if value != "":
                yield (x0, y0, x1, y1), value


def _compact_text(text: str) -> str:
    return "".join(text.split())


def _printed_note_lines(runs):
    lines = []
    for bounds, text in sorted(runs, key=lambda run: -(run[0][1] + run[0][3]) / 2):
        x, bottom, _, top = bounds
        ordinate = (bottom + top) / 2
        if not lines or lines[-1][0] - ordinate > .9:
            lines.append((ordinate, []))
        lines[-1][1].append((x, text))
    return [" ".join(text for _, text in sorted(fragments)) for _, fragments in lines]


def _only_text_in_note_region(page, bounds, runs):
    import pypdfium2.raw as raw

    left, bottom, right, top = bounds
    for obj in page.get_objects():
        x0, y0, x1, y1 = box = tuple(value * MM_PER_POINT for value in obj.get_bounds())
        if x0 < right and x1 > left and y0 < top and y1 > bottom:
            if obj.type == raw.FPDF_PAGEOBJ_PATH and _outline_clear_of_note(obj, bounds):
                continue
            if obj.type != raw.FPDF_PAGEOBJ_TEXT or not _visible_pdf_text(obj):
                return False
            if box not in runs:
                return False
    return True


def _outline_clear_of_note(obj, bounds):
    from ctypes import byref, c_float, c_int

    import pypdfium2.raw as raw

    from .detailing import _leader_enters_box

    fill, stroke, width = c_int(), raw.FPDF_BOOL(), c_float()
    if (not raw.FPDFPath_GetDrawMode(obj.raw, byref(fill), byref(stroke)) or fill.value != raw.FPDF_FILLMODE_NONE
            or not stroke.value or not raw.FPDFPageObj_GetStrokeWidth(obj.raw, byref(width))):
        return False
    a, b, c, d, _, _ = obj.get_matrix().get()
    padding = width.value * MM_PER_POINT * max(math.hypot(a, b), math.hypot(c, d))
    x0, y0, x1, y1 = bounds
    clip = (x0 - padding, y0 - padding, x1 + padding, y1 + padding)
    try:
        return not any(_leader_enters_box(start, end, clip) for start, end in _path_segments(obj, straight_only=True))
    except ValueError:
        return False


def _common_font_descent(objects):
    """PDF font descent in sheet mm for a common font and vertical scale."""
    from ctypes import byref, c_float, c_void_p, cast

    import pypdfium2.raw as raw

    metrics = set()
    for obj in objects:
        font = raw.FPDFTextObj_GetFont(obj.raw)
        size, descent = c_float(), c_float()
        if (not font or not raw.FPDFTextObj_GetFontSize(obj.raw, byref(size))
                or not raw.FPDFFont_GetDescent(font, size, byref(descent))):
            return 0.
        scale = obj.get_matrix().get()[3]
        metrics.add((cast(font, c_void_p).value, size.value, scale, -descent.value*scale*MM_PER_POINT))
    return next(iter(metrics))[-1] if len(metrics) == 1 else 0.


def _registered_note_tail(page, box, native_bottom, paper_bottom, runs, expected):
    """Recover a last line whose ink descends below a registered text block.

    SolidWorks reports a layout box, PDFium an ink box. Infer the last origin
    from at least three intact rows, never from a match elsewhere on the sheet.
    """
    import pypdfium2.raw as raw

    left, bottom, right, top = box
    rows, objects = [], []
    for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT]):
        x0, y0, x1, y1 = bounds = tuple(value * MM_PER_POINT for value in obj.get_bounds())
        if not (left <= x0 < x1 <= right and paper_bottom <= y0 < y1 <= top and y1 > bottom):
            continue
        a, b, c, d, x, y = obj.get_matrix().get()
        if b or c or a <= 0 or d <= 0 or not _visible_pdf_text(obj):
            return None
        objects.append(obj)
        rows.append((y * MM_PER_POINT, x * MM_PER_POINT, bounds))
    rows.sort(reverse=True)
    if len(rows) != len(runs) + 1 or {row[2] for row in rows[:-1]} != {bounds for bounds, _ in runs}:
        return None
    first_y, first_x, _ = rows[0]
    pitch = (first_y - rows[-2][0]) / (len(runs) - 1)
    # Allow for quantization of PDF text matrices, not a larger print tolerance.
    if pitch <= 0 or any(abs(x - first_x) > .01 or abs(first_y - i * pitch - y) > .01
                         for i, (y, x, _) in enumerate(rows)):
        return None
    baseline, _, tail = rows[-1]
    descent = max(y - bounds[1] for y, _, bounds in rows[:-1])
    if baseline < native_bottom:
        # Longer SW numbered notes can straddle the last baseline, not
        # just the descender. Require a single font and an unbroken sequence
        # after a heading, with four independently registered rows or more.
        if (len(runs) < 4 or not expected[0] or re.match(r"\d", expected[0])
                or not all(re.match(rf"{i}[.、)]", line) for i, line in enumerate(expected[1:], 1))
                or native_bottom-baseline >= pitch/2 or tail[3] <= native_bottom
                or any(bounds[3]-bounds[1] > pitch for _, _, bounds in rows)):
            return None
        descent = _common_font_descent(objects)
        if descent <= 0:
            return None
    # A different last glyph can extend farther than the previous glyphs.
    # Only use the font metric if earlier ink would also cross this boundary
    # at the last baseline. Keep the pitch, origin, overlap and ink checks.
    if baseline - tail[1] > descent + .01 and descent >= baseline - bottom and tail[3]-tail[1] <= pitch:
        descent = max(descent, _common_font_descent(objects))
    if not (tail[1] < bottom <= native_bottom and tail[1] <= baseline < tail[3] <= rows[-2][2][1]
            and baseline - tail[1] <= descent + .01):
        return None
    region = (left, tail[1], right, top)
    if not _only_text_in_note_region(page, region, {row[2] for row in rows}):
        return None
    raster = _render_print_region(page, tail)
    if raster is None or raster.getextrema()[0] >= 200:
        return None
    found = list(_contained_print_text(page, tail))
    if len(found) != 1 or not found[0][1] or "\ufffd" in found[0][1]:
        return None
    return found[0]


def _inspect_technical_note(page, block):
    expected = block["text"].splitlines()
    check = {**block, "status": "unmeasured"}
    if block.get("measurement_error"):
        return check
    paper = tuple(value * MM_PER_POINT for value in page.get_bbox())
    x0, y0, x1, y1 = block["bounds_mm"]
    if not (paper[0] <= x0 < x1 <= paper[2] and paper[1] <= y0 < y1 <= paper[3]):
        return {**check, "measurement_error": "Native technical note extends outside the measured PDF page"}
    margin = PRINT_REGISTRATION_MM
    box = (max(paper[0], x0 - margin), max(paper[1], y0 - margin),
           min(paper[2], x1 + margin), min(paper[3], y1 + margin))
    face_note = block.get("role") == "face_note"
    # A bent leader can run along the text baseline. For a face note, use the
    # glyph area above that edge to distinguish visible text from leader ink.
    glyph_box = (box[0], y0 + margin, box[2], box[3]) if face_note and y1 - y0 > margin else box
    raster = _render_print_region(page, glyph_box)
    if raster is None:
        return check
    if raster.getextrema()[0] >= 200:
        # Drawing page coordinates have to be usable for text. A raster-only or
        # outlined page has no selectable text to corroborate that export mode.
        if not any(value for _, value in _contained_print_text(page, paper)):
            return check
        return {**check, "status": "missing", "lines": [
            {"line": i, "status": "missing", "expected": value, "printed": ""}
            for i, value in enumerate(expected, 1) if value.strip()]}
    runs = list(_contained_print_text(page, box))
    if not runs or any(value is None or "\ufffd" in value for _, value in runs):
        return check
    printed = _printed_note_lines(runs)
    check["printed_lines"] = printed
    native = [_compact_text(value) for value in expected]
    output = [_compact_text(value) for value in printed]
    if (not face_note and len(runs) == len(output) >= 3 and output == native[:-1]
            and re.match(r"\d+[.、)]", native[-1])):
        tail = _registered_note_tail(page, box, y0, paper[1], runs, native)
        if tail is not None:
            runs.append(tail)
            printed.append(tail[1])
            output.append(_compact_text(tail[1]))
    if "".join(native) == "".join(output):
        return {**check, "status": "verified"}
    if not _only_text_in_note_region(page, glyph_box, {bounds for bounds, _ in runs}):
        return check
    if face_note:
        return {**check, "status": "different", "lines": [
            {"status": "mismatch", "expected": block["text"], "printed": "\n".join(printed)}]}
    alignment = SequenceMatcher(None, native, output, autojunk=False).get_opcodes()
    # Reflow and unfamiliar layouts remain review items. Assert a positive mismatch
    # only when intact lines register the block and a numbered line can be identified.
    if not any(op == "equal" for op, *_ in alignment):
        return check
    differences = []
    for op, i, j, k, l in alignment:
        if op == "equal":
            continue
        if j - i != 1 or not (number := re.match(r"\s*(\d+)\s*[.、)]", expected[i])):
            return check
        if op == "delete":
            differences.append({"line": i + 1, "status": "missing", "expected": expected[i], "printed": ""})
        elif op == "replace" and l - k == 1 and (other := re.match(r"\s*(\d+)\s*[.、)]", printed[k])) and other[1] == number[1]:
            differences.append({"line": i + 1, "status": "mismatch", "expected": expected[i], "printed": printed[k]})
        else:
            return check
    return {**check, "status": "different", "lines": differences}


def _inspect_print_notes(path, notes, inspect, label, *, require_ai=False, check_frame=False):
    import pypdfium2 as pdfium

    if not notes and not require_ai:
        return []
    checks = []
    try:
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document:
            if require_ai and not len(document):
                raise ValueError("expected a printed drawing page")
            for number, blocks in groupby(notes, key=itemgetter("page")):
                if type(number) is not int or not 1 <= number <= len(document):
                    raise ValueError(f"{label} outside the printed page range: {number!r}")
                with closing(document[number - 1]) as page:
                    rows = [inspect(page, block) for block in blocks]
                    if check_frame:
                        _check_note_frame(page, rows)
                    checks.extend(rows)
            if require_ai:
                _check_designer_pages(checks, len(document))
    except pdfium.PdfiumError as exc:
        raise ValueError(f"Cannot inspect printed {label} in {path}: {exc}") from exc
    return checks


def match_native_notes(expected: Sequence[str], checks: Sequence[dict]) -> dict:
    """Match one printable first-sheet note, independently of PDF inspection."""
    general = [row for row in checks if row.get("role") != "face_note"]
    if len(general) != 1 or general[0].get("page") != 1:
        raise ValueError("expected one printable technical note block on the first sheet")
    block = general[0]
    # GetText uses CRLF on Windows. Preserve punctuation, signs, order and internal spaces.
    planned = "\n".join(expected).strip().splitlines()
    actual = (block.get("text") or "").strip().splitlines()
    if not planned or actual != planned:
        line = next((i for i, pair in enumerate(zip(planned, actual), 1) if pair[0] != pair[1]),
                    min(len(planned), len(actual)) + 1)
        raise ValueError(f"saved technical note differs from drawing plan at line {line}")
    return block


def verify_planned_notes(expected: Sequence[str], checks: Sequence[dict]) -> dict:
    block = match_native_notes(expected, checks)
    if block.get("status") != "verified":
        raise ValueError("parameterized technical note print could not be verified")
    return dict(status="verified", page=1, lines=len("\n".join(expected).strip().splitlines()))


def verify_technical_note_print(path: Path, notes: Sequence[dict], *, review_content: bool = False) -> list[dict]:
    """Check visible manufacturing text at its native sheet position."""
    checks = _inspect_print_notes(path, notes, _inspect_technical_note, "technical note")
    if not review_content and any(row["status"] in {"different", "missing"} for row in checks):
        raise TechnicalNotePrintError(checks)
    return checks


class TitleTreatmentPrintError(ValueError):
    def __init__(self, checks: list[dict]):
        locations = [f"page {row['page']} {row['name']!r} ({row['status']})"
                     for row in checks if row["status"] in {"missing", "mismatch"}]
        super().__init__("printed title-block surface treatment differs at " + " · ".join(locations))
        self.checks = checks


def _inspect_title_block_cell(page, cell):
    check = {**cell, "status": "unmeasured"}
    px0, py0, px1, py1 = paper = tuple(value * MM_PER_POINT for value in page.get_bbox())
    left, bottom, right, top = bounds = cell["bounds_mm"]
    if not (px0 <= left < right <= px1 and py0 <= bottom < top <= py1):
        return check
    lines = list(_drawing_lines(page, bounds, crossing=True))
    if not _printed_cell_border(lines, bounds):
        return check
    inner = (left + .15, bottom + .15, right - .15, top - .15)
    # Exclude the thicker printed cell borders when checking whether the interior has ink.
    guard = .45
    if min(right - left, top - bottom) <= 2 * guard:
        return check
    interior = (left + guard, bottom + guard, right - guard, top - guard)
    raster = _render_print_region(page, interior)
    if raster is None:
        return check
    if raster.getextrema()[0] >= 200:
        if any(value for _, value in _contained_print_text(page, paper)):
            return {**check, "status": "missing", "printed": ""}
        return check
    # A neighboring note can extend across a rule even when the expected
    # text itself fits. Inspect the paper before filtering to the cell.
    runs, crossings = [], []
    for box, value in _contained_print_text(page, paper):
        x0, y0, x1, y1 = box
        if inner[0] <= x0 < x1 <= inner[2] and inner[1] <= y0 < y1 <= inner[3]:
            runs.append((box, value))
        elif (x0 < interior[2] and x1 > interior[0] and y0 < interior[3] and y1 > interior[1]
              and (x0 < left - .15 or x1 > right + .15 or y0 < bottom - .15 or y1 > top + .15)):
            crossings.append({"text": value, "bounds_mm": list(box)})
    if crossings:
        return {**check, "status": "mismatch", "reason": "text crosses a title-block cell border",
                "printed": "\n".join(_printed_note_lines([(b, t) for b, t in runs if t])),
                "crossing_text": crossings}
    if not runs or any(value is None or "\ufffd" in value for _, value in runs):
        return check
    printed = _printed_note_lines(runs)
    if len(printed) == 1 and _compact_text(printed[0]) == _compact_text(cell["text"]):
        glyphs = [box for box, _ in runs]
        clearance = min(min(x0 - left, y0 - bottom, right - x1, top - y1) for x0, y0, x1, y1 in glyphs)
        return {**check, "status": "verified", "printed": printed[0], "pdf_minimum_clearance_mm": round(clearance, 4)}
    if _only_text_in_note_region(page, interior, {box for box, _ in runs}):
        return {**check, "status": "mismatch", "printed": "\n".join(printed)}
    return check


def inspect_title_block_print(path: Path, cells: Sequence[dict]) -> list[dict]:
    """Read expected values inside measured title-block cells, with one result per cell."""
    return _inspect_print_notes(path, cells, _inspect_title_block_cell, "title-block cell")


_DESIGNER_PROPERTIES = {"DrawnBy", "DesignedBy"}


def printed_design_label(path: Path, cell: dict) -> dict | None:
    """Re-read a single-page signature and the immediately adjoining ruled label."""
    if cell.get("page") != 1 or cell.get("text") != "AI":
        return None
    result, = _inspect_print_notes(path, [cell], _design_label, "design signature")
    return result


def design_signature_evidence(path: Path, checks: Sequence[dict]) -> dict:
    """A drafting signature alone does not establish the design role on a generated sheet."""
    cells = [row for row in checks if row.get("property") in _DESIGNER_PROPERTIES]
    if not cells:
        return {"status": "missing", "reason": "no bound AI designer cell"}
    matches = []
    for cell in cells:
        if (cell.get("status") != "verified" or cell.get("native_value") != "AI"
                or cell.get("link") != f'$PRP:"{cell["property"]}"' or cell.get("text") != "AI"):
            return {"status": "mismatch", "reason": "designer property or printed value differs"}
        if label := printed_design_label(path, cell):
            matches.append(dict(**label, name=cell["name"], property=cell["property"],
                                signature_bounds_mm=cell["bounds_mm"]))
    if len(matches) != 1:
        return {"status": "unconfirmed", "reason": "expected one adjacent printed design caption"}
    return dict(status="verified", value="AI", **matches[0])


def _design_label(page, cell):
    if len(page.pdf) != 1:
        return None
    if _inspect_title_block_cell(page, cell)["status"] != "verified":
        return None
    left, bottom, right, top = cell["bounds_mm"]
    lines = list(_drawing_lines(page, (left - 35, bottom, right, top), crossing=True))
    # Only the nearest divider can delimit the caption. Never skip an
    # empty or damaged cell to find "Design" farther along the row.
    tol = PRINT_REGISTRATION_MM
    dividers = [x for (x, y), (u, v) in lines if abs(x - u) < .08
                and left - 35 <= x < right - tol and abs(x - left) > tol
                and min(y, v) < top - tol and max(y, v) > bottom + tol]
    if not dividers or max(dividers) >= left:
        return None
    bounds = [max(dividers), bottom, left, top]
    if not _printed_cell_border(lines, bounds):
        return None
    # A spanning rectangle could also enclose two shorter, independent rows.
    if any(abs(y - v) < .08 and bottom + tol < y < top - tol
           and min(x, u) < right - tol and max(x, u) > bounds[0] + tol
           and abs(x - u) > tol for (x, y), (u, v) in lines):
        return None
    runs = list(_contained_print_text(page, bounds))
    if not runs or not all(value for _, value in runs):
        return None
    labels = _printed_note_lines(runs)
    if len(labels) != 1 or _compact_text(labels[0]).casefold() not in {
            "设计", "设计人", "设计者", "design", "designedby"}:
        return None
    label = _inspect_title_block_cell(page, dict(text=labels[0], bounds_mm=bounds))
    if label["status"] == "verified":
        return dict(label=label["printed"], bounds_mm=bounds)
    return None


def _check_designer_pages(checks, count):
    covered = set()
    for row in checks:
        field = row.get("property")
        if field not in _DESIGNER_PROPERTIES:
            continue
        covered.add(row["page"])
        if row.get("native_value") != "AI" or row.get("link") != f'$PRP:"{field}"':
            row.update(status="mismatch", reason="missing native AI designer link", text="AI")
        elif row["status"] == "verified" and _compact_text(row["printed"]) != "AI":
            row.update(status="mismatch", reason="expected AI in the signature cell", text="AI")
    for page in sorted(set(range(1, count+1)) - covered):
        checks.append(dict(page=page, name="AI designer", property="DesignedBy", text="AI",
                           status="missing", reason="no native designer cell for this page"))


def _failed_title(row):
    return row["status"] in {"missing", "mismatch"} or (
        row["status"] == "unmeasured" and (row["property"] == "Revision" or
                                           row["property"] in _DESIGNER_PROPERTIES and row.get("native_value") == "AI"))


class TitleMetadataPrintError(ValueError):
    def __init__(self, checks: list[dict]):
        problems = [f"page {row['page']} {row['property']} ({row['status']})"
                    + (f" {row.get('reason', 'text differs')}, expected {row.get('text', '')!r},"
                       f" printed {row.get('printed', '')!r}, crossing "
                       f"{[item['text'] for item in row.get('crossing_text', [])]!r}"
                       if row['status'] == 'mismatch' else "")
                    for row in checks if _failed_title(row)]
        super().__init__("printed title-block values differ at " + " · ".join(problems))
        self.checks = checks


def verify_title_metadata_print(path: Path, cells: Sequence[dict], *, review_content: bool = False,
                                require_ai: bool = False) -> list[dict]:
    require_ai = require_ai or any(c.get("property") in _DESIGNER_PROPERTIES and c.get("native_value") == "AI"
                                   for c in cells)
    checks = _inspect_print_notes(path, cells, _inspect_title_block_cell, "title-block cell", require_ai=require_ai)
    if not review_content and any(_failed_title(row) for row in checks):
        raise TitleMetadataPrintError(checks)
    return checks


def verify_title_treatment_print(path: Path, cells: Sequence[dict]) -> list[dict]:
    """Compare visible text inside the registered treatment cell of each sheet."""
    checks = inspect_title_block_print(path, cells)
    if any(row["status"] in {"missing", "mismatch"} for row in checks):
        raise TitleTreatmentPrintError(checks)
    return checks


# The strokes are expressed in each glyph's own bounding box. Printing may
# change the glyph size or shift it slightly within its native text slot.
_HOLE_GLYPH_STROKES = {
    "⌴": [((0, 1), (0, 0)), ((0, 0), (1, 0)), ((1, 0), (1, 1))],
    "⌵": [((0, 1), (.5, 0)), ((.5, 0), (1, 1))],
    "↧": [((0, 1), (1, 1)), ((.5, 1), (.5, 0)), ((.125, .6), (.5, 0)), ((.875, .6), (.5, 0))],
}
_HOLE_BODY_TRANSLATION = str.maketrans({**dict.fromkeys(_HOLE_GLYPH_STROKES), "Ø": "Φ", "⌀": "Φ", "φ": "Φ", "−": "-"})


def _hole_body(text):
    return _compact_text(text.translate(_HOLE_BODY_TRANSLATION))


def _hole_glyph_strokes(page, box, symbol):
    left, bottom, right, top = box
    strokes = {tuple(sorted((tuple(round(value, 2) for value in start), tuple(round(value, 2) for value in end))))
               for start, end in _drawing_lines(page, box, crossing=True)
               if all(left <= x <= right and bottom <= y <= top for x, y in (start, end))}
    expected = _HOLE_GLYPH_STROKES[symbol]
    if len(expected) != len(strokes):
        return []
    xs, ys = zip(*(point for segment in strokes for point in segment), strict=True)
    x0, y0 = min(xs), min(ys)
    width, height = max(xs) - x0, max(ys) - y0
    if min(width, height) < .5:
        return []
    measured = [[((x - x0) / width, (y - y0) / height) for x, y in segment] for segment in strokes]
    matches = all(any(min(max(math.dist(a, p), math.dist(b, q)), max(math.dist(a, q), math.dist(b, p))) < .08
                      for p, q in measured) for a, b in expected)
    return _segment_samples(strokes) if matches else []


def _hole_note_glyphs(page, note, printed, fragments):
    expected = [ch for ch in note["text"] if ch in _HOLE_GLYPH_STROKES]
    if [ch for ch in printed if ch in _HOLE_GLYPH_STROKES] == expected:
        return [{"symbol": ch, "status": "verified", "method": "selectable_text"} for ch in expected]
    _, baseline, right, top = note["bounds_mm"]
    ends = [*(item["x_mm"] for item in fragments[1:]), right]
    slots = [(item, end) for item, end in zip(fragments, ends, strict=True) if item["text"] in _HOLE_GLYPH_STROKES]
    if [item["text"] for item, _ in slots] != expected:
        return [{"symbol": ch, "status": "unmeasured"} for ch in expected]
    results = []
    for item, end in slots:
        symbol = item["text"]
        inset = .12
        box = (item["x_mm"] + inset, baseline + inset, end - inset, min(top, baseline + note["height_mm"] + .25))
        check = {"symbol": symbol, "bounds_mm": box, "status": "unmeasured"}
        if box[2] > box[0] and (raster := _render_print_region(page, box)) is not None:
            if raster.getextrema()[0] >= 200:
                check["status"] = "missing"
            elif segments := _hole_glyph_strokes(page, box, symbol):
                check.update(status="verified", method="vector_strokes", segments_mm=segments)
        results.append(check)
    return results


def _depth_text_by_position(page, box, printed):
    """Some exports store both arrows after the line. Read their physical positions."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    left, bottom, right, top = box
    glyphs = []
    with closing(page.get_textpage()) as text:
        for index in range(text.count_chars()):
            code = raw.FPDFText_GetUnicode(text.raw, index)
            if not 0 < code <= 0x10FFFF or chr(code).isspace():
                continue
            try:
                x, y, u, v = (n * MM_PER_POINT for n in text.get_charbox(index))
            except pdfium.PdfiumError:
                continue
            if left <= x < u <= right and bottom <= y < v <= top:
                glyphs.append(((x + u) / 2, chr(code)))
    if len({x for x, _ in glyphs}) != len(glyphs):
        return None
    placed = "".join(c for _, c in sorted(glyphs))
    return placed if sorted(placed) == sorted(_compact_text(printed)) else None


def _inspect_hole_note(page, note):
    check = {**note, "status": "unmeasured"}
    if note.get("measurement_error"):
        return check
    paper = tuple(value * MM_PER_POINT for value in page.get_bbox())
    left, baseline, right, top = note["bounds_mm"]
    if not (paper[0] <= left < right <= paper[2] and paper[1] <= baseline < top <= paper[3]):
        return {**check, "measurement_error": "Native hole note extends outside the printed page"}
    margin = PRINT_REGISTRATION_MM
    box = (max(paper[0], left - margin), max(paper[1], baseline - margin),
           min(paper[2], right + margin), min(paper[3], top + margin))
    runs = sorted(_contained_print_text(page, box))
    if any(value is None or "\ufffd" in value for _, value in runs):
        return check
    printed = " ".join(value for _, value in runs)
    check["printed"] = printed
    body, expected = _hole_body(printed), _hole_body(note["text"])
    fragments = note["fragments"]
    if ("底孔" in note["text"] and "↧" in printed and body == expected
            and _compact_text(printed) != _compact_text(note["text"])):
        placed = _depth_text_by_position(page, box, printed)
        if not placed:
            return check
        check["printed_runs_text"] = printed
        check["printed"] = printed = placed
        if placed != _compact_text(note["text"]):
            return {**check, "status": "mismatch"}
    # Reverse counterbores spell out the machining side and depth. PDF text
    # runs can split at the sign, so compare the whole registered callout.
    prefix, reverse, _ = expected.partition("背面沉孔")
    if expected.startswith("两侧各") and body and not body.startswith("两侧各"):
        return {**check, "status": "mismatch"}
    if reverse and not any(ch in note["text"] for ch in _HOLE_GLYPH_STROKES):
        displayed = "".join(item["text"] for item in fragments)
        if _hole_body(displayed) != expected or any(ch in displayed for ch in _HOLE_GLYPH_STROKES):
            return {**check, "measurement_error": f"原生孔说明与显示文字不符 · {displayed}"}
        anchor = prefix.rstrip("，,")
        if body and ("沉孔" in body or (anchor and body.startswith(anchor))) and (
                body != expected or any(ch in printed for ch in _HOLE_GLYPH_STROKES)):
            return {**check, "status": "mismatch"}
    if body == expected:
        symbols = _hole_note_glyphs(page, note, printed, fragments)
        check["symbols"] = symbols
        check["text_status"] = "verified"
        if all(row["status"] == "verified" for row in symbols):
            check["status"] = "verified"
            check.update(_hole_note_layout(page, box, runs))
        elif any(row["status"] == "missing" for row in symbols):
            check["status"] = "symbol_missing"
        return check
    if not runs:
        # Exclude the leading tail and frame at the right of the text line. On
        # a raster-only page without text we cannot conclude that a note is absent.
        width, height = right - left, note["height_mm"]
        core = (left + .1 * width, baseline + .15 * height, right - .15 * width, baseline + height)
        raster = _render_print_region(page, core)
        if raster is not None and raster.getextrema()[0] >= 200 and any(value for _, value in _contained_print_text(page, paper)):
            check["status"] = "missing"
    elif re.sub(r"\d+(?:[.,]\d+)?", "#", body) == re.sub(r"\d+(?:[.,]\d+)?", "#", expected):
        positions = [item["x_mm"] for item in fragments if _hole_body(item["text"])]
        printed_positions = [bounds[0] for bounds, value in runs if _hole_body(value)]
        if len(positions) == len(printed_positions) and all(abs(a - b) < .85 for a, b in zip(positions, printed_positions)):
            check["status"] = "mismatch"
    return check


def _hole_note_layout(page, box, runs):
    from .detailing import _leader_enters_box

    # SolidWorks emits the symbols and the leader as paths. Intersect the
    # interior of each selectable text run to leave the symbols and baseline clear.
    inset = .15
    cores = [(x0 + inset, y0 + inset, x1 - inset, y1 - inset)
             for (x0, y0, x1, y1), text in runs if text.strip(" ⌴⌵↧")]
    if not cores:
        return {"layout_status": "unmeasured"}
    try:
        count = sum(any(_leader_enters_box(start, end, core) for core in cores)
                    for start, end in _drawing_lines(page, box, crossing=True))
    except ValueError:
        return {"layout_status": "unmeasured"}
    return {"layout_status": "crossing" if count else "clear", "text_stroke_crossings": count}


def _binding_margin_warnings(paper, frame, runs):
    """Flag text near the inside of the binding strip, including rotated dimensions.

    The outer half can contain zone labels and filing fields. Treat hits as
    advisory because templates may also put administrative text near the line.
    """
    left, bottom, _, top = frame
    warnings = []
    filing = {"日期", "签字", "底图总号", "旧底图总号", "描校", "描图", "借(通)用件登记", "零件代号"}
    for box, text in runs:
        x, y, right, upper = box
        if right <= paper[0] + left and text and _compact_text(text) in filing:
            continue
        gap = x - paper[0] - left
        # A rotated dimension may have moved entirely past the filing fields.
        rotated_size = (text and upper - y > right - x
                        and re.fullmatch(r"\d{2,}(?:\.\d+)?|\d\.\d+", text.strip()))
        if (text and gap < -.1 and (rotated_size or (x + right) / 2 - paper[0] > left / 2 + .1)
                and bottom < (y + upper) / 2 - paper[1] < top):
            warnings.append(dict(text=text, left_gap_mm=round(gap, 3),
                                 bounds_mm=[round(v, 3) for v in box]))
    return warnings


def _dimension_stroke_warnings(lines, runs):
    """Screen printed numeric dimensions and slot notes for crossing strokes."""
    from .detailing import _leader_enters_box

    rows = defaultdict(list)
    for index, (box, text) in enumerate(runs):
        if not text:
            continue
        numeric = text[0].isdigit() and all(c in "0123456789.,×±+- " for c in text)
        if not numeric and not re.match(r"^(?:两侧各)?(?:\d+[×xX])?腰型孔宽\d", _compact_text(text)):
            continue
        left, bottom, right, top = box
        core = (left + .35, bottom + .35, right - .35, top - .35)
        for row in range(math.floor(bottom / 10), math.floor(top / 10) + 1):
            rows[row].append((index, core, text))
    first, last = min(rows, default=0), max(rows, default=-1)
    hits = {}
    for a, b in lines:
        if math.dist(a, b) <= 8:
            continue
        lo, hi = sorted((a[1], b[1]))
        for row in range(max(first, math.floor(lo / 10)), min(last, math.floor(hi / 10)) + 1):
            for index, core, text in rows.get(row, ()):
                if index not in hits and _leader_enters_box(a, b, core):
                    hits[index] = dict(text=text, segment_mm=[[round(n, 3) for n in p] for p in (a, b)],
                                       bounds_mm=[round(n, 3) for n in runs[index][0]])
    return list(hits.values())


_PITCH_NOTE = re.compile(r"(\d+)×(\d+(?:\.\d+)?)\(=(\d+(?:\.\d+)?)\)")


def _printed_pitch_checks(views, runs):
    """Bind each row pitch to a distinct printed expression in its own lane."""
    expected = [note for view in views or () for note in view.get("pitch_notes", ())]
    if not expected:
        return []
    found = []
    for box, text in runs:
        if text and (match := _PITCH_NOTE.fullmatch(_compact_text(text))):
            found.append((box, text, match.groups()))
    used = set()
    checks = []
    for note in expected:
        ref = note["ref"]
        x, y = note["center_mm"]
        nearby = [i for i, ((l, b, r, t), _, _) in enumerate(found)
                  if ("h" if r - l > t - b else "v") == note["orient"]
                  and abs((l+r)/2 - x) <= 5 and abs((b+t)/2 - y) <= 4]
        if len(nearby) != 1 or nearby[0] in used:
            raise ValueError(f"{ref}: missing or ambiguous printed pitch near ({x:g}, {y:g}) mm")
        index, = nearby
        box, printed, values = found[index]
        wanted = _PITCH_NOTE.fullmatch(_compact_text(note["text"]))
        if not wanted or tuple(map(float, wanted.groups())) != tuple(map(float, values)):
            raise ValueError(f"{ref}: expected pitch {note['text']}, printed {printed}")
        used.add(index)
        checks.append(dict(**note, printed=printed, bounds_mm=list(box), status="verified"))
    return checks


def _inspect_printed_clearance(page, views=None):
    paper = tuple(value * MM_PER_POINT for value in page.get_bbox())
    result = {}
    runs = []
    try:
        # Dense assembly sheets can contain hundreds of thousands of edges.
        # Stream them once and retain only possible full-length frame rules.
        rules = []
        width, height = paper[2] - paper[0], paper[3] - paper[1]
        has_lines = False

        def segments():
            nonlocal has_lines
            for a, b in _drawing_lines(page, paper, crossing=True):
                has_lines = True
                if abs(a[0]-b[0]) >= .6 * width or abs(a[1]-b[1]) >= .8 * height:
                    rules.append((a, b))
                yield a, b

        runs = list(_contained_print_text(page, paper))
        warnings = _dimension_stroke_warnings(segments(), runs)
        if has_lines and runs:
            result["dimension_stroke_warnings"] = warnings
        frame = _printed_sheet_frame(rules, paper)
        if frame and frame[0] >= 15:
            result["binding_margin_warnings"] = _binding_margin_warnings(paper, frame, runs)
    except ValueError:
        pass
    if pitches := _printed_pitch_checks(views, runs):
        result["pitch_print_checks"] = pitches
    return result


def _check_note_frame(page, rows):
    """Compare native note envelopes to the detected PDF frame once per page."""
    paper = tuple(value * MM_PER_POINT for value in page.get_bbox())
    try:
        frame = _printed_sheet_frame(_drawing_lines(page, paper, crossing=True), paper)
    except ValueError:
        frame = None
    for row in rows:
        row.pop("frame_gap_mm", None)
        row.pop("frame_clearances_mm", None)
        row.pop("page_hole_shift", None)
        row["frame_status"] = "unmeasured"
        if frame is None or row.get("measurement_error") or not row.get("bounds_mm"):
            continue
        left, bottom, right, top = row["bounds_mm"]
        gaps = dict(left=left - paper[0] - frame[0], bottom=bottom - paper[1] - frame[1],
                    right=frame[2] + paper[0] - right, top=frame[3] + paper[1] - top)
        row["frame_clearances_mm"] = gaps
        gap = min(gaps.values())
        row.update(frame_gap_mm=round(gap, 3), frame_status="outside_frame" if gap < -.1 else "clear")


def _hole_shift(rows):
    """Smallest common X shift on a 0.1 mm grid. Only hole envelopes are constrained."""
    if any(r.get("frame_status") not in ("clear", "outside_frame") for r in rows):
        return dict(status="unmeasured")
    gaps = [r["frame_clearances_mm"] for r in rows]
    if any(min(g["top"], g["bottom"]) < 0 for g in gaps):
        return dict(status="vertical_overflow")
    lo = math.ceil(max(-g["left"] for g in gaps) * 10)
    hi = math.floor(min(g["right"] for g in gaps) * 10)
    if lo > hi:
        return dict(status="no_common_shift")
    return dict(status="trial", interval_mm=[lo / 10, hi / 10], shift_mm=max(lo, min(0, hi)) / 10)


def verify_hole_note_print(path: Path, notes: Sequence[dict], *, review_content: bool = False) -> list[dict]:
    """Verify printable single-line hole notes at their saved drawing coordinates."""
    checks = _inspect_print_notes(path, notes, _inspect_hole_note, "hole note", check_frame=True)
    # Input can interleave sheets. Include even notes on the opposite edge.
    pages = {}
    for row in checks:
        pages.setdefault(row["page"], []).append(row)
    for rows in pages.values():
        outside = [r for r in rows if r["frame_status"] == "outside_frame"]
        if outside:
            trial = _hole_shift(rows)
            for row in outside:
                row["page_hole_shift"] = trial
    if not review_content and any(row["status"] in _HOLE_PRINT_FAILURES for row in checks):
        raise HoleNotePrintError(checks)
    return checks


def _pocket_finish_arrow(page, tip, origin):
    allowance = PRINT_REGISTRATION_MM
    bounds = (min(tip[0], origin[0]) - allowance, min(tip[1], origin[1]) - allowance,
              max(tip[0], origin[0]) + allowance, max(tip[1], origin[1]) + allowance)
    length = math.dist(origin, tip)
    if length <= allowance:
        return {}
    ux, uy = ((a - b) / length for a, b in zip(origin, tip, strict=True))
    leader, wings = None, {}
    for start, end in _drawing_lines(page, bounds, crossing=True):
        if math.dist(end, tip) < math.dist(start, tip):
            start, end = end, start
        if math.dist(start, tip) > allowance:
            continue
        if math.dist(end, origin) <= allowance:
            leader = (start, end)
            continue
        dx, dy = end[0] - start[0], end[1] - start[1]
        across = ux * dy - uy * dx
        if .8 <= dx * ux + dy * uy <= min(8., .7 * length) and .15 <= abs(across) <= 2.5:
            wings[across > 0] = (start, end)
    if leader is not None and len(wings) == 2:
        return {"shaft_mm": leader, "arrowhead_mm": list(wings.values())}
    return {}


def _inspect_pocket_floor_finish(page, mark):
    from .annotation_refs import roughness_um

    check = {**mark, "status": "unmeasured"}
    origin = mark["symbol_position_mm"]
    tip = mark["leader_tip_mm"]
    paper = tuple(value * MM_PER_POINT for value in page.get_bbox())
    x, y = origin
    bounds = (max(paper[0], x - 14.), max(paper[1], y), min(paper[2], x + 14.), min(paper[3], y + 13.))
    if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
        return check
    runs = sorted(_contained_print_text(page, bounds))
    if any(text is None or "\ufffd" in text for _, text in runs):
        return check
    named = [text for _, text in runs if text.lstrip().lower().startswith("ra") and roughness_um(text) is not None]
    joined = " ".join(text for _, text in runs)
    if not named and joined.lstrip().lower().startswith("ra") and roughness_um(joined) is not None:
        named = [joined]
    if len(named) != 1:
        return check
    [value] = named
    observed = roughness_um(value)
    check.update(printed=value, printed_ra_um=observed)
    mid_x, mid_y = ((a + b) / 2 for a, b in zip(tip, origin, strict=True))
    raster = _render_print_region(page, (mid_x - .35, mid_y - .35, mid_x + .35, mid_y + .35))
    if raster is None:
        return check
    if raster.getextrema()[0] >= 200:
        return {**check, "status": "missing_leader"}
    if not (geometry := _pocket_finish_arrow(page, tip, origin)):
        return check
    check["leader_print"] = geometry
    check["status"] = "verified" if math.isclose(observed, mark["ra_um"], abs_tol=1e-9) else "mismatch"
    return check


def verify_pocket_floor_finish_print(path: Path, marks: Sequence[dict], *, review_content: bool = False) -> list[dict]:
    """Identify the section floor Ra text through its saved leader and arrowhead."""
    checks = _inspect_print_notes(path, sorted(marks, key=itemgetter("page")), _inspect_pocket_floor_finish, "pocket floor finish")
    if not review_content and any(row["status"] in {"mismatch", "missing_leader"} for row in checks):
        raise PocketFloorPrintError(checks)
    return checks


def _wrapped_bom_text(ordered, native):
    """Identify separators inserted by extraction between distinct lines of one BOM cell."""
    if len(ordered) < 2:
        return None
    text = ordered[0][1]
    breaks = []
    for (prev_box, prev), (box, fragment) in zip(ordered, ordered[1:]):
        # Keep all internal spaces, including trailing/leading spaces in a PDF
        # object. A synthetic join on the same baseline is never a line wrap.
        if (prev_box[1] >= box[3] and prev and fragment
                and not prev[-1].isspace() and not fragment[0].isspace()):
            breaks.append(len(text))
        else:
            text += " "
        text += fragment
    if breaks and text.split() == native.split():
        return {"text": text, "breaks": breaks}
    return None


def _printed_cell_text(page, bounds, expected, runs):
    left, bottom, right, top = bounds
    inside = [(box, value) for box, value in runs
              if left <= box[0] < box[2] <= right and bottom <= box[1] < box[3] <= top]
    native = expected
    expected = "".join(expected.split())
    interior = (left + .25, bottom + .25, right - .25, top - .25)
    if min(interior[2] - interior[0], interior[3] - interior[1]) <= 0:
        return {"status": "unmeasured"}
    raster = _render_print_region(page, interior)
    if raster is None:
        return {"status": "unmeasured"}
    if raster.getextrema()[0] >= 200:
        return {"status": "missing" if expected else "verified", "printed": ""}
    if not inside or any(value is None for _, value in inside):
        return {"status": "unmeasured"}
    # Recombine readable fragments for a match, but require a single visible text
    # object to assert a mismatch without guessing the exporter's reading order.
    ordered = sorted(inside, key=lambda run: (-run[0][3], run[0][0]))
    printed = " ".join(value for _, value in ordered)
    if "".join(printed.split()) == expected:
        if printed.split() != native.split() and (wrap := _wrapped_bom_text(ordered, native)):
            return {"status": "verified", "printed": printed, "line_wrap": wrap}
        return {"status": "verified", "printed": printed}
    if len(inside) == 1:
        return {"status": "mismatch", "printed": printed}
    return {"status": "unmeasured", "printed": printed}


def _spanning_bom_text(page, bounds, cells):
    """Split visible PDF text objects that cover several registered table cells."""
    from ctypes import c_void_p, cast

    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    if not hasattr(raw, "FPDFText_GetTextObject"):
        return []

    def contains(region, box):
        x0, y0, x1, y1 = box
        return region[0] <= x0 < x1 <= region[2] and region[1] <= y0 < y1 <= region[3]

    with closing(page.get_textpage()) as text:
        spanning = set()
        for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT], textpage=text):
            box = tuple(value * MM_PER_POINT for value in obj.get_bounds())
            if contains(bounds, box) and not any(contains(cell, box) for cell in cells) and _visible_pdf_text(obj):
                spanning.add(cast(obj.raw, c_void_p).value)
        if not spanning:
            return []
        fragments, ambiguous = defaultdict(lambda: defaultdict(list)), set()
        for index in range(text.count_chars()):
            address = cast(raw.FPDFText_GetTextObject(text.raw, index), c_void_p).value
            if address not in spanning:
                continue
            code = raw.FPDFText_GetUnicode(text.raw, index)
            if not 0 < code <= 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                ambiguous.add(address)
                continue
            char = chr(code)
            if char.isspace():
                continue
            try:
                box = tuple(value * MM_PER_POINT for value in text.get_charbox(index))
            except pdfium.PdfiumError:
                ambiguous.add(address)
                continue
            matches = [i for i, cell in enumerate(cells) if contains(cell, box)]
            if len(matches) != 1:
                ambiguous.add(address)
                continue
            fragments[address][matches[0]].append((box, char))
    return [((min(box[0] for box, _ in glyphs), min(box[1] for box, _ in glyphs),
              max(box[2] for box, _ in glyphs), max(box[3] for box, _ in glyphs)), "".join(char for _, char in glyphs))
            for address, pieces in fragments.items() if address not in ambiguous and len(pieces) > 1
            for glyphs in pieces.values()]


def _bom_content_checks(page, lines, table, registered):
    if error := table.get("cell_measurement_error"):
        return {"measurement_error": error}
    if not registered:
        return {"measurement_error": "Printed BOM table bounds could not be registered"}
    runs = list(_contained_print_text(page, table["bounds_mm"]))
    bordered = {tuple(cell["bounds_mm"]) for cell in table["cells"] if _printed_cell_border(lines, cell["bounds_mm"])}
    if len(bordered) > 1:
        runs.extend(_spanning_bom_text(page, table["bounds_mm"], sorted(bordered)))
    cells = []
    for native in table["cells"]:
        bounds = native["bounds_mm"]
        reading = {"status": "unmeasured"}
        if tuple(bounds) in bordered:
            reading = _printed_cell_text(page, bounds, native["expected"], runs)
        cells.append({**native, **reading})
    return {"cells": cells}


def inspect_side_hole_section_print(path: Path, section, scale: float) -> list[dict]:
    """Verify each wall and drill tip segment at its projected position on the review sheet."""
    import pypdfium2 as pdfium

    b = section.bbox
    x, y = section.center
    left_view = section.counterbore_column or section.pointed_slot_cut
    contours = section.geometry["pointed_slots" if section.pointed_slot_cut else "edges"]
    if left_view:
        # Left view looks along X, so the counterbore enters from the right.
        u0, u1, v0, v1 = -b.ymax, -b.ymin, b.zmin, b.zmax
        if not contours:
            raise ValueError("left section has no planned walls")
    else:
        u0, u1, v0, v1 = b.xmin, b.xmax, b.ymin, b.ymax
    dx = x - scale * (u0 + u1) / 2
    dy = y - scale * (v0 + v1) / 2
    bounds = (dx + scale * u0 - 1, dy + scale * v0 - 1,
              dx + scale * u1 + 1, dy + scale * v1 + 1)
    try:
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document:
            if len(document) != 1:
                raise ValueError("side-hole section requires a single sheet")
            with closing(document[0]) as page:
                lines = list(_drawing_lines(page, bounds, crossing=True))
    except pdfium.PdfiumError as exc:
        raise ValueError("cannot read section PDF") from exc
    checks = []
    for index, contour in enumerate(contours):
        points = ([(dx - scale * q[1], dy + scale * q[2]) for q in contour] if left_view
                  else [(dx + scale * q[0], dy + scale * q[1]) for q in contour])
        errors = []
        for a, b in zip(points, points[1:]):
            error, match = min(((min(max(math.dist(a, c), math.dist(b, d)), max(math.dist(a, d), math.dist(b, c))), i)
                                for i, (c, d) in enumerate(lines)), default=(math.inf, -1))
            # SW vector coordinates are quantized in both directions. Never
            # allow a whole short tip segment to disappear inside the tolerance.
            if error > min(.08, math.dist(a, b) / 4):
                raise ValueError(f"section {section.label} hole {index + 1} missing printed segment {a} to {b}")
            lines.pop(match)
            errors.append(error)
        identity = ({"hole": index // 2 + 1, "wall": index % 2 + 1} if section.counterbore_column
                    else {"hole": index + 1})
        checks.append({"section": section.label, **identity, "segments": len(errors),
                       "max_endpoint_error_mm": max(errors), "expected_points_mm": points})
    return checks


def inspect_bom_print(path: Path, tables: Sequence[dict]) -> list[dict]:
    """Verify native BOM geometry and visible contents in an assembly PDF."""
    import pypdfium2 as pdfium

    checks = []
    try:
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document:
            for number, page_tables in groupby(tables, key=itemgetter("page")):
                if type(number) is not int or not 1 <= number <= len(document):
                    raise ValueError(f"BOM table outside the printed page range: {number!r}")
                with closing(document[number - 1]) as page:
                    paper = tuple(value * MM_PER_POINT for value in page.get_bbox())
                    lines = list(_drawing_lines(page, paper, crossing=True))
                    overflow = _print_crossings(lines, paper, interior_margin=5)
                    frame = _printed_sheet_frame(lines, paper)
                    for table in page_tables:
                        check = {key: table[key] for key in ("page", "view", "bounds_mm", "measurement_error") if key in table}
                        check.update(status="off_sheet" if overflow else "unmeasured", off_sheet_count=len(overflow),
                                     off_sheet_segments_mm=_segment_samples(overflow))
                        registered = "bounds_mm" in table and _printed_table_border(lines, table["bounds_mm"])
                        if registered:
                            crossings = _print_crossings(lines, table["bounds_mm"], interior_margin=1)
                            check.update(status="crossing" if crossings else "off_sheet" if overflow else "clear",
                                         crossing_count=len(crossings), crossing_segments_mm=_segment_samples(crossings))
                            if frame is not None:
                                left, bottom, right, top = table["bounds_mm"]
                                check["frame_gap_mm"] = round(min(left - frame[0], bottom - frame[1],
                                                                  frame[2] - right, frame[3] - top), 3)
                        if "cells" in table or "cell_measurement_error" in table:
                            check["content"] = _bom_content_checks(page, lines, table, registered)
                        checks.append(check)
    except pdfium.PdfiumError as exc:
        raise ValueError(f"Cannot inspect BOM table strokes in {path}: {exc}") from exc
    return checks


def verify_bom_print(path: Path, tables: Sequence[dict], *, review_content: bool = False) -> list[dict]:
    checks = inspect_bom_print(path, tables)
    issues = []
    for field, location in (("crossing_count", "BOM tables"), ("off_sheet_count", "paper edges")):
        if pages := sorted({check["page"] for check in checks if check.get(field)}):
            issues.append(f"printed strokes crossing {location} on pages {pages}")
    if not review_content:
        for check in checks:
            wrong = [f"row {cell['row']} column {cell['column']} ({cell['field']})"
                     for cell in check.get("content", {}).get("cells", ()) if cell["status"] in {"mismatch", "missing"}]
            if wrong:
                issues.append(f"printed BOM contents differ on page {check['page']}: {', '.join(wrong)}")
    if issues:
        raise BomPrintError(issues, checks)
    return checks


def _printed_circle_outlines(lines):
    """Recognize the closed polygonal circles that SolidWorks emits as PDF strokes."""
    chain = []
    for start, end in lines:
        if not chain or chain[-1] != start:
            chain = [start]
        chain.append(end)
        if end != chain[0]:
            continue
        if len(chain) >= 17:
            xs, ys = zip(*chain)
            left, bottom, right, top = min(xs), min(ys), max(xs), max(ys)
            width, height = right - left, top - bottom
            if 2 <= width <= 20 and abs(width - height) <= .15:
                center = ((left + right) / 2, (bottom + top) / 2)
                if all(abs(math.dist(point, center) - width / 2) <= .15 for point in chain):
                    yield (left, bottom, right, top), tuple(chain)
        chain = []


def _circle_center(bounds):
    left, bottom, right, top = bounds
    return (left + right) / 2, (bottom + top) / 2


def _match_printed_circles(balloons, circles):
    measurements = [(bounds, _circle_center(bounds), (bounds[2] - bounds[0]) / 2) for bounds in circles]
    choices = []
    for balloon in balloons:
        position = balloon["position_mm"]
        choices.append({bounds for bounds, center, radius in measurements
                        if position is not None and math.dist(position, center) <= radius + PRINT_REGISTRATION_MM})
    matched = {}
    while True:
        single = {index: next(iter(options)) for index, options in enumerate(choices) if len(options) == 1}
        counts = Counter(single.values())
        confirmed = {index: bounds for index, bounds in single.items() if counts[bounds] == 1}
        if not confirmed:
            return matched, choices
        matched.update(confirmed)
        for options in choices:
            options.difference_update(confirmed.values())


def _projected_outline_gap(first, second, axis):
    ax, ay = axis
    u = [x * ax + y * ay for x, y in first]
    v = [x * ax + y * ay for x, y in second]
    return max(min(v) - max(u), min(u) - max(v))


def _printed_circle_gap(outlines, first, second):
    a, b = outlines[first], outlines[second]
    first_x, first_y = _circle_center(first)
    second_x, second_y = _circle_center(second)
    dx, dy = second_x - first_x, second_y - first_y
    length = math.hypot(dx, dy)
    axis = (dx / length, dy / length) if length else (1., 0.)
    gap = _projected_outline_gap(a, b, axis)
    if gap >= 0:
        return gap
    # Confirm an overlap against every separating axis of the printed polygons.
    for outline in (a, b):
        for start, end in zip(outline, outline[1:]):
            dx, dy = end[0] - start[0], end[1] - start[1]
            length = math.hypot(dx, dy)
            gap = max(gap, _projected_outline_gap(a, b, (dy / length, -dx / length)))
    return gap


def _printed_balloon_pairs(matched, remaining):
    for (i, first), (j, second) in combinations(sorted(matched.items()), 2):
        yield (i, j), (first, second)
    # An isolated pair can be measured together even if the marks fit both outlines.
    candidate_counts = Counter(bounds for choices in remaining for bounds in choices)
    pairs = defaultdict(list)
    for index, choices in enumerate(remaining):
        if len(choices) == 2:
            pairs[frozenset(choices)].append(index)
    for bounds, indices in pairs.items():
        if len(indices) == 2 and all(candidate_counts[box] == 2 for box in bounds):
            yield tuple(indices), tuple(sorted(bounds))


def _balloon_outline_spacing(balloons, outlines, matched, remaining):
    nearest = None
    overlaps = []
    for indices, bounds in _printed_balloon_pairs(matched, remaining):
        gap = _printed_circle_gap(outlines, *bounds)
        members = [{key: balloons[index][key] for key in ("item", "sheet", "view", "name", "position_mm")
                    if key in balloons[index]} for index in indices]
        pair = {"members": members, "gap_mm": round(gap, 3)}
        if nearest is None or pair["gap_mm"] < nearest["gap_mm"]:
            nearest = pair
        if gap < -PRINT_BALLOON_OVERLAP_MM:
            overlaps.append(pair)
    return {"nearest_pair": nearest, "overlaps": overlaps}


def _visible_pdf_text(obj):
    from ctypes import byref, c_uint

    import pypdfium2.raw as raw

    mode = raw.FPDFTextObj_GetTextRenderMode(obj.raw)
    channels = []
    if mode in (raw.FPDF_TEXTRENDERMODE_FILL, raw.FPDF_TEXTRENDERMODE_FILL_STROKE,
                raw.FPDF_TEXTRENDERMODE_FILL_CLIP, raw.FPDF_TEXTRENDERMODE_FILL_STROKE_CLIP):
        channels.append(raw.FPDFPageObj_GetFillColor)
    if mode in (raw.FPDF_TEXTRENDERMODE_STROKE, raw.FPDF_TEXTRENDERMODE_FILL_STROKE,
                raw.FPDF_TEXTRENDERMODE_STROKE_CLIP, raw.FPDF_TEXTRENDERMODE_FILL_STROKE_CLIP):
        channels.append(raw.FPDFPageObj_GetStrokeColor)
    r, g, b, alpha = c_uint(), c_uint(), c_uint(), c_uint()
    return any(read(obj.raw, byref(r), byref(g), byref(b), byref(alpha))
               and alpha.value > 0 and min(r.value, g.value, b.value) < 245 for read in channels)


def _text_inside_circle(text_bounds, circle):
    center_x, center_y = _circle_center(circle)
    radius_x, radius_y = (circle[2] - circle[0]) / 2, (circle[3] - circle[1]) / 2
    left, bottom, right, top = text_bounds
    return ((max(abs(left - center_x), abs(right - center_x)) / radius_x) ** 2
            + (max(abs(bottom - center_y), abs(top - center_y)) / radius_y) ** 2 < 1)


def _balloon_text_objects(page, paper, matched):
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    values = defaultdict(list)
    with closing(page.get_textpage()) as text_page:
        for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT], textpage=text_page):
            bounds = tuple(value * MM_PER_POINT - paper[index % 2]
                           for index, value in enumerate(obj.get_bounds()))
            covered = [index for index, circle in matched.items() if _text_inside_circle(bounds, circle)]
            if not covered or not _visible_pdf_text(obj):
                continue
            try:
                value = obj.extract().strip()
            except (pdfium.PdfiumError, UnicodeError):
                value = None
            if value != "":
                for index in covered:
                    values[index].append(value)
    return values


def _render_print_region(page, bounds):
    if page.get_rotation():
        return None
    left, bottom, right, top = (value / MM_PER_POINT for value in bounds)
    width, height = page.get_size()
    crop = (left, bottom, width - right, height - top)
    if min(crop) < 0:
        return None
    with closing(page.render(scale=4, crop=crop, grayscale=True, optimize_mode="print")) as bitmap:
        return bitmap.to_pil().convert("L")


def _continued_ordinate_text(runs, origin, angle, bounds, paper_origin):
    u = (math.cos(angle), math.sin(angle))
    v = (-u[1], u[0])
    left, bottom, right, top = bounds
    end = max(math.sumprod((x - paper_origin[0], y - paper_origin[1]), u)
              for x, y in ((left, bottom), (left, top), (right, bottom), (right, top)))
    start = math.sumprod(origin, u)
    return any(
        abs(math.remainder(heading - angle, math.tau)) <= .04
        and abs(math.sumprod(anchor, v) - math.sumprod(origin, v)) <= PRINT_REGISTRATION_MM
        and max(start + PRINT_REGISTRATION_MM, end - PRINT_REGISTRATION_MM) < math.sumprod(anchor, u) <= end + .7
        for anchor, heading, _, _ in runs
    )


def _ordinate_print_offset(anchor, angle, native):
    heading = native["angle_rad"]
    if abs(math.remainder(angle - heading, math.tau)) > .04:
        return None
    dx, dy = (p - n for p, n in zip(anchor, native["anchor_mm"], strict=True))
    cos, sin = math.cos(heading), math.sin(heading)
    along = dx * cos + dy * sin
    transverse = -dx * sin + dy * cos
    # CAD reports a display anchor. The PDF font's baseline can shift across the text height.
    if abs(along) <= PRINT_REGISTRATION_MM and abs(transverse) <= native["height_mm"] * .45 + PRINT_REGISTRATION_MM:
        return [round(along, 4), round(transverse, 4)]
    return None


def inspect_ordinate_repair_print(path: Path, repairs: Sequence[dict]) -> list[dict]:
    """Read the visible PDF number at each saved native ordinate text anchor."""
    return _inspect_nominal_print(path, repairs)


class ShaftBoreDepthPrintError(ValueError):
    def __init__(self, checks):
        self.checks = checks
        failed = [f"{row['ref']} on page {row['page']} ({row['status']})"
                  for row in checks if row["status"] != "verified"]
        super().__init__(f"unverified shaft bore depth print: {', '.join(failed)}")


def verify_shaft_bore_depth_print(path: Path, depths: Sequence[dict]) -> list[dict]:
    """Require a single visible nominal at each saved shaft depth dimension."""
    checks = _inspect_nominal_print(path, depths, report_overlaps=True)
    if any(row["status"] != "verified" for row in checks):
        raise ShaftBoreDepthPrintError(checks)
    return checks


def inspect_view_dimension_print(path: Path, rows: Sequence[dict]) -> list[dict]:
    """Require distinct, visible PDF numbers registered to the selected display dimensions."""
    checks = _inspect_nominal_print(path, rows, report_overlaps=True, sheet_coordinates=True)
    used = set()
    for check in checks:
        if check["status"] != "verified":
            raise ValueError(f"{check['sheet']}/{check['view']}/{check['name']}: PDF {check['status']}, "
                             f"expected {check.get('expected')}, found {check.get('printed')}")
        key = (check["page"], *check["bounds_mm"])
        if key in used:
            raise ValueError("one PDF number was matched to multiple native dimensions")
        used.add(key)
    return checks


def _inspect_nominal_print(path: Path, repairs: Sequence[dict], *, report_overlaps: bool = False,
                           sheet_coordinates: bool = False) -> list[dict]:
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    checks = []
    by_page = defaultdict(list)
    for repair in repairs:
        row = {field: repair[field] for field in ("sheet", "view", "name")}
        if "ref" in repair:
            row["ref"] = repair["ref"]
        native = repair.get("print_nominal")
        if native is None:
            checks.append({**row, "status": "unmeasured", "reason": "native nominal text or position unavailable"})
        else:
            by_page[native["page"]].append((row, native))
    if not by_page:
        return checks
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document:
        for number, entries in sorted(by_page.items()):
            if not 1 <= number <= len(document):
                raise ValueError(f"missing PDF page {number} for native dimension text")
            with closing(document[number - 1]) as page, closing(page.get_textpage()) as text_page:
                left, bottom, right, top = page.get_bbox()
                if sheet_coordinates and (page.get_rotation() or left or bottom):
                    raise ValueError(f"unsupported rotation or origin on PDF page {number}")
                runs = []
                for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT], textpage=text_page):
                    if not _visible_pdf_text(obj):
                        continue
                    matrix = obj.get_matrix()
                    anchor = ((matrix.e - left) * MM_PER_POINT, (matrix.f - bottom) * MM_PER_POINT)
                    angle = math.atan2(matrix.b, matrix.a)
                    try:
                        text = obj.extract().strip()
                    except (pdfium.PdfiumError, UnicodeError):
                        text = None
                    bounds = tuple(value * MM_PER_POINT for value in obj.get_bounds())
                    runs.append((anchor, angle, text, bounds))
                for row, native in entries:
                    matched = [(anchor, angle, text, bounds, offset) for anchor, angle, text, bounds in runs
                               if (offset := _ordinate_print_offset(anchor, angle, native)) is not None]
                    result = {**row, "page": number, "expected": native["text"], "anchor_mm": native["anchor_mm"],
                              "angle_rad": native["angle_rad"], "height_mm": native["height_mm"],
                              "status": "unmeasured", "reason": "could not isolate visible printed text at the native anchor"}
                    if report_overlaps and len(matched) > 1:
                        result.update(status="overlap", candidates=[text for _, _, text, _, _ in matched])
                    if len(matched) == 1:
                        anchor, angle, text, bounds, offset = matched[0]
                        if sheet_coordinates and not (0 <= bounds[0] < bounds[2] <= right * MM_PER_POINT
                                                      and 0 <= bounds[1] < bounds[3] <= top * MM_PER_POINT):
                            raise ValueError(f"dimension outside PDF page {number}")
                        if text and not _continued_ordinate_text(runs, anchor, angle, bounds, (left * MM_PER_POINT, bottom * MM_PER_POINT)):
                            image = _render_print_region(page, bounds)
                            if image is not None and image.getextrema()[0] < 200:
                                expected = native["text"].replace("−", "-")
                                result.pop("reason")
                                result.update(printed=text, bounds_mm=list(bounds), registration_offset_mm=offset,
                                              status="verified" if text.replace("−", "-") == expected else "mismatch")
                    checks.append(result)
    return checks


def verify_ordinate_print_replay(path: Path, baseline: Sequence[dict]) -> list[dict]:
    """Recheck a companion or replay PDF against the same saved CAD text anchors."""
    identity = ("sheet", "view", "name")
    geometry = ("page", "anchor_mm", "angle_rad", "height_mm")
    repairs = []
    for row in baseline:
        repair = {field: row[field] for field in identity}
        if "expected" in row:
            repair["print_nominal"] = {**{field: row[field] for field in geometry}, "text": row["expected"]}
        repairs.append(repair)
    observed = inspect_ordinate_repair_print(path, repairs)
    verified = {tuple(row[field] for field in identity) for row in baseline if row["status"] == "verified"}
    for row in observed:
        label = f"{row['sheet']} / {row['view']} / {row['name']}"
        if row["status"] == "mismatch":
            raise ValueError(f"ordinate {label} prints {row['printed']!r}, expected {row['expected']!r}")
        if row["status"] != "verified" and tuple(row[field] for field in identity) in verified:
            raise ValueError(f"could not repeat the verified ordinate print check for {label}")
    return observed


def _balloon_ink(page, circle):
    """Read the circle's interior and rim in a small PDF print raster."""
    image = _render_print_region(page, circle)
    if image is None:
        return None
    pixels = image.load()
    interior = (1 - .7 / min(circle[2] - circle[0], circle[3] - circle[1])) ** 2
    rim = set()
    for y in range(image.height):
        dy = 2 * (y + .5) / image.height - 1
        for x in range(image.width):
            if pixels[x, y] >= 200:
                continue
            dx = 2 * (x + .5) / image.width - 1
            distance = dx * dx + dy * dy
            if distance < interior:
                return True, False
            if .8 ** 2 <= distance <= 1.15 ** 2:
                rim.add((dx > 0, dy > 0))
    return False, len(rim) == 4


def _inspect_printed_balloon_items(page, paper, balloons, matched):
    numeric = {index: circle for index, circle in matched.items()
               if (item := balloons[index]["item"]).isascii() and item.isdecimal()}
    if not numeric:
        return {}
    text = _balloon_text_objects(page, paper, numeric)
    result = {}
    for index, circle in numeric.items():
        values = text.get(index, ())
        printed = {"status": "unmeasured"}
        if ink := _balloon_ink(page, circle):
            interior, visible_rim = ink
            if not interior and visible_rim:
                printed["status"] = "missing"
            elif interior and len(values) == 1 and (value := values[0]) and value.isascii() and value.isdecimal():
                printed = {"status": "verified" if value == balloons[index]["item"] else "mismatch", "text": value}
        result[index] = printed
    return result


def _printed_sheet_frame(lines, paper):
    x, y, right, top = paper
    bounds = ((min(a[0], b[0]) - x, min(a[1], b[1]) - y, max(a[0], b[0]) - x, max(a[1], b[1]) - y)
              for a, b in lines)
    return rectangular_sheet_frame(bounds, (right - x, top - y))


def _printed_balloon_leaders(lines, matched, balloons):
    """Locate unique straight radial strokes. Flag conflicts for review, not automatic rejection."""
    from .detailing import _leaders_cross, _seg_point_dist

    centers = {i: _circle_center(box) for i, box in matched.items()}
    radii = {i: (box[2] - box[0] + box[3] - box[1]) / 4 for i, box in matched.items()}
    # Index the possible connection points so dense machine silhouettes are scanned once.
    near = defaultdict(list)
    for i, (x, y) in centers.items():
        extent = radii[i] + PRINT_BALLOON_OVERLAP_MM
        for col in range(math.floor((x - extent) / 10), math.floor((x + extent) / 10) + 1):
            for row in range(math.floor((y - extent) / 10), math.floor((y + extent) / 10) + 1):
                near[col, row].append(i)
    candidates = defaultdict(set)
    for a, b in lines:
        length = math.dist(a, b)
        if length < 1:
            continue
        for start, end in ((a, b), (b, a)):
            x, y = start
            for i in near.get((math.floor(x / 10), math.floor(y / 10)), ()):
                cx, cy = centers[i]
                if abs(math.dist(start, centers[i]) - radii[i]) > PRINT_BALLOON_OVERLAP_MM:
                    continue
                dx, dy = end[0] - x, end[1] - y
                if (x - cx) * dx + (y - cy) * dy <= 0:
                    continue
                if abs((x - cx) * dy - (y - cy) * dx) / length <= PRINT_BALLOON_OVERLAP_MM:
                    candidates[i].add((start, end))
    leaders = {i: next(iter(options)) for i, options in candidates.items() if len(options) == 1}
    conflicts = []

    def flag(kind, i, j):
        members = [{key: balloons[index][key] for key in ("item", "sheet", "view", "name") if key in balloons[index]}
                   for index in (i, j)]
        conflicts.append({"kind": kind, "members": members})

    for i, j in combinations(sorted(leaders), 2):
        a, b = leaders[i]
        c, d = leaders[j]
        if _leaders_cross(a, b, c, d) and min(math.dist(p, q) for p in (a, b) for q in (c, d)) > PRINT_EDGE_JOIN_MM:
            flag("crossing", i, j)
    for i in sorted(leaders):
        for j, center in centers.items():
            if i != j and _seg_point_dist(center, *leaders[i]) < radii[j] - PRINT_BALLOON_OVERLAP_MM:
                flag("enters_circle", i, j)
    return leaders, conflicts


def _balloon_frame_page(page, number: int, balloons: Sequence[dict]) -> dict:
    paper = tuple(value * MM_PER_POINT for value in page.get_bbox())
    raw_lines = list(_drawing_lines(page, paper, crossing=True))
    frame = _printed_sheet_frame(raw_lines, paper)
    lines = [((a[0] - paper[0], a[1] - paper[1]), (b[0] - paper[0], b[1] - paper[1])) for a, b in raw_lines]
    outlines = dict(_printed_circle_outlines(lines))
    matched, remaining = _match_printed_circles(balloons, outlines)
    leaders, conflicts = _printed_balloon_leaders(lines, matched, balloons)
    printed_items = _inspect_printed_balloon_items(page, paper, balloons, matched)
    checks = []
    for index, balloon in enumerate(balloons):
        check = {**balloon, "status": "unmeasured"}
        checks.append(check)
        if (circle := matched.get(index)) is None:
            continue
        check["circle_bounds_mm"] = [round(value, 3) for value in circle]
        if index in leaders:
            check["radial_stroke_mm"] = [[round(value, 3) for value in point] for point in leaders[index]]
        if index in printed_items:
            check["printed_item"] = printed_items[index]
        if frame is None:
            continue
        gaps = (circle[0] - frame[0], circle[1] - frame[1], frame[2] - circle[2], frame[3] - circle[3])
        edge, gap = min(zip(("left", "bottom", "right", "top"), gaps, strict=True), key=lambda pair: pair[1])
        check.update(status="outside_frame" if gap < -.1 else "clear",
                     nearest_edge=edge, clearance_mm=round(gap, 3))
    return {"page": number, "frame_bounds_mm": [round(value, 3) for value in frame] if frame is not None else None,
            **({"leader_conflicts": conflicts} if conflicts else {}),
            "balloons": checks, "outline_spacing": _balloon_outline_spacing(balloons, outlines, matched, remaining)}


def _read_balloon_frames(path: Path, pages, *, single_page=False) -> list[dict]:
    import pypdfium2 as pdfium

    checks = []
    try:
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document:
            if single_page and len(document) != 1:
                raise ValueError(f"Expected one page to measure BOM balloons in {path}")
            for number in sorted(pages):
                if type(number) is not int or not 1 <= number <= len(document):
                    raise ValueError(f"BOM balloons outside the printed page range: {number!r}")
                with closing(document[number - 1]) as page:
                    checks.append(_balloon_frame_page(page, number, pages[number]))
    except pdfium.PdfiumError as exc:
        raise ValueError(f"Cannot inspect printed BOM balloons in {path}: {exc}") from exc
    return checks


def inspect_balloon_frame_print(path: Path, balloons: Sequence[dict]) -> dict:
    """Locate saved circular BOM balloons on a single-sheet PDF."""
    return _read_balloon_frames(path, {1: balloons}, single_page=True)[0]


def inspect_balloon_frame_pages(path: Path, balloons: Sequence[dict]) -> list[dict]:
    """Match each saved circular balloon only against its own PDF page."""
    pages = defaultdict(list)
    for balloon in balloons:
        pages[balloon["page"]].append(balloon)
    return _read_balloon_frames(path, pages)


def verify_balloon_frame_checks(checks: list[dict]) -> None:
    issues = []
    for check in checks:
        outside = [f"{row['item']} ({row['nearest_edge']} {row['clearance_mm']:g} mm)"
                   for row in check["balloons"] if row["status"] == "outside_frame"]
        if outside:
            issues.append(f"BOM balloons outside the printed inner frame on page {check['page']}: {', '.join(outside)}")
        overlaps = [" and ".join(row["item"] for row in pair["members"]) + f" ({-pair['gap_mm']:g} mm)"
                    for pair in check.get("outline_spacing", {}).get("overlaps", ())]
        if overlaps:
            issues.append(f"overlapping printed BOM balloons on page {check['page']}: {', '.join(overlaps)}")
        missing, mismatches = [], []
        for row in check["balloons"]:
            if printed := row.get("printed_item"):
                if printed["status"] == "missing":
                    missing.append(row["item"])
                elif printed["status"] == "mismatch":
                    mismatches.append(f"{row['item']} printed as {printed['text']}")
        if missing:
            issues.append(f"missing printed BOM balloon numbers on page {check['page']}: {', '.join(missing)}")
        if mismatches:
            issues.append(f"printed BOM balloon number mismatch on page {check['page']}: {', '.join(mismatches)}")
    if issues:
        raise BalloonFramePrintError(issues, checks)


def verify_balloon_frame_print(path: Path, balloons: Sequence[dict]) -> dict:
    check = inspect_balloon_frame_print(path, balloons)
    verify_balloon_frame_checks([check])
    return check


def _ink(image):
    return image.convert("L").point(lambda level: 255 if level < 235 else 0, mode="L")


def drawing_sheet_sizes(sheets) -> tuple[tuple[float, float], ...]:
    """Normalize CAD-reported paper dimensions in the drawing's sheet order."""
    if not isinstance(sheets, (list, tuple)) or not sheets:
        raise ValueError("CAD did not report any drawing sheets")
    sizes = []
    for size in sheets:
        if (not isinstance(size, (list, tuple)) or len(size) != 2
                or not all(type(value) in (int, float) and math.isfinite(value) and value > 0 for value in size)):
            raise ValueError(f"Invalid CAD paper dimensions for sheet {len(sizes) + 1}: {size!r}")
        sizes.append((float(size[0]), float(size[1])))
    return tuple(sizes)


def _render_sheet(page, path, expected_size, label):
    size = page.get_size()
    if not all(math.isfinite(value) and value > 0 for value in size):
        raise ValueError(f"Invalid PDF paper dimensions for {path}{label}")
    actual = tuple(value * MM_PER_POINT for value in size)
    if expected_size is not None and not all(
            math.isclose(value, planned, abs_tol=SHEET_TOLERANCE_MM, rel_tol=0)
            for value, planned in zip(actual, expected_size, strict=True)):
        raise ValueError(f"Wrong PDF paper size for {path}{label}: {actual[0]:.2f} × {actual[1]:.2f} mm, "
                         f"expected {expected_size[0]:g} × {expected_size[1]:g} mm")
    with closing(page.render(scale=min(2, 2500 / max(size)), optimize_mode="print")) as bitmap:
        return actual, bitmap.to_pil().convert("RGB")


def inspect_native_drawing_pdf(path: Path, expected_sheets: tuple[tuple[float, float] | None, ...] | None) -> dict:
    """Check each printed page of an existing drawing whose view layout may be unknown."""
    import pypdfium2 as pdfium

    sheets = []
    try:
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document:
            page_count = len(document)
            if expected_sheets is not None and page_count != len(expected_sheets):
                raise ValueError(f"Expected {len(expected_sheets)} drawing pages in {path}, found {page_count}")
            if page_count == 0:
                raise ValueError(f"Drawing PDF has no pages: {path}")
            for index in range(page_count):
                expected = expected_sheets[index] if expected_sheets is not None else None
                with closing(document[index]) as page:
                    actual, image = _render_sheet(page, path, expected, f" (page {index + 1})")
                ink_pixels = _ink(image).histogram()[255]
                if not ink_pixels:
                    raise ValueError(f"Drawing PDF page {index + 1} is blank: {path}")
                sheets.append({"page": index + 1, "size_mm": [round(value, 3) for value in actual],
                               "ink_pixels": ink_pixels})
    except pdfium.PdfiumError as exc:
        raise ValueError(f"Cannot open or render drawing PDF {path}: {exc}") from exc
    return {"page_count": page_count, "sheets": sheets, "native_page_count_verified": expected_sheets is not None,
            "native_sheet_layout_verified": expected_sheets is not None and all(size is not None for size in expected_sheets)}


def compare_drawing_pdf(reference: Path, exported: Path, *, solidworks_replay: bool = False) -> dict:
    """Compare printed pages of two exports of the same drawing revision."""
    import pypdfium2 as pdfium
    from PIL import ImageChops

    rounding_pages = []
    vector_replay_pages = []
    try:
        with (_PDFIUM_LOCK, closing(pdfium.PdfDocument(reference)) as approved,
              closing(pdfium.PdfDocument(exported)) as output):
            count = len(approved)
            if not count or len(output) != count:
                raise ValueError(f"Exported PDF has {len(output)} pages, archived PDF has {count}")
            for index in range(count):
                number = index + 1
                with closing(approved[index]) as before, closing(output[index]) as after:
                    sheet, old = _render_sheet(before, reference, None, f" (page {number})")
                    _, new = _render_sheet(after, exported, sheet, f" (page {number})")
                if new.size != old.size:
                    raise ValueError(f"Exported PDF page {number} renders at a different paper size from the archive")
                old_ink = _ink(old)
                if old_ink.getbbox() is None:
                    raise ValueError(f"Archived PDF page {number} is blank")
                difference = ImageChops.difference(old, new)
                bounds = difference.getbbox()
                if bounds:
                    # Printer rounding can alter edge luminance by one gray level.
                    if (all(maximum <= 2 for _, maximum in difference.getextrema())
                            and difference.convert("L").getextrema()[1] <= 1
                            and ImageChops.difference(old_ink, _ink(new)).getbbox() is None):
                        rounding_pages.append(number)
                        continue
                    if solidworks_replay:
                        from .pdf_vector_replay import same_vector_replay

                        with closing(approved[index]) as before, closing(output[index]) as after:
                            if same_vector_replay(before, after, old_ink, _ink(new)):
                                vector_replay_pages.append(number)
                                continue
                    region = [round(pixel * sheet[axis % 2] / old.size[axis % 2], 2) for axis, pixel in enumerate(bounds)]
                    raise ValueError(f"Exported PDF page {number} differs from the archived drawing "
                                     f"in region {region} mm from the top left")
    except pdfium.PdfiumError as exc:
        raise ValueError(f"Cannot render PDF pages for comparison: {exc}") from exc
    return {"page_count": count, "rendered_pages_match": True,
            **({"raster_rounding_pages": rounding_pages} if rounding_pages else {}),
            **({"solidworks_vector_replay_pages": vector_replay_pages} if vector_replay_pages else {})}


def _pixel_box(center, extent, sheet, raster_size, margin=0.0):
    x, y = center
    w, h = extent
    W, H = sheet
    width, height = raster_size
    # Drawing plans use a lower-left origin. The rendered image starts at the upper left.
    left = max(0, round((x - w / 2 - margin) * width / W))
    right = min(width, round((x + w / 2 + margin) * width / W))
    top = max(0, round((H - y - h / 2 - margin) * height / H))
    bottom = min(height, round((H - y + h / 2 + margin) * height / H))
    return left, top, right, bottom


def _span(image):
    box = image.getbbox()
    return (box[2] - box[0], box[3] - box[1]) if box else (0, 0)


def _view_region(view, sheet):
    center = view["origin_on_sheet"]
    extent = view["size_mm"]
    if (len(center) != 2 or len(extent) != 2 or not all(math.isfinite(n) for n in (*center, *extent))
            or min(extent) <= 0 or any(not 0 < center[i] < sheet[i] for i in range(2))):
        raise ValueError(f"Invalid print layout for view {view['type']!r}")
    return center, extent


def _edge_on_span(marks, center, extent, sheet):
    """Find two long parallel printed edges of a narrow side view."""
    from PIL import Image

    short, long = sorted(extent)
    if short > 2 or long < 10 * short:
        return None
    region = marks.crop(_pixel_box(center, extent, sheet, marks.size, 0.4))
    long_axis = 0 if extent[0] >= extent[1] else 1
    if long_axis == 1:
        region = region.transpose(Image.Transpose.TRANSPOSE)
    long_pixels = long * marks.size[long_axis] / sheet[long_axis]
    short_unit = marks.size[1 - long_axis] / sheet[1 - long_axis]
    rows = [y for y in range(region.height)
            if region.crop((0, y, region.width, y + 1)).histogram()[255] >= 0.55 * long_pixels]
    if len(rows) < 2 or rows[-1] - rows[0] < max(2, 0.55 * short * short_unit):
        return None
    return round((rows[-1] - rows[0]) / short_unit, 3)


def _enclosed_view_area(marks, center, extent, sheet):
    """Recognize a continuous stepped outline that misses the regular interior strips."""
    from PIL import Image, ImageDraw

    region = marks.crop(_pixel_box(center, extent, sheet, marks.size, 0.45))
    padded = Image.new("L", (region.width + 2, region.height + 2))
    padded.paste(region, (1, 1))
    ImageDraw.floodfill(padded, (0, 0), 127)
    enclosed = padded.point([255] + [0] * 255)
    planned = [size * pixels / page for size, pixels, page in zip(extent, marks.size, sheet, strict=True)]
    if any(actual < 0.86 * expected for actual, expected in zip(_span(enclosed), planned, strict=True)):
        return None
    area = enclosed.histogram()[255]
    if area < 0.2 * math.prod(planned):
        return None
    return round(area * math.prod(sheet) / math.prod(marks.size), 3)


def _panel_iso_witnesses(view, path, has_ink):
    """Match all four edges of each +Z face in the saved SolidWorks isometric projection."""
    boxes = view.get("panel_boxes_mm")
    if not boxes or not view.get("native_outline_mm"):
        return 0
    scale = view["native_iso_scale"]
    cx, cy = view["origin_on_sheet"]
    x0, y0, z0 = [(min(b[i] for b in boxes) + max(b[i + 1] for b in boxes)) / 2 for i in (0, 2, 4)]
    lines = drawing_view_strokes(path, 0, view["native_outline_mm"])

    def project(x, y, z):
        x, y, z = x - x0, y - y0, z - z0
        return cx + scale * (x - z) / math.sqrt(2), cy + scale * (2 * y - x - z) / math.sqrt(6)

    for left, right, bottom, top, _, z in boxes:
        points = [project(x, y, z) for x, y in ((left, bottom), (left, top), (right, top), (right, bottom))]
        for a, b in zip(points, points[1:] + points[:1]):
            if not any((math.dist(a, start) <= .1 and math.dist(b, end) <= .1) or
                       (math.dist(b, start) <= .1 and math.dist(a, end) <= .1) for start, end in lines):
                return 0
            if not all(has_ink(tuple(x + f * (y - x) for x, y in zip(a, b))) for f in (.2, .5, .8)):
                return 0
    return len(boxes)


def _isolated_iso_box(area, box):
    """Exclude small adjacent annotations cut by a native view boundary.

    Only trim a peripheral fragment separated by an empty band. The retained
    projection must still pass the original size and two-direction strip tests.
    """
    left, top, right, bottom = box
    width, height = area.size
    columns, rows = area.getprojection()

    def trim(flags):
        limit = len(flags) // 8
        gap = max(3, len(flags) // 40)
        if not flags[0]:
            return 0
        for i in range(1, limit + 1):
            if not any(flags[i:i + gap]):
                return i
        return 0

    x0, x1 = trim(columns), width - trim(columns[::-1])
    y0, y1 = trim(rows), height - trim(rows[::-1])
    if (x0, y0, x1, y1) == (0, 0, width, height):
        return box
    if area.crop((x0, y0, x1, y1)).histogram()[255] < .9 * area.histogram()[255]:
        return box
    return left + x0, top + y0, left + x1, top + y1


def _view_marks(marks, view, sheet, *, path=None):
    center, extent = _view_region(view, sheet)
    name = " ".join(filter(None, (view["type"], view.get("label"))))
    if overflow := view_paper_overflow(view_paper_bounds(center, extent), sheet):
        edges = ", ".join(f"{edge} {distance:g} mm" for edge, distance in overflow.items())
        raise ValueError(f"Planned view {name!r} extends outside the paper ({edges})")
    x, y = center
    w, h = extent
    margin = max(2, min(5, max(extent) * 0.08))
    area_box = _pixel_box(center, extent, sheet, marks.size, margin)
    if view["type"] == "iso" and view.get("native_outline_mm"):
        area_box = _isolated_iso_box(marks.crop(area_box), area_box)
    area = marks.crop(area_box)
    width, height = marks.size
    planned = (w * width / sheet[0], h * height / sheet[1])
    bounds = area.getbbox()
    spans = (bounds[2] - bounds[0], bounds[3] - bounds[1]) if bounds else (0, 0)
    pixels = area.histogram()[255]

    # Short strokes, a view label, or a single stray line are insufficient.
    # Look for separated marks in several interior strips in both directions.
    strip_x, strip_y = x, y
    strip_width, strip_height = w, h
    if view["type"] == "iso" and bounds:
        # The planned layout reserves the projection of an enclosing box.
        # Sample the printed silhouette within that box for sparse assemblies.
        strip_x = (area_box[0] + (bounds[0] + bounds[2]) / 2) * sheet[0] / width
        strip_y = sheet[1] - (area_box[1] + (bounds[1] + bounds[3]) / 2) * sheet[1] / height
        strip_width = spans[0] * sheet[0] / width
        strip_height = spans[1] * sheet[1] / height
    horizontal, vertical = 0, 0
    for offset in (-0.28, 0.0, 0.28):
        across = marks.crop(_pixel_box((x, strip_y + offset * strip_height),
                                       (w + 2 * margin, h * 0.10), sheet, marks.size))
        up = marks.crop(_pixel_box((strip_x + offset * strip_width, y),
                                   (w * 0.10, h + 2 * margin), sheet, marks.size))
        horizontal += _span(across)[0] >= 0.28 * planned[0]
        vertical += _span(up)[1] >= 0.28 * planned[1]
    edge_span = _edge_on_span(marks, center, extent, sheet) if min(horizontal, vertical) < 2 else None
    panels = view.get("panel_outlines_mm", ())
    enclosed = (_enclosed_view_area(marks, center, extent, sheet)
                if not panels and min(horizontal, vertical) < 2 and edge_span is None and view["type"] != "iso" else None)
    section_samples = view.get("section_outline_samples_mm", ())
    native_edges = view.get("native_outline_samples_mm", ())

    def has_ink(point):
        return marks.crop(_pixel_box(point, (.7, .7), sheet, marks.size)).getbbox() is not None

    # A native view may list an edge whose projected stroke is partly occluded.
    # Count complete witnessed edges and keep the planned end-section checks strict.
    supported_edges = [edge for edge in native_edges if all(map(has_ink, edge))]
    section_witnessed = bool(section_samples and all(has_ink((x + dx, y + dy)) for dx, dy in section_samples))
    native_witnessed = len(supported_edges) >= max(3, len(native_edges) - len(native_edges) // 5)
    assembly_iso = view["type"] == "iso" and view.get("native_iso_scale") and view.get("native_outline_mm")
    assembly_side = view["type"] in ("left", "right") and view.get("native_side_scale")
    if (assembly_iso or assembly_side) and native_edges:
        # An assembly's padded view frame can be much wider than its visible
        # outline. Require the peripheral edges and both native spans before
        # using projected strokes in place of the padded dimensions.
        native_witnessed = (native_witnessed and len(native_edges) >= 4
                            and all(edge in supported_edges for edge in native_edges[:4]))
        if native_witnessed:
            for coords, pixels_mm, actual in zip(zip(*(pt for edge in native_edges for pt in edge)),
                                                 (width/sheet[0], height/sheet[1]), spans, strict=True):
                if actual < .9 * (max(coords)-min(coords)) * pixels_mm:
                    native_witnessed = False
                    break
    if panels:
        # Independent panels leave empty space between the near and far rows.
        # Require four printed sides for every projected panel, including the short returns.
        lines = drawing_view_strokes(path, 0, (x - w / 2 - margin, y - h / 2 - margin,
                                               x + w / 2 + margin, y + h / 2 + margin))
        for rect in panels:
            left, bottom, right, top = rect
            witnesses = [(left + f * (right - left), y0) for y0 in (bottom, top) for f in (.2, .5, .8)]
            witnesses += [(x0, bottom + f * (top - bottom)) for x0 in (left, right) for f in (.2, .5, .8)]
            if not _printed_cell_border(lines, rect, tolerance=.08) or not all(map(has_ink, witnesses)):
                raise ValueError(f"Missing printed panel outline in {name!r} at {rect}")
    iso_panels = _panel_iso_witnesses(view, path, has_ink) if view["type"] == "iso" else 0
    witnessed_outline = section_witnessed or native_witnessed
    witness_count = len(section_samples) if section_witnessed else sum(map(len, supported_edges))
    if native_witnessed and not assembly_side:
        # SolidWorks reserves margins in GetOutline. The sampled visible edges give
        # a lower bound on the true printed span of a sparse isometric projection.
        actual_sample_spans = [max(values) - min(values) for values in zip(*(point for edge in supported_edges for point in edge))]
        planned = tuple(min(expected, measured * pixels / page)
                        for expected, measured, pixels, page in zip(planned, actual_sample_spans, marks.size, sheet, strict=True))
    if (any(actual < 0.52 * length for actual, length in zip(spans, planned))
            or (min(horizontal, vertical) < 2 and edge_span is None and enclosed is None
                and not witnessed_outline and not panels and not iso_panels)
            or pixels >= 0.65 * area.width * area.height):
        raise ValueError(f"Missing or incomplete printed view {name!r}")
    return {"view": name, "origin_on_sheet_mm": list(center),
            "planned_size_mm": list(extent), "ink_pixels": pixels,
            "ink_span_mm": [round(spans[0] * sheet[0] / width, 2), round(spans[1] * sheet[1] / height, 2)],
            "covered_strips": [horizontal, vertical],
            **({"verified_panel_outlines": len(panels)} if panels else {}),
            **({"verified_isometric_panel_faces": iso_panels} if iso_panels else {}),
            **({"verified_outline_samples": witness_count} if witnessed_outline else {}),
            **({"enclosed_area_mm2": enclosed} if enclosed is not None else {}),
            **({"edge_on_span_mm": edge_span} if edge_span is not None else {})}


def _view_change(before, after, view, sheet):
    from PIL import ImageChops, ImageFilter

    center, extent = _view_region(view, sheet)
    box = _pixel_box(center, extent, sheet, after.size, 0.5)
    old, new = before.crop(box), after.crop(box)
    density = after.width * after.height / math.prod(sheet)
    radius = max(1, round(PRINT_REGISTRATION_MM * math.sqrt(density)))
    tolerance = ImageFilter.MaxFilter(2 * radius + 1)
    added = ImageChops.subtract(new, old.filter(tolerance)).histogram()[255]
    removed = ImageChops.subtract(old, new.filter(tolerance)).histogram()[255]
    area = (added + removed) / density
    minimum = max(0.75, 0.01 * min(old.histogram()[255], new.histogram()[255]) / density)
    return {"changed_ink_mm2": round(area, 3), "minimum_change_mm2": round(minimum, 3), "changed": area >= minimum}


def inspect_round_hole_print(preview: Path, sheet_mm: tuple[float, float], centers: tuple[tuple[float, float], tuple[float, float]],
                             diameter_mm: float, *, forbidden_center: tuple[float, float]) -> dict:
    """Verify printed circular edges after registering to the unchanged hole in centers[0]."""
    from PIL import Image, ImageFilter

    with Image.open(preview) as image:
        marks = _ink(image).filter(ImageFilter.MaxFilter(3))
    sx, sy = marks.width / sheet_mm[0], marks.height / sheet_mm[1]
    rx, ry = diameter_mm * sx / 2, diameter_mm * sy / 2
    if min(rx, ry) < 5:
        raise ValueError(f"Printed hole contour is too small to verify in {preview}")
    pixels = marks.load()
    per_quadrant, required_hits = 12, 9
    total_samples = per_quadrant * 4
    angles = (math.tau * (index + 0.5) / total_samples for index in range(total_samples))
    samples = [(rx * math.cos(angle), ry * math.sin(angle)) for angle in angles]

    def to_pixels(point):
        return point[0] * sx, marks.height - point[1] * sy

    def coverage(center, offset):
        x, y = center[0] + offset[0], center[1] + offset[1]
        points = [(round(x + dx), round(y + dy)) for dx, dy in samples]
        hits = [0 <= u < marks.width and 0 <= v < marks.height and bool(pixels[u, v]) for u, v in points]
        return tuple(sum(hits[index:index + per_quadrant]) for index in range(0, total_samples, per_quadrant))

    fixed, moving = map(to_pixels, centers)
    # A saved native view can retain its original placement when plate thickness is revised.
    # Both circles and the excluded position must use the same registration to the unchanged hole.
    dx, dy = round(sx * 2.5), round(sy * 2.5)
    candidates = []
    for offset in ((x, y) for x in range(-dx, dx + 1) for y in range(-dy, dy + 1)):
        anchor = coverage(fixed, offset)
        if min(anchor) >= required_hits:
            relocated = coverage(moving, offset)
            if min(relocated) >= required_hits:
                candidates.append((offset, (anchor, relocated)))
    if not candidates:
        raise ValueError(f"Missing printed round hole contour at the expected location in {preview}")
    offset, scores = max(candidates, key=lambda item: (sum(map(sum, item[1])), -math.hypot(*item[0])))
    forbidden = coverage(to_pixels(forbidden_center), offset)
    if min(forbidden) >= required_hits:
        raise ValueError(f"Printed round hole contour remains at the superseded location in {preview}")
    return {"diameter_on_sheet_mm": round(diameter_mm, 3),
            "registered_offset_mm": [round(offset[0] / sx, 3), round(-offset[1] / sy, 3)],
            "holes": [{"center_on_sheet_mm": [round(x + offset[0] / sx, 3), round(y - offset[1] / sy, 3)],
                       "quadrant_hits": list(score)} for (x, y), score in zip(centers, scores, strict=True)],
            "excluded_center_on_sheet_mm": list(forbidden_center), "excluded_quadrant_hits": list(forbidden)}


def _hatch_strokes(region, separation, *, min_span=0):
    from PIL import ImageFilter

    raw = region.load()
    pixels = region.filter(ImageFilter.MaxFilter(3)).load()
    rows = [round((index + 1) * (region.height - 1) / 8) for index in range(7)]
    middle = rows[3]
    best = 0
    for slope in (-1.5, -1, -0.67, 0.67, 1, 1.5):
        offsets = [round(slope * (row - middle)) for row in rows]
        count, previous, previous_hit = 0, -separation, -2
        first = None
        for x in range(-min(offsets), region.width - max(offsets)):
            if sum(bool(raw[x, row]) for row in rows) > 4:
                continue
            hits = sum(bool(pixels[x + dx, row]) for row, dx in zip(rows, offsets, strict=True))
            if hits >= 6:
                if x > previous_hit + 1 and x - previous >= separation:
                    if first is None:
                        first = x
                    count += 1
                    previous = x
                previous_hit = x
        if first is not None and previous - first >= min_span:
            best = max(best, count)
    return best


def inspect_shaft_section_print(preview: Path, sheet_mm: tuple[float, float], view: dict,
                                steps: tuple[tuple[float, float], ...], bore_mm: float) -> dict:
    """Check a full, horizontal longitudinal section of a through-bored stepped shaft."""
    from PIL import Image, ImageFilter

    with Image.open(preview) as image:
        marks = _ink(image)
    center, extent = _view_region(view, sheet_mm)
    scale = view["scale"]
    length = sum(span for span, _ in steps)
    px, py = marks.width / sheet_mm[0], marks.height / sheet_mm[1]
    sx, sy = px * scale, py * scale
    left = center[0] * px - length * sx / 2
    axis = (sheet_mm[1] - center[1]) * py
    bore = bore_mm / 2
    edges = marks.filter(ImageFilter.MaxFilter(3))
    spans = []
    start = 0.
    for width, diameter in steps:
        spans.append((start, start + width, diameter / 2))
        start += width
    if min(bore, *(radius - bore for _, _, radius in spans)) * sy < 7:
        raise ValueError(f"Printed bore or section walls are too small to verify in {preview}")

    def strip(a, b, y0, y1, origin):
        x, y = origin
        return (round(x + a * sx), round(y - y1 * sy), round(x + b * sx), round(y - y0 * sy))

    def ink(region, image):
        return image.crop(region).histogram()[255] / ((region[2] - region[0]) * (region[3] - region[1]))

    def axial_marks(a, b, height, origin):
        x0, y, x1, _ = strip(a, b, height, height, origin)
        return ink((x0, y, x1, y + 1), edges)

    def radial_marks(at, lo, hi, origin):
        x, y0, _, y1 = strip(at, at, lo, hi, origin)
        return ink((x, y0, x + 1, y1), edges)

    # Native edits can anchor one end of the view instead of recentering the new length.
    search_x = round((1.25 + abs(extent[0] - length * scale) / 2) * px)
    search_y = round(1.25 * py)
    matches = []
    for dx, dy in ((x, y) for x in range(-search_x, search_x + 1) for y in range(-search_y, search_y + 1)):
        origin = left + dx, axis + dy
        ends = []
        for at, radius in ((0, spans[0][2]), (length, spans[-1][2])):
            margin = (radius - bore) * .2
            ends.extend((radial_marks(at, bore + margin, radius - margin, origin),
                         radial_marks(at, -radius + margin, -bore - margin, origin)))
        if min(ends) < .72:
            continue
        walls = [axial_marks(a + (b - a) * .12, b - (b - a) * .12, h, origin)
                 for a, b, radius in spans for h in (-radius, -bore, bore, radius)]
        if min(walls) >= .86:
            matches.append((sum(ends) + sum(walls), -math.hypot(dx, dy), origin, walls))
    if not matches:
        raise ValueError(f"Printed longitudinal section is missing the stepped outline or both full-length bore walls in {preview}")
    _, _, origin, walls = max(matches)

    separation = max(5, round(.9 * px))
    evidence = []
    for index, (a, b, radius) in enumerate(spans):
        first, last = a + (b - a) * .16, b - (b - a) * .16
        strokes, cavity_ink = [], []
        for sign in (1, -1):
            inner = bore + (radius - bore) * .18
            outer = radius - (radius - bore) * .18
            material = sorted((sign * inner, sign * outer))
            cavity = sorted((sign * bore * .22, sign * bore * .8))
            solid_region = strip(first, last, *material, origin)
            void_region = strip(first, last, *cavity, origin)
            strokes.append(_hatch_strokes(marks.crop(solid_region), separation))
            cavity_ink.append(ink(void_region, marks))
            cavity_image = marks.crop(void_region)
            # A diameter glyph can contain several nearby diagonals. Hatch strokes repeat across the cavity.
            cavity_hatch = _hatch_strokes(cavity_image, separation, min_span=round(cavity_image.width / 4))
            if cavity_ink[-1] >= .20 or cavity_hatch >= 2:
                raise ValueError(f"Printed bore cavity is filled or hatched on shaft step {index + 1} in {preview}")
        if min(strokes) < 2:
            raise ValueError(f"Missing printed hatch strokes on one or both sides of shaft step {index + 1} in {preview}")
        evidence.append({"axial_range_mm": [a, b], "bore_wall_coverage": [round(walls[index * 4 + k], 3) for k in (1, 2)],
                         "hatch_strokes": strokes, "bore_cavity_ink_fraction": [round(fraction, 3) for fraction in cavity_ink]})
    return {"length_mm": length, "bore_mm": bore_mm, "steps": evidence,
            "left_end_on_sheet_mm": round(origin[0] / px, 3), "axis_on_sheet_mm": round(sheet_mm[1] - origin[1] / py, 3)}


def _channel_rim_check(lines, origin, target):
    """Require both concentric circles and the actual slot edge at the predicted offset."""
    center = [a+b for a, b in zip(origin, target["offset_mm"], strict=True)]
    inner, outer = target["radii_mm"]
    tol = min(.08, (outer-inner)/4, inner/8)
    name = f"{target['group']}[{target['instance']}]"
    if tol <= 0:
        raise ValueError(f"{name} invalid channel radii")
    coverage = []
    for radius in (inner, outer):
        arcs = []
        for a, b in lines:
            if any(abs(math.dist(p, center)-radius) > tol for p in (a, b)):
                continue
            start, end = sorted(math.atan2(p[1]-center[1], p[0]-center[0]) % math.tau for p in (a, b))
            if end-start > math.pi:
                start, end = end, start+math.tau
            if end-start > math.pi/6:
                continue
            arcs.append((start, min(end, math.tau)))
            if end > math.tau:
                arcs.append((0., end-math.tau))
        stop = covered = 0.
        for a, b in sorted(arcs):
            covered += max(0., b-max(stop, a))
            stop = max(stop, b)
        if (math.tau-covered)*radius > tol*2:
            raise ValueError(f"{name} incomplete printed rim at radius {radius:g} mm")
        coverage.append(covered/math.tau)
    along = target["along"]
    across = 1-along
    delta = target["edge_offset_mm"]
    edge = center[across]+delta
    spans = [sorted((a[along]-center[along], b[along]-center[along])) for a, b in lines
             if abs(a[across]-edge) <= tol and abs(b[across]-edge) <= tol
             and abs(a[along]-b[along]) > 2*tol]
    if abs(delta) < outer:
        half = math.sqrt(outer**2-delta**2)
        if (not any(abs(b+half) <= tol for a, b in spans)
                or not any(abs(a-half) <= tol for a, b in spans)
                or any(a < half-tol and b > -half+tol for a, b in spans)):
            raise ValueError(f"{name} channel edge does not stop at printed rim")
    else:
        stop = -outer/4
        for a, b in sorted(spans):
            if a <= stop+tol:
                stop = max(stop, b)
        if stop < outer/4-tol:
            raise ValueError(f"{name} missing continuous channel edge")
    return dict(group=target["group"], instance=target["instance"], center_mm=center,
                rim_coverage=coverage, edge_offset_mm=delta)


def _channel_wall_covered(lines, target):
    """Match the full length of an axial wall or shoulder, including split PDF strokes."""
    a, b = target["points"]
    axis = 0 if abs(a[0]-b[0]) > abs(a[1]-b[1]) else 1
    other = 1-axis
    lo, hi = sorted((a[axis], b[axis]))
    tol = min(.08, (hi-lo)/4)
    if tol <= 0 or abs(a[other]-b[other]) > 1e-6:
        raise ValueError("invalid projected channel wall")
    spans = []
    for p, q in lines:
        if (abs(p[other]-q[other]) <= tol and max(abs(t[other]-a[other]) for t in (p, q)) <= tol
                and abs(p[axis]-q[axis]) > tol):
            spans.append(sorted((p[axis], q[axis])))
    end = lo
    for start, stop in sorted(spans):
        if start > end+tol:
            break
        end = max(end, stop)
        if end >= hi-tol:
            return True
    return False


def _channel_ink(region, bounds, target):
    """Sample dark ink after compositing, ignoring antialias fringes and end joins."""
    left, bottom, right, top = bounds

    def pixel(point):
        x, y = point
        return (x-left) * region.width / (right-left), (top-y) * region.height / (top-bottom)

    a, b = map(pixel, target["points"])
    axis = int(abs(a[1] - b[1]) > abs(a[0] - b[0]))
    lo, hi = sorted((a[axis], b[axis]))
    center = int(a[1-axis])
    trim = min(5, (hi-lo) / 4)
    start, stop = math.floor(lo + trim), math.ceil(hi - trim)
    pixels = region.load()
    hits = 0
    for i in range(start, stop):
        for j in range(center-2, center+3):
            x, y = (j, i) if axis else (i, j)
            if 0 <= x < region.width and 0 <= y < region.height and pixels[x, y] < 160:
                hits += 1
                break
    return hits / max(1, stop-start)


def _printed_channels(page, views):
    checks, walls, gaps = [], [], []
    for view in views or ():
        if not view.get("channel_rims") and not view.get("channel_walls"):
            continue
        x, y = view["origin_on_sheet"]
        w, h = view["size_mm"]
        bounds = (x-w/2-1, y-h/2-1, x+w/2+1, y+h/2+1)
        lines = list(_drawing_lines(page, bounds, crossing=True))
        for target in view.get("channel_rims", ()):
            checks.append(dict(view=view["type"], **_channel_rim_check(lines, (x, y), target)))
        if not view.get("channel_walls"):
            continue
        targets = [*view["channel_walls"], *view.get("channel_clearances", ())]
        xs, ys = zip(*(point for t in targets for point in t["points"]), strict=True)
        region_bounds = min(xs)-1, min(ys)-1, max(xs)+1, max(ys)+1
        region = _render_print_region(page, region_bounds)
        if region is None:
            raise ValueError("cannot verify printed section walls")
        with closing(region):
            _check_channel_section(view, lines, region, region_bounds, walls, gaps)
    return checks, walls, gaps


def _check_channel_section(view, lines, region, bounds, walls, gaps):
    for target in view["channel_walls"]:
        if not _channel_wall_covered(lines, target):
            raise ValueError(f"section {target['section']} {target['group']}[{target['instance']}] "
                             f"missing wall {target['side']} at {target['points']}")
        ink = _channel_ink(region, bounds, target)
        if ink < .85:
            raise ValueError(f"section {target['section']} {target['group']}[{target['instance']}] "
                             f"invisible wall {target['side']} at {target['points']}")
        walls.append(dict(view=view["type"], **target, ink_fraction=round(ink, 3)))
    for target in view.get("channel_clearances", ()):
        # Check the half nearest the shoulder. A spurious pilot wall may
        # stop before reaching the milled floor, or meet a true channel edge.
        a, b = target["points"]
        sample = dict(target, points=[a, [(x+y)/2 for x, y in zip(a, b, strict=True)]])
        covered = _channel_wall_covered(lines, sample)
        ink = _channel_ink(region, bounds, sample)
        if covered and ink >= .85:
            raise ValueError(f"section {target['section']} {target['group']}[{target['instance']}] "
                             f"pilot extends into counterbore at {target['points']}")
        gaps.append(dict(view=view["type"], **sample, covered=covered, ink_fraction=round(ink, 3)))


def _check_section_digits(page, views):
    """Catch a printed cutting-plane letter superimposed on a perpendicular number.

    This is a rejection witness for selectable glyphs only. A vector-only page
    or the absence of a collision here does not establish full legibility.
    """
    labels = {label[0] for view in views or () if (label := view.get("label"))
              and re.fullmatch(r"([A-Z])-\1", label)}
    if not labels:
        return
    import pypdfium2.raw as raw

    letters, digits = [], []
    with closing(page.get_textpage()) as text:
        for i in range(text.count_chars()):
            code = raw.FPDFText_GetUnicode(text.raw, i)
            if code > 127:
                continue
            char = chr(code)
            if char not in labels and not char.isdigit():
                continue
            if hasattr(raw, "FPDFText_GetTextObject"):
                obj = raw.FPDFText_GetTextObject(text.raw, i)
                if obj and raw.FPDFTextObj_GetTextRenderMode(obj) in (3, 7):
                    continue  # Invisible text and clipping-only outlines.
            angle = raw.FPDFText_GetCharAngle(text.raw, i)
            if angle < 0:
                continue
            box = tuple(x * MM_PER_POINT for x in text.get_charbox(i))
            (letters if char in labels else digits).append((char, angle, box))
    for view in views:
        if cut := view.get("counterbore_cut"):
            _check_counterbore_cut_letters(page, cut, letters)
    for label, angle, (x, y, right, top) in letters:
        for digit, other, (l, b, r, t) in digits:
            if abs(math.cos(angle - other)) > .01:
                continue
            # Tight glyph boxes. Ignore mere contact and small font overhangs.
            dx, dy = min(right, r) - max(x, l), min(top, t) - max(y, b)
            if min(dx, dy) > .2 and dx * dy > .4 * min((right - x) * (top - y), (r - l) * (t - b)):
                raise ValueError(f"printed section letter {label} overlaps digit {digit} near ({x:.2f}, {y:.2f}) mm")


def _check_counterbore_cut_letters(page, cut, letters):
    """A horizontal ordinate chain can run through a cutting-plane label."""
    for x, y in cut["ends"]:
        boxes = [box for label, _, box in letters if label == cut["label"]
                 and 0 < x - (box[0] + box[2]) / 2 < 15 and abs(y - (box[1] + box[3]) / 2) < 3]
        if len(boxes) != 1:
            raise ValueError(f"cannot locate unique section letter {cut['label']} near ({x:.2f}, {y:.2f}) mm")
        left, bottom, right, top = boxes[0]
        for (a, b), (c, d) in _drawing_lines(page, boxes[0], crossing=True):
            if (abs(b - d) < .05 and min(a, c) < left - .5 and max(a, c) > right + .5
                    and bottom + .1 < (b + d) / 2 < top - .1):
                raise ValueError(f"horizontal line crosses section letter {cut['label']} near ({x:.2f}, {y:.2f}) mm")


def inspect_drawing_pdf(path: Path, expected_size_mm: tuple[float, float], preview: Path | None = None, *,
                        expected_views: list[dict] | None = None, reference_preview: Path | None = None,
                        change_view: dict | None = None) -> dict:
    """Render a drawing and verify the planned printed views and optional revision change."""
    import pypdfium2 as pdfium

    if change_view is not None and reference_preview is None:
        raise ValueError("Checking a changed view requires the original drawing preview")
    try:
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document:
            if len(document) != 1:
                raise ValueError(f"Expected one drawing page in {path}, found {len(document)}")
            with closing(document[0]) as page:
                actual, image = _render_sheet(page, path, expected_size_mm, "")
                _check_section_digits(page, expected_views)
                clearance = _inspect_printed_clearance(page, expected_views)
                channel_checks, wall_checks, gap_checks = _printed_channels(page, expected_views)
    except pdfium.PdfiumError as exc:
        raise ValueError(f"Cannot open or render drawing PDF {path}: {exc}") from exc

    width, height = image.size
    marks = _ink(image)
    bounds = marks.getbbox()
    if bounds is None:
        raise ValueError(f"Drawing PDF is blank: {path}")

    # Exclude the sheet frame and bottom title block. Require marks in the view area.
    body = marks.crop((round(width * 0.08), round(height * 0.08), round(width * 0.92), round(height * 0.65)))
    body_bounds = body.getbbox()
    pixels = body.histogram()[255]
    minimum = max(12, round(width * height * 0.00003))
    if expected_views is None and (body_bounds is None or pixels < minimum or pixels >= body.width * body.height * 0.8
                                   or (body_bounds[2] - body_bounds[0]) * actual[0] / width < 2
                                   or (body_bounds[3] - body_bounds[1]) * actual[1] / height < 2):
        raise ValueError(f"Drawing PDF has no visible drawing content in the view area: {path}")
    previous = None
    if reference_preview is not None:
        if expected_views is None and change_view is None:
            raise ValueError("Checking a revised drawing requires the original planned views")
        from PIL import Image

        try:
            with Image.open(reference_preview) as reference:
                previous = _ink(reference).resize(marks.size, Image.Resampling.NEAREST)
        except OSError as exc:
            raise ValueError(f"Cannot read the released drawing preview {reference_preview}: {exc}") from exc
    if preview is not None:
        preview.parent.mkdir(parents=True, exist_ok=True)
        image.save(preview, format="PNG")
    evidence = {
        "page_count": 1,
        "size_mm": [round(value, 3) for value in actual],
        "body_ink_pixels": pixels,
        "ink_bounds_mm_from_top_left": [
            round(bounds[0] * actual[0] / width, 2), round(bounds[1] * actual[1] / height, 2),
            round(bounds[2] * actual[0] / width, 2), round(bounds[3] * actual[1] / height, 2),
        ],
    }
    evidence.update(clearance)
    if gap_checks:
        evidence["channel_clearance_checks"] = gap_checks
    if wall_checks:
        evidence["channel_wall_checks"] = wall_checks
    if channel_checks:
        evidence["channel_rim_checks"] = channel_checks
    if expected_views is not None:
        if not expected_views:
            raise ValueError(f"Drawing plan contains no printable views for {path}")
        try:
            evidence["printed_views"] = []
            for view in expected_views:
                tube, iso = view.get("broken_tube"), view.get("tube_isometric")
                if tube is None and iso is None:
                    measured = _view_marks(marks, view, expected_size_mm, path=path)
                else:
                    center, size = _view_region(view, expected_size_mm)
                    if view_paper_overflow(view_paper_bounds(center, size), expected_size_mm):
                        raise ValueError(f"Planned tube view {view['type']!r} extends outside the paper")
                    if iso is not None:
                        measured = inspect_tube_isometric_print(path, center, size, **iso)
                    else:
                        evidence["broken_tube_print"] = inspect_broken_tube_print(path, center, size, **tube)
                        measured = {"view": view["type"], "origin_on_sheet_mm": list(center), "planned_size_mm": list(size)}
                evidence["printed_views"].append(measured)
        except ValueError as exc:
            raise ValueError(f"{exc} in {path}") from exc
    if previous is not None and change_view is not None:
        change = _view_change(previous, marks, change_view, expected_size_mm)
        if not change["changed"]:
            raise ValueError(f"No visible change within native view {change_view['type']!r} in {path}")
        evidence["changed_view"] = {"view": change_view["type"], **change}
    elif previous is not None:
        for result, view in zip(evidence["printed_views"], expected_views, strict=True):
            result.update(_view_change(previous, marks, view, expected_size_mm))
        if not any(result["changed"] for result in evidence["printed_views"]):
            raise ValueError(f"No visible change within planned drawing views in {path} after the native edit")
    return evidence
