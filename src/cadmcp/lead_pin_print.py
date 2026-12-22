"""Conservative check of a searchable A3 lead-pin review print, without a CAD host."""
from contextlib import closing
from ctypes import c_void_p, cast
import hashlib
import json
import math
from pathlib import Path
import re

from .hole_frame import _glyphs
from .pdf_delivery import (MM_PER_POINT, _PDFIUM_LOCK, _design_label, _drawing_lines,
                           _inspect_title_block_cell, _visible_pdf_text)


def _require(valid, reason):
    if not valid:
        raise ValueError(f"lead pin PDF: {reason}")


def _expected(native):
    from .adapters.solidworks.compile import compile_model_drawing
    from .detailing import plan_part_drawing
    from .ir import DrawingSpec, PartSpec
    from .ir.resolve import resolve_part
    from .lead_pin_native import compile_lead_pin

    part = native["part"]
    p = part["parameters"]
    rebuilt = compile_lead_pin(length_mm=p["Length"], diameter_mm=p["Diameter"], shoulder_span_mm=p["Span"],
                               groove_mm=p["Groove"], root_diameter_mm=p["Root"], lead_mm=p["Lead"],
                               tip_diameter_mm=p["Tip"], part_no=part["part_no"], material=part["material"],
                               material_density_kg_m3=part.get("material_density_kg_m3"))
    _require(json.loads(json.dumps(rebuilt, allow_nan=False)) == json.loads(json.dumps(native, allow_nan=False)),
             "changed compilation receipt")
    resolved = resolve_part(PartSpec.model_validate(part))
    spec = DrawingSpec.model_validate(native["drawing"])
    plan = plan_part_drawing(spec, resolved, frame_left_mm=25.)
    plan.name = spec.name
    ops = compile_model_drawing(plan, Path(resolved.name+".SLDPRT"), resolved, {}, "cut")
    note, = (o.args for o in ops if o.op == "note")
    return note, [o.args for o in ops if o.op == "shaft_dimension"]


def _text(value):
    return "".join(value.split()).translate(str.maketrans({"Ø": "Φ", "φ": "Φ", "⌀": "Φ", "（": "(", "）": ")"}))


def _nominal(value):
    # op_shaft_dimension leaves decimal display precision to the drawing
    # template. Retain every significant digit, symbol and reference bracket.
    value = _text(value)
    return re.sub(r"^([Φ(]?[0-9]+)(\.[0-9]+)(\)?)$",
                  lambda m: m[1]+m[2].rstrip("0").rstrip(".")+m[3], value)


def _groups(page):
    """Order split runs along their actual baseline, keeping the two grooves distinct."""
    import pypdfium2.raw as raw

    objects = {}
    for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT]):
        m = obj.get_matrix()
        if not _visible_pdf_text(obj) or m.a*m.d <= m.b*m.c:
            continue
        angle = math.atan2(m.b, m.a)
        axis = round(angle/(math.pi/2))
        if axis not in (0, -1, 1) or abs(angle-axis*math.pi/2) > .02:
            continue
        baseline = (m.f if not axis else m.e)*MM_PER_POINT
        objects[cast(obj.raw, c_void_p).value] = axis, baseline, obj
    lines = []
    for char, box, key in _glyphs(page, (0, 0)):
        if key not in objects:
            continue
        axis, at, obj = objects[key]
        line = next((line for a, b, line in lines if a == axis and abs(b-at) <= .35), None)
        if line is None:
            line = []
            lines.append((axis, at, line))
        left, bottom, right, top = box
        start, end = (left, right) if axis == 0 else (bottom, top) if axis > 0 else (-top, -bottom)
        line.append((start, end, char, box, obj))
    groups = []
    for axis, _, line in lines:
        row = []
        for item in sorted(line, key=lambda item: item[0]):
            if not row or item[0]-row[-1][1] > 2.1:
                row = []
                groups.append((axis, row))
            row.append(item)
    for axis, row in groups:
        l, b, r, t = zip(*(item[3] for item in row))
        yield dict(text="".join(item[2] for item in row), bounds_mm=[min(l), min(b), max(r), max(t)],
                   axis=axis, glyphs=row)


def _visible(page, group):
    from .adapters.solidworks.pitch_print import _visible_mark

    _require(all(_visible_mark(page, obj, box) for _, _, _, box, obj in group["glyphs"]),
             f"obscured text {group['text']!r}")
    return {key: group[key] for key in ("text", "bounds_mm", "axis")}


