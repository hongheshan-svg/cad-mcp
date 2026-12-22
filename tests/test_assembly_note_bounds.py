"""Assembly note layout boxes can end above the last printed descender."""
from contextlib import closing

import pytest
import pypdfium2 as pdfium
import pypdfium2.raw as raw

from cadmcp.pdf_delivery import MM_PER_POINT, TechnicalNotePrintError, verify_technical_note_print
from fake_pdf import add_pdf_balloon_text


LINES = ["Notes", "1. geometry", "2. geometry", "3. geometry"]


def _print_note(path, fault, lines=LINES):
    with closing(pdfium.PdfDocument.new()) as document, closing(document.new_page(300, 300)) as page:
        for index, text in enumerate(lines):
            last = index == len(lines) - 1
            if last and fault == "missing":
                continue
            if last and fault == "changed":
                text = f"{index}. gaskets"
            if fault == "no_descent" and index in (1, 2):
                text = text.replace("geometry", "bores")
            # Undo the helper's horizontal centering for a common left origin.
            x = 35 + len(text) * 8 * .28 * MM_PER_POINT
            y = 72 - index * 5
            if last and fault == "shift_x":
                x += .2
            if last and fault == "shift_y":
                y -= .1
            if index == 1 and fault == "uneven":
                y += .1
            add_pdf_balloon_text(page, text, (x, y), visible=not (last and fault == "hidden"))
            if last and fault == "duplicate":
                add_pdf_balloon_text(page, text, (x, y))
        if fault == "crossing":
            line = raw.FPDFPageObj_CreateNewPath(32 / MM_PER_POINT, 56 / MM_PER_POINT)
            assert raw.FPDFPath_LineTo(line, 50 / MM_PER_POINT, 56 / MM_PER_POINT)
            assert raw.FPDFPath_SetDrawMode(line, raw.FPDF_FILLMODE_NONE, True)
            raw.FPDFPage_InsertObject(page.raw, line)
        page.gen_content()
        document.save(path)


@pytest.mark.parametrize(("fault", "status"), [
    (None, "verified"),
    ("missing", "different"),
    ("changed", "different"),
    ("shift_x", "unmeasured"),
    ("shift_y", "unmeasured"),
    ("uneven", "unmeasured"),
    ("hidden", "unmeasured"),
    ("duplicate", "unmeasured"),
    ("crossing", "unmeasured"),
    ("no_descent", "unmeasured"),
    ("face_note", "unmeasured"),
])
def test_registered_last_line_requires_printed_ink_and_consistent_origins(tmp_path, fault, status):
    path = tmp_path / "assembly.pdf"
    _print_note(path, fault)
    # Last baseline 56.04 mm, ink bottom 55.45 mm, registration limit 55.47 mm.
    lines = LINES.copy()
    if fault == "no_descent":
        lines[1:3] = ["1. bores", "2. bores"]
    note = {"page": 1, "name": "Note1", "bounds_mm": [34, 55.82, 54, 74], "text": "\r\n".join(lines)}
    if fault == "face_note":
        note["role"] = "face_note"
    result, = verify_technical_note_print(path, [note], review_content=True)
    assert result["status"] == status
    if status == "verified":
        assert result["printed_lines"] == lines
    if status == "different":
        issue, = result["lines"]
        assert issue["line"] == 4
        assert issue["status"] == ("missing" if fault == "missing" else "mismatch")
        with pytest.raises(TechnicalNotePrintError):
            verify_technical_note_print(path, [note])


@pytest.mark.parametrize(("fault", "status"), [
    (None, "verified"), ("shift_y", "unmeasured"), ("crossing", "unmeasured"),
    ("missing", "different"), ("changed", "different"),
])
def test_same_font_descenders_can_differ_without_moving_the_baseline(tmp_path, fault, status):
    path = tmp_path / "descent.pdf"
    lines = ["Notes", "1. tap", "2. tap", "3. geometry"]
    _print_note(path, fault, lines)
    # The p descends 0.559 mm, g descends 0.590 mm. Both cross the
    # registration edge 0.54 mm below the independently fitted last origin.
    note = {"page": 1, "name": "Note1", "bounds_mm": [34, 55.85, 54, 74], "text": "\n".join(lines)}
    result, = verify_technical_note_print(path, [note], review_content=True)
    assert result["status"] == status
    if not fault:
        assert result["printed_lines"] == lines


@pytest.mark.parametrize(("fault", "status"), [
    (None, "verified"), ("changed", "different"), ("missing", "different"),
    ("shift_y", "unmeasured"), ("shift_x", "unmeasured"), ("uneven", "unmeasured"),
    ("hidden", "unmeasured"), ("duplicate", "unmeasured"), ("sequence", "unmeasured"),
    ("crossing", "unmeasured"), ("beyond", "different"),
])
def test_numbered_line_straddling_native_bottom(tmp_path, fault, status):
    lines = [*LINES, "4. geometry"]
    if fault == "sequence":
        lines[2] = "7. geometry"
    path = tmp_path / "long.pdf"
    _print_note(path, fault, lines)
    # Last baseline 51.04. If the whole line is outside even the registration
    # allowance, it must still be reported as missing at the required position.
    note = dict(page=1, name="Long", bounds_mm=[34, 53.6 if fault == "beyond" else 52, 54, 74],
                text="\n".join(lines))
    result, = verify_technical_note_print(path, [note], review_content=True)
    assert result["status"] == status
    if not fault:
        assert result["printed_lines"] == lines
    if status == "different":
        with pytest.raises(TechnicalNotePrintError):
            verify_technical_note_print(path, [note])
