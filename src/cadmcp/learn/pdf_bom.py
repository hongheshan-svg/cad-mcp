"""Read bounded SW file-name BOM cells from one historical PDF page."""
from collections import defaultdict
from contextlib import closing
import hashlib
from pathlib import Path
import re

from ..pdf_delivery import (MM_PER_POINT, _PDFIUM_LOCK, _contained_print_text,
                            _drawing_lines, _printed_cell_border)

_LIMIT = 32 * 1024 * 1024
_TOL = .08  # mm, registration between independently stroked table segments


def _coordinates(values):
    result = []
    for v in sorted(values):
        if not result or v - result[-1] > _TOL:
            result.append(v)
    return result


def _cells(xs, low, high, lines, texts):
    values, uncertain = [], []
    for index, (left, right) in enumerate(zip(xs, xs[1:])):
        rect = left, low, right, high
        if not _printed_cell_border(lines, rect, tolerance=_TOL):
            return
        parts = []
        for (x0, y0, x1, y1), s in texts:
            if x1 <= left or x0 >= right or y1 <= low or y0 >= high:
                continue
            # Keep the raw runs in one cell only. Flag BOTH sides of a crossed rule.
            inside = left <= (x0+x1)/2 < right and low <= (y0+y1)/2 < high
            if inside and s:
                parts.append((-y1, x0, s))
            if inside:
                ambiguous = not s or x0 < left-_TOL or x1 > right+_TOL or y0 < low-_TOL or y1 > high+_TOL
            else:
                ambiguous = min(x1, right)-max(x0, left) > _TOL and min(y1, high)-max(y0, low) > _TOL
            if ambiguous and index not in uncertain:
                uncertain.append(index)
        values.append([s for _, _, s in sorted(parts)])
    return values, uncertain


def _table(x, y, lines, texts):
    ys = _coordinates(a[1] for a, b in lines if abs(a[1]-b[1]) < .02 and min(a[0], b[0]) < x < max(a[0], b[0]))
    xs = _coordinates(a[0] for a, b in lines if abs(a[0]-b[0]) < .02 and min(a[1], b[1]) < y < max(a[1], b[1]))
    i = sum(v < x for v in xs)
    j = sum(v < y for v in ys)
    if not i or not j or j >= len(ys) or len(xs)-i < 5:
        return
    xs = xs[i-1:i+5]
    lines = [(a, b) for a, b in lines if max(a[0], b[0]) >= xs[0]-_TOL and min(a[0], b[0]) <= xs[-1]+_TOL
             and (abs(a[0]-b[0]) < .02 or abs(a[1]-b[1]) < .02)]
    header = _cells(xs, ys[j-1], ys[j], lines, texts)
    if not header or header[1] or ["".join(s).replace(" ", "") for s in header[0]] != [
            "序号", "SW-文件名称(FileName)", "材料", "数量", "备注"]:
        return
    rows = []
    issues = []
    numbers = defaultdict(list)
    for k in range(j, min(len(ys)-1, j+256)):
        low, high = ys[k:k+2]
        # Stop at the top of the grid, before the sheet frame.
        if not any(abs(a[0]-xs[1]) < _TOL and min(a[1], b[1]) <= low+_TOL
                   and max(a[1], b[1]) > low+_TOL and abs(a[0]-b[0]) < .02 for a, b in lines):
            break
        cells = _cells(xs, low, high, lines, texts)
        if not cells:
            issues.append("unresolved_next_interval")
            break
        (item, label, material, qty, note), uncertain = cells
        flags = []
        if uncertain:
            flags.append("text_crosses_border")
        if 0 in uncertain or len(item) != 1 or not re.fullmatch("[1-9][0-9]{0,5}", item[0]):
            issues.append("unresolved_item")
            break
        quantity = None
        if 3 not in uncertain and len(qty) == 1 and re.fullmatch("[1-9][0-9]{0,6}", qty[0]):
            quantity = int(qty[0])
        else:
            flags.append("unresolved_quantity")
        if not label or 1 in uncertain:
            flags.append("unresolved_filename")
        token = label[0].split()[0] if label and label[0].strip() and 1 not in uncertain else ""
        number = token if re.fullmatch(r"(?=.*[0-9])[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)+", token) else None
        if number:
            numbers[number.casefold()].append(int(item[0]))
        rows.append(dict(item=int(item[0]), filename_runs=label, number_candidate=number,
                         material_runs=material, quantity=quantity, quantity_runs=qty, note_runs=note,
                         uncertain_columns=uncertain, issues=flags, bounds_mm=[xs[0], low, xs[-1], high]))
    if any(row["issues"] for row in rows):
        issues.append("review_cells")
    if len(rows) == 256:
        issues.append("row_limit")
    if [r["item"] for r in rows] != list(range(1, len(rows)+1)):
        issues.append("unexpected_item_sequence")
    repeated = [dict(number=key, items=ids) for key, ids in numbers.items() if len(ids) > 1]
    if repeated:
        issues.append("repeated_filename_number")
    return dict(column_edges_mm=xs, header_bounds_mm=[xs[0], ys[j-1], xs[-1], ys[j]],
                rows=rows, repeated=repeated, issues=issues)