def _title(page, groups, part_no):
    lines = list(_drawing_lines(page, (210, 0, 420, 70), crossing=True))

    def cells(value):
        hits = []
        for g in groups:
            left, bottom, right, top = g["bounds_mm"]
            if g["axis"] or left < 210 or top > 70 or g["text"] != value:
                continue
            x, y = (left+right)/2, (bottom+top)/2
            xs = [u for (u, v), (w, z) in lines if abs(u-w) < .08 and min(v, z) < y < max(v, z)]
            ys = [v for (u, v), (w, z) in lines if abs(v-z) < .08 and min(u, w) < x < max(u, w)]
            bounds = [max((u for u in xs if u < x), default=x), max((v for v in ys if v < y), default=y),
                      min((u for u in xs if u > x), default=x), min((v for v in ys if v > y), default=y)]
            item = dict(page=1, text=value, bounds_mm=bounds)
            if (bounds[0] < left and bounds[1] < bottom and bounds[2] > right and bounds[3] > top
                    and _inspect_title_block_cell(page, item)["status"] == "verified"):
                hits.append((_visible(page, g), item))
        return hits

    numbers = cells(part_no)
    _require(len(numbers) == 1, f"missing or ambiguous ruled title cell for {part_no!r}")
    number, number_cell = numbers[0]
    # Both DrawnBy and DesignedBy are populated. Only the adjoining
    # ruled caption can identify a design signature in the PDF.
    designers = [(sig, caption) for sig, cell in cells("AI") if (caption := _design_label(page, cell))]
    _require(len(designers) == 1, "expected exactly one labelled AI design cell")
    signature, label = designers[0]
    l, b, r, t = label["bounds_mm"]
    captions = [g for g in groups if not g["axis"] and l <= g["bounds_mm"][0] < g["bounds_mm"][2] <= r
                and b <= g["bounds_mm"][1] < g["bounds_mm"][3] <= t]
    _require(len(captions) == 1 and captions[0]["text"] == _text(label["label"]), "ambiguous design label")
    _visible(page, captions[0])
    return dict(number=number, number_cell_mm=number_cell["bounds_mm"], signature=signature, caption=label)


def _inspect(page, part_no, note, dims):
    _require(not page.get_rotation() and math.dist([v*MM_PER_POINT for v in page.get_bbox()],
                                                   [0, 0, 420, 297]) <= .5, "expected landscape A3 at origin")
    groups = list(_groups(page))
    title = _title(page, groups, part_no)
    x, y = note["at"]
    lines = sorted([g for g in groups if not g["axis"] and abs(g["bounds_mm"][0]-x) <= 3
                    and 63 < g["bounds_mm"][1] < y+2], key=lambda g: -g["bounds_mm"][1])
    expected = note["text"].splitlines()
    _require([_text(g["text"]) for g in lines] == [_text(s) for s in expected]
             and abs(lines[0]["bounds_mm"][3]-y) <= 5
             and all(a["bounds_mm"][1] > b["bounds_mm"][3] for a, b in zip(lines, lines[1:])),
             "missing or changed technical notes or taper values")
    notes = [_visible(page, g) for g in lines]
    checks, used = [], set()
    for dim in dims:
        px, py = dim["pos"]
        # These are planned insertion points, not saved DisplayData. Limit
        # recognition to isolated nominal text near each planned dimension.
        candidates = []
        for index, g in enumerate(groups):
            l, b, r, t = g["bounds_mm"]
            if (abs((l+r)/2-px) <= 6 and abs((b+t)/2-py) <= 6
                    and bool(g["axis"]) == (dim["orient"] == "v")):
                candidates.append((index, g))
        _require(len(candidates) == 1, f"missing or ambiguous dimension {dim['ref']}")
        index, g = candidates[0]
        _require(index not in used and _nominal(g["text"]) == _nominal(dim["text"]), f"wrong dimension {dim['ref']}")
        used.add(index)
        checks.append(dict(ref=dim["ref"], planned_position_mm=[px, py], **_visible(page, g)))
    return title, notes, checks


def verify_lead_pin_print(pdf: bytes, native: dict) -> dict:
    """Check the visible print against the offline plan. Reject unsupported layouts."""
    import pypdfium2 as pdfium

    _require(isinstance(pdf, bytes) and pdf.startswith(b"%PDF-"), "expected PDF bytes")
    try:
        note, dims = _expected(native)
        part_no = native["part"]["part_no"]
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(pdf)) as doc:
            _require(len(doc) == 1, "expected one page")
            with closing(doc[0]) as page:
                title, notes, checks = _inspect(page, part_no, note, dims)
    except (KeyError, TypeError, pdfium.PdfiumError) as exc:
        raise ValueError("unreadable lead pin PDF or compilation receipt") from exc
    return dict(passed=True, sha256=hashlib.sha256(pdf).hexdigest(), pages=1, part_no=part_no,
                designer="AI", title=title, notes=notes, dimension_checks=checks,
                pending=["native_reference_and_associativity", "printed_geometry_and_witness_lines",
                         "dimension_clearance"], native_executed=False, production_release=False)
