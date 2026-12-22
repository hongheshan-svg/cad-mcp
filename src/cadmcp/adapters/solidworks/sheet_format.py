"""Apply a configured native sheet format and its drawing-property links."""
from pathlib import Path

from .executor import MM, OpFailed


CJK_PDF_FONT = "宋体"
SIGNATURE_LINKS = {f'$PRP:"{field}"': field for field in ("DrawnBy", "CheckedBy", "Date")}
CELL_INSET = .85 * MM
FIT_TOLERANCE = .05 * MM
IDENTITY_FIELDS = {"代号": "PartNo", "名称": "Description", "设计": "DrawnBy"}
_GB_PAPER_SIZES = range(5)


def set_font(ex, annotation, height=None):
    for index in range(annotation.GetTextFormatCount()):
        fmt = ex._qi(annotation.GetTextFormat(index), "TextFormat")
        # The localized face name makes the native PDF exporter embed SimSun.
        fmt.TypeFaceName = CJK_PDF_FONT
        if height is not None:
            fmt.CharHeight = height
        if not annotation.SetTextFormat(index, False, fmt):
            raise OpFailed("SolidWorks could not set the sheet annotation font")


def apply(ex, path, sheet, width, height, projection, num, den):
    path = Path(path).resolve(strict=True)
    if not ex.model.SetupSheet6(sheet.GetName(), ex.c.swDwgPapersUserDefined, ex.c.swDwgTemplateCustom,
                                num, den, projection == "first_angle", str(path), width*MM, height*MM, "",
                                True, .01, .01, .01, .01, 0, 0):
        raise OpFailed(f"SolidWorks could not load sheet format {path}")
    if path.stem.lower() not in {f"a{n} - gb" for n in _GB_PAPER_SIZES}:
        return False
    fields = {**IDENTITY_FIELDS, "设计日期": "Date",
              "材料": "Material", "表面处理": "SurfaceTreatment", "质量": "Weight", "版本": "Revision", "校核": "CheckedBy",
              "第X张": "SW-Current Sheet", "共X张": "SW-Total Sheets"}
    _bind_gb_notes(ex, fields, style_other=True)
    return True


def embedded_gb(template):
    return isinstance(template, (str, Path)) and Path(template).stem.casefold() in {f"gb_a{n}" for n in _GB_PAPER_SIZES}


def bind_embedded_identity(ex, template, *, review_weight=False, bind_revision=False, model_material=False):
    """Relink the stock drawing template's identity cells when it embeds its format."""
    if not embedded_gb(template):
        return False
    fields = IDENTITY_FIELDS.copy()
    if review_weight:
        fields["质量"] = "Weight"
    if bind_revision:
        fields["版本"] = "Revision"
    if model_material:
        fields["材料"] = "Material"
        return bool(_bind_gb_notes(ex, fields, model_material=True))
    return bool(_bind_gb_notes(ex, fields))


def _bind_gb_notes(ex, fields, *, style_other=False, model_material=False):
    links = {f'$PRPSHEET:"{cn}"': field for cn, field in fields.items()}
    bound = set()
    ex.model.EditTemplate()
    try:
        note = ex.model.GetFirstView().GetFirstNote()
        while note is not None:
            field = links.get(note.PropertyLinkedText)
            # A stock part sheet must still read its referenced model. The
            # compiler writes the grade to the model's Material property.
            source = "$PRPSHEET" if model_material and field == "Material" else "$PRP"
            if field and not note.SetText(f'{source}:"{field}"'):
                raise OpFailed(f"SolidWorks could not link title block field {field}")
            if field:
                bound.add(field)
            if field or style_other and any(ord(c) > 127 for c in note.GetText()):
                annotation = note.GetAnnotation()
                # The short signature, date and weight cells must fit their values at print scale.
                height_mm = {"DrawnBy": 2.4, "Date": 2.2, "CheckedBy": 2.4, "Weight": 2.3,
                             "Description": 3.5, "PartNo": 3.5}.get(field, 2.5)
                set_font(ex, annotation, height_mm * MM)
                if field == "Date":
                    x, y, z = annotation.GetPosition()
                    if not annotation.SetPosition2(x + 2 * MM, y, z):
                        raise OpFailed("SolidWorks could not place the design date inside its title cell")
            note = note.GetNext()
    finally:
        ex.model.EditSheet()
    return bound


