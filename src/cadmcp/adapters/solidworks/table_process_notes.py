"""Use printable machining terms in SolidWorks general-table cells."""
from contextlib import closing

from ...pdf_delivery import (
    _PDFIUM_LOCK, _compact_text, _contained_print_text, _drawing_lines,
    _label_line_review, _label_rim_review, _plan_label_moves,
)

# General tables do not share the graphics symbols of leader annotations.
# The GB drawing template can lose an entire cell in PDF if it contains ↧.
_PROCESS_TERMS = str.maketrans({"⌴": "柱形沉孔", "⌵": "锥形沉孔", "↧": "深"})


def size_text(size: str) -> str:
    return size.translate(_PROCESS_TERMS)


def _view_tag_print(runs, tags, table):
    """Check visible ink near SW sheet insertion points, independently of table text."""
    left, bottom, right, top = table
    positions = {t["text"]: t["at"] for t in tags}
    xs, ys = zip(*positions.values())
    xmin, xmax = min(xs)-5, max(xs)+5
    ymin, ymax = min(ys)-7, max(ys)+5
    matches = {text: [] for text in positions}
    for bounds, text in runs:
        x0, y0, x1, y1 = bounds
        if x0 < right and x1 > left and y0 < top and y1 > bottom:
            continue
        label = " ".join((text or "").split())
        if label in matches and xmin <= x0 <= xmax and ymin <= y1 <= ymax:
            matches[label].append(bounds)
    failed, verified = {}, {}
    for label, (x, y) in positions.items():
        candidates = matches[label]
        if len(candidates) != 1:
            failed[label] = "duplicate" if candidates else "missing"
            continue
        x0, y0, x1, y1 = candidates[0]
        # SW inserts a note at its top left. Visible glyphs begin inside that
        # box. These are sheet-space screening limits, not machining tolerances.
        if not (-.2 <= x0-x <= 1 and 0 <= y-y1 <= 2 and 1 <= y1-y0 <= 6):
            failed[label] = "position"
            continue
        verified[label] = [x0, y0, x1, y1]
    return dict(verified=len(verified), bounds_mm=verified, failures=failed)


def check_print(path, rows, box, widths, *, view_tags=None):
    """Verify tag, both coordinates and machining specification in their printed columns."""
    import pypdfium2 as pdfium

    left, bottom, right, top = box
    # SolidWorks adjusts row heights to the template font. The table is
    # anchored at its bottom left and can grow past the planned header.
    region = (left, bottom, right, top + len(rows))
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document, closing(document[0]) as page:
        if view_tags is not None:
            if (len(view_tags) != len(rows)+1 or {t["text"] for t in view_tags} != {"X0 Y0", *(r[0] for r in rows)}):
                raise ValueError("hole table rows and planned view tags disagree")
        runs = list(_contained_print_text(page, region))
        if not any(value for _, value in runs):
            # A missing table on an otherwise readable sheet must fail.
            with closing(page.get_textpage()) as text:
                if not text.get_text_bounded().strip():
                    return {"status": "unmeasured", "verified": 0}
        return _check_cells(page, runs, rows, box, widths, view_tags)


def _check_cells(page, runs, rows, box, widths, view_tags):
    left, bottom, right, top = box
    # Compare coordinates as printed, including decimal points and signs. Never
    # combine two separate number runs into a plausible new coordinate.
    edges = [left, left+widths[0], left+sum(widths[:2]), left+sum(widths[:3]), right]
    labels, cells = {}, []
    for (x0, y0, x1, y1), value in runs:
        y = (y0+y1)/2
        column = next((i for i in range(4) if edges[i] <= x0 and x1 <= edges[i+1]), None)
        if column == 0 and value:
            labels.setdefault(_compact_text(value), []).append(y)
        cells.append((x0, y, column, value))
    cells.sort(key=lambda item: item[0])
    # The headings determine which coordinate is X and which is Y. A column
    # swap is wrong even for a diagonal pattern with identical coordinates.
    ordinates = [y for tag, *_ in rows for y in labels.get(tag, [])]
    if ordinates:
        top_row = max(ordinates)
        heads = [(y, col, value) for _, y, col, value in cells
                 if col in (1, 2) and y > top_row+1.5 and value in ("X", "Y")]
        if (len(heads) != 2 or [(col, value) for _, col, value in heads] != [(1, "X"), (2, "Y")]
                or abs(heads[0][0]-heads[1][0]) >= 1.5):
            return {"status": "mismatch", "verified": 0, "failed_tags": [r[0] for r in rows],
                    "failed_fields": {"header": ["X", "Y"]}}
    # The same line must not be used for two different tags.
    failures = []
    details = {}
    for tag, x, y, size in rows:
        lines = labels.get(tag, [])
        if len(lines) != 1:
            failures.append(tag)
            continue
        line, = lines
        # Allow the baseline variation of CJK and Latin text but never
        # borrow text from another row (5 mm minimum row pitch).
        runs_on_line = [(col, text) for _, ordinate, col, text in cells if abs(ordinate-line) < 1.5]
        columns = [[text for col, text in runs_on_line if col == i] for i in range(4)]
        bad = []
        if len(columns[0]) != 1 or any(col is None or not text for col, text in runs_on_line):
            bad.append("row")
        for index, expected, field in ((1, x, "X"), (2, y, "Y")):
            if columns[index] != [str(expected).strip()]:
                bad.append(field)
        if _compact_text("".join(text or "" for text in columns[3])) != _compact_text(size):
            bad.append("size")
        if bad:
            failures.append(tag)
            details[tag] = bad
    result = {"status": "mismatch" if failures else "verified", "verified": len(rows) - len(failures),
              "failed_tags": failures}
    if details:
        result["failed_fields"] = details
    if view_tags is not None and not failures:
        # The search area above the table includes extra height for font
        # variations and can overlap the view. Exclude only the printed table.
        actual_top = max(y for y, _, _ in heads)+3
        xs, ys = zip(*(t["at"] for t in view_tags))
        view_region = (min(xs)-6, min(ys)-14, max(xs)+30, max(ys)+6)
        view_runs = list(_contained_print_text(page, view_region))
        view_lines = list(_drawing_lines(page, (min(xs)-20, min(ys)-25, max(xs)+42, max(ys)+20),
                                         crossing=True))
        view = _view_tag_print(view_runs, view_tags, (left, bottom, right, actual_top))
        if not view["failures"]:
            view["rim_review"] = _label_rim_review(view_tags, view["bounds_mm"])
            review = view["line_review"] = _label_line_review(view_lines, view["bounds_mm"])
            rims = view["rim_review"]
            hits = set(review["hits"]).union(rims["hits"])
            skipped = sorted(set(review["skipped"]).union(rims["skipped"]))
            moves = _plan_label_moves(
                view_tags, view["bounds_mm"], hits, view_lines,
                [*(b for b, _ in view_runs), (left, bottom, right, actual_top)], page)
            view["placement_review"] = dict(
                status="review" if hits else "unmeasured" if skipped else review["status"],
                hits=sorted(hits), skipped=skipped, proposed_moves=moves, unresolved=sorted(hits - moves.keys()))
            review["proposed_moves"] = {k: v for k, v in moves.items() if k in review["hits"]}
            review["unresolved"] = sorted(review["hits"].keys() - moves.keys())
        result["view_tags"] = view
        if view["failures"]:
            result.update(status="mismatch", failed_tags=list(view["failures"]),
                          failed_fields={key: ["view_tag"] for key in view["failures"]})
    return result
