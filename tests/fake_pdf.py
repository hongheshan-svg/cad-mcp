"""A small, printable test artifact for the fake native CAD exporters."""
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageDraw

from cadmcp.pdf_delivery import MM_PER_POINT


@lru_cache(maxsize=16)
def drawing_pdf_bytes(sheet_size=(420, 297), *, blank=False, title="Fixture drawing"):
    return drawing_pdf_pages((sheet_size, blank), title=title)


def drawing_pdf_pages(*sheets, title="Fixture drawing"):
    pages = [_drawing_page(*sheet) for sheet in sheets]
    target = BytesIO()
    pages[0].save(target, format="PDF", resolution=72, title=title, save_all=True, append_images=pages[1:])
    return target.getvalue()


def drawing_pdf_views(sheet_size, views, *, omit=None, notes=()):
    page = _drawing_page(sheet_size, True)
    draw = ImageDraw.Draw(page)
    for (x, y), text in notes:
        draw.multiline_text((x / MM_PER_POINT, (sheet_size[1] - y) / MM_PER_POINT), text, fill="black")
    for view in views:
        if view["type"] == omit:
            continue
        x, y = view["origin_on_sheet"]
        w, h = view["size_mm"]
        top = sheet_size[1] - y
        box = [round(value / MM_PER_POINT) for value in (x - w / 2, top - h / 2, x + w / 2, top + h / 2)]
        draw.rectangle(box, outline="black", width=2)
    target = BytesIO()
    page.save(target, format="PDF", resolution=72)
    return target.getvalue()


def part_pdf_views(sheet, views, notes, designer=None):
    from contextlib import closing

    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    content = drawing_pdf_views(sheet, views, notes=notes)
    pitches = [n for view in views for n in view.get("pitch_notes", ())]
    if not pitches and not designer:
        return content
    with closing(pdfium.PdfDocument(content)) as doc, closing(doc[0]) as page:
        if designer:
            for (l, b, r, t), value in [((15, 10, 35, 17), "Design"), (designer["bounds_mm"], designer["text"])]:
                points = [(l, b), (r, b), (r, t), (l, t), (l, b)]
                for start, end in zip(points, points[1:]):
                    obj = raw.FPDFPageObj_CreateNewPath(*(v / MM_PER_POINT for v in start))
                    assert raw.FPDFPath_LineTo(obj, *(v / MM_PER_POINT for v in end))
                    assert raw.FPDFPath_SetDrawMode(obj, raw.FPDF_FILLMODE_NONE, True)
                    raw.FPDFPage_InsertObject(page.raw, obj)
                add_pdf_balloon_text(page, value, ((l+r)/2, (b+t)/2))
        for note in pitches:
            x, y = (pos / MM_PER_POINT for pos in note["center_mm"])
            obj = add_pdf_balloon_text(page, note["text"], note["center_mm"])
            if note["orient"] == "v":
                raw.FPDFPageObj_Transform(obj, 0, 1, -1, 0, x+y, y-x)
        page.gen_content()
        target = BytesIO()
        doc.save(target)
        return target.getvalue()


def add_pdf_balloon_text(page, text, center, *, visible=True):
    import pypdfium2.raw as raw

    font_pt = 8.
    obj = raw.FPDFPageObj_NewTextObj(page.pdf.raw, b"Helvetica", font_pt)
    assert obj
    encoded = (text + "\0").encode("utf-16-le")
    value = (raw.FPDF_WCHAR * (len(encoded) // 2)).from_buffer_copy(encoded)
    assert raw.FPDFText_SetText(obj, value)
    if not visible:
        assert raw.FPDFTextObj_SetTextRenderMode(obj, raw.FPDF_TEXTRENDERMODE_INVISIBLE)
    x, y = (coordinate / MM_PER_POINT for coordinate in center)
    raw.FPDFPageObj_Transform(obj, 1, 0, 0, 1, x - len(text) * font_pt * .28, y - font_pt * .34)
    raw.FPDFPage_InsertObject(page.raw, obj)
    return obj


def draw_bom_pdf(path, *, crossing_to=None, sheet_size=(297, 210), view_outline=None,
                 inner_frame=False, balloon_center=None, balloon_centers=(), balloon_labels=(), table_cells=(), leaders=()):
    from contextlib import closing
    from math import cos, sin, tau

    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    bounds = (160, 40, 285, 135)
    left, bottom, right, top = bounds
    strokes = [
        ((left, bottom), (left, top)),
        ((left, top), (right, top)),
        ((right, top), (right, bottom)),
        ((right, bottom), (left, bottom)),
        ((left, 60), (right, 60)),
        ((110, 52), (crossing_to if crossing_to is not None else 155, 52)),
    ]
    strokes.extend(leaders)
    if view_outline:
        x, y, right, top = view_outline
        corners = [(x, y), (right, y), (right, top), (x, top), (x, y)]
        strokes.extend(zip(corners, corners[1:]))
    if inner_frame:
        right, top = (side - 5 for side in sheet_size)
        corners = [(0, 5), (right, 5), (right, top), (25, top), (25, 5)]
        strokes.extend(zip(corners, corners[1:]))
    if balloon_center is not None:
        balloon_centers = (balloon_center, *balloon_centers)
    for center_x, center_y in balloon_centers:
        points = [(center_x + 2.5 * cos(i * tau / 32), center_y + 2.5 * sin(i * tau / 32)) for i in range(32)]
        strokes.extend(zip(points, [*points[1:], points[0]], strict=True))
    for (left, bottom, right, top), _ in table_cells:
        corners = [(left, bottom), (right, bottom), (right, top), (left, top), (left, bottom)]
        strokes.extend(zip(corners, corners[1:]))
    with pdfium.PdfDocument.new() as document:
        with closing(document.new_page(*(value / MM_PER_POINT for value in sheet_size))) as page:
            for start, end in strokes:
                item = raw.FPDFPageObj_CreateNewPath(*(value / MM_PER_POINT for value in start))
                assert raw.FPDFPath_LineTo(item, *(value / MM_PER_POINT for value in end))
                assert raw.FPDFPath_SetDrawMode(item, raw.FPDF_FILLMODE_NONE, True)
                raw.FPDFPage_InsertObject(page.raw, item)
            for center, label in zip(balloon_centers, balloon_labels):
                if label is not None:
                    add_pdf_balloon_text(page, label, center)
            for (left, bottom, right, top), value in table_cells:
                if value:
                    add_pdf_balloon_text(page, value, ((left + right) / 2, (bottom + top) / 2))
            assert raw.FPDFPage_GenerateContent(page.raw)
        document.save(path)
    return bounds


def _drawing_page(sheet_size, blank, dimension=None):
    width, height = (round(value / MM_PER_POINT) for value in sheet_size)
    page = Image.new("RGB", (width, height), "white")
    if not blank:
        draw = ImageDraw.Draw(page)
        draw.rectangle((width // 4, height // 4, 2 * width // 3, height // 2), outline="black", width=2)
        draw.ellipse((width // 3, height // 3, width // 2, 2 * height // 5), outline="black", width=2)
        if dimension is not None:
            draw.text((width // 3, height // 5), dimension, fill="black")
    return page