def fit_signatures(ex):
    from .table_layout import _sheet_format_lines

    model = ex.model
    sheet = model.GetCurrentSheet()
    vertical = [(x0, y0, y1) for x0, y0, x1, y1 in _sheet_format_lines(ex, sheet)
                if abs(x1 - x0) < FIT_TOLERANCE and y1 - y0 > MM]
    fitted = {}
    model.EditTemplate()
    try:
        note = model.GetFirstView().GetFirstNote()
        while note is not None:
            field = SIGNATURE_LINKS.get(note.PropertyLinkedText)
            if field and (note.GetText() or "").strip():
                annotation = note.GetAnnotation()
                x, y, z = annotation.GetPosition()
                dividers = [line for line, y0, y1 in vertical if y0 < y < y1]
                left = max((line for line in dividers if line < x), default=None)
                right = min((line for line in dividers if line > x), default=None)
                if left is None or right is None or right - left <= 2 * CELL_INSET:
                    raise OpFailed(f"SolidWorks could not measure the GB title-block cell for {field}")
                fitted[field] = _fit_signature(ex, note, annotation, field, left, right)
            note = note.GetNext()
    finally:
        model.EditSheet()
    return fitted


def fit_weight(ex, expected: str) -> dict:
    def printed_height(note):
        bounds = note.GetExtent() or ()
        if len(bounds) != 6 or bounds[4] <= bounds[1]:
            raise OpFailed("SolidWorks could not measure the title-block weight")
        return bounds[4] - bounds[1]

    model = ex.model
    model.EditTemplate()
    try:
        note = model.GetFirstView().GetFirstNote()
        while note is not None and note.PropertyLinkedText != '$PRP:"Weight"':
            note = note.GetNext()
        if note is None:
            return {}
        if " ".join(note.GetText().split()) != " ".join(expected.split()):
            raise OpFailed("SolidWorks title-block weight did not resolve to the drawing property")
        annotation = note.GetAnnotation()
        height = annotation.GetTextFormat(0).CharHeight
        extent_height = printed_height(note)
        # The native extent is a sizing hint. It can include additional space
        # that does not print as text.
        for candidate_mm in (2.2, 2.0, 1.8):
            if extent_height <= 1.5 * height:
                break
            if candidate_mm * MM < height:
                height = candidate_mm * MM
                set_font(ex, annotation, height)
                model.GraphicsRedraw2()
                extent_height = printed_height(note)
        if extent_height > 1.5 * height and not ex.gb_sheet_format:
            raise OpFailed("SolidWorks title-block weight does not fit on one line")
        return {"text": note.GetText(), "height_mm": round(height / MM, 3),
                "text_extent_height_mm": round(extent_height / MM, 3)}
    finally:
        model.EditSheet()


def _fit_signature(ex, note, annotation, field, left, right):
    def limits():
        extent = note.GetExtent() or ()
        if len(extent) != 6 or not extent[0] < extent[3]:
            raise OpFailed(f"SolidWorks could not measure the linked title-block text for {field}")
        return extent[0], extent[3]

    low, high = limits()
    low_limit, high_limit = left + CELL_INSET, right - CELL_INSET
    if low < low_limit - FIT_TOLERANCE or high > high_limit + FIT_TOLERANCE:
        # Leave room for SolidWorks to round the glyph size and note placement.
        target_width = high_limit - low_limit - .5 * MM
        for _ in range(3):
            if high - low <= target_width:
                break
            current_height = annotation.GetTextFormat(0).CharHeight
            height = min(current_height - .1 * MM, current_height * target_width / (high - low))
            if height < 1.8 * MM:
                raise OpFailed(f"{field} is too long for the GB title-block cell at a readable size")
            set_font(ex, annotation, height)
            ex.model.GraphicsRedraw2()
            low, high = limits()
        x, y, z = annotation.GetPosition()
        shift = (left + right - low - high) / 2
        if abs(shift) > FIT_TOLERANCE:
            if not annotation.SetPosition2(x + shift, y, z):
                raise OpFailed(f"SolidWorks could not place {field} inside the GB title-block cell")
            ex.model.GraphicsRedraw2()
        low, high = limits()
    if low < low_limit - FIT_TOLERANCE or high > high_limit + FIT_TOLERANCE:
        raise OpFailed(f"SolidWorks placed {field} at {low / MM:.3f}–{high / MM:.3f} mm, "
                       f"outside its inset cell {low_limit / MM:.3f}–{high_limit / MM:.3f} mm")
    return [round((low - left) / MM, 3), round((right - high) / MM, 3)]