def inspect_grid(lines, texts):
    anchors = [((a+c)/2, (b+d)/2) for (a, b, c, d), s in texts if s == "序号"]
    if len(anchors) > 8:
        raise ValueError("too many possible BOM headers")
    tables = [t for x, y in anchors if (t := _table(x, y, lines, texts))]
    if len(tables) != 1 or not tables[0]["rows"]:
        raise ValueError("expected one bordered SW file-name BOM with readable rows above the header")
    return tables[0]


def inspect_pdf_bom(path: Path, expected_sha256: str, page_number: int):
    import pypdfium2 as pdfium

    if page_number < 1 or not re.fullmatch("[0-9a-fA-F]{64}", expected_sha256):
        raise ValueError("expected a positive page number and SHA-256")
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError("PDF exceeds 32 MiB")
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected_sha256.lower():
        raise ValueError("PDF digest differs from reviewed source")
    try:
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(data)) as doc:
            if page_number > len(doc):
                raise ValueError("page exceeds document length")
            with closing(doc[page_number-1]) as page:
                rect = (0, 0, *(v * MM_PER_POINT for v in page.get_size()))
                texts = list(_contained_print_text(page, rect))
                lines = list(_drawing_lines(page, rect, crossing=True))
    except pdfium.PdfiumError as exc:
        raise ValueError("cannot read PDF") from exc
    return dict(pdf_sha256=digest, page=page_number, status="hold", complete_verified=False,
                identity_verified=False, production_release=False, **inspect_grid(lines, texts))


def compare_occurrences(report, corpus: Path, assembly: str, *, trace_subassemblies=False):
    """Compare exact direct component filenames. Do not infer active configurations."""
    from pathlib import PureWindowsPath

    from .part_dependencies import read_related
    from .records import drawing_path_key

    if not (Path(assembly).is_absolute() or PureWindowsPath(assembly).is_absolute()):
        raise ValueError("expected an absolute recorded assembly path")
    if trace_subassemblies:
        from .bom_tree import trace_components

        source = trace_components(report, corpus / "records.jsonl", assembly)
    else:
        key = drawing_path_key(assembly)
        records, _ = read_related(corpus / "records.jsonl", set(), {key})
        source = records.get(key, {})
        if (source.get("source") != "solidworks" or source.get("kind") != "assembly"
                or source.get("status") != "ok" or source.get("errors")
                or source.get("read_level") == "saved_index" or not isinstance(source.get("components"), list)):
            raise ValueError("expected a recorded SolidWorks assembly with component paths")
    by_name = defaultdict(list)
    for component in source["components"]:
        path = component.get("file") if isinstance(component, dict) else None
        if not isinstance(path, str) or not path:
            continue
        file = PureWindowsPath(path)
        if file.suffix.lower() in {".sldprt", ".sldasm"}:
            by_name[" ".join(file.stem.casefold().split())].append(component)
    report["assembly"] = source["abs"]
    report["assembly_binding_verified"] = False
    for row in report["rows"]:
        if "unresolved_filename" in row["issues"]:
            continue
        name = " ".join(" ".join(row["filename_runs"]).casefold().split())
        hits = by_name.get(name, [])
        candidates = {drawing_path_key(c["file"]) for c in hits}
        unknown = sum(type(c.get("suppressed")) is not bool for c in hits)
        active = sum(c.get("suppressed") is False for c in hits)
        count = active if len(candidates) == 1 and not unknown else None
        row["occurrence_review"] = dict(matches=len(hits), paths=len(candidates), unknown_state=unknown,
                                        recorded_active=count, quantity_verified=False)
        if count is not None and row["quantity"] is not None and count != row["quantity"]:
            row["issues"].append("recorded_quantity_difference")
            if "review_cells" not in report["issues"]:
                report["issues"].append("review_cells")
