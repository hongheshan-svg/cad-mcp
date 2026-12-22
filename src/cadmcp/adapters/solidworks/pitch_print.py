"""Register reopened hole pitches and ordinates to distinct visible PDF glyphs."""
from __future__ import annotations

import hashlib
import math
import re
from contextlib import closing
from ctypes import c_void_p, cast

from ...hole_frame import _glyphs
from ...pdf_delivery import (MM_PER_POINT, PRINT_REGISTRATION_MM, _ordinate_print_offset,
                            _PDFIUM_LOCK, _render_print_region, _visible_pdf_text)
from .executor import MM, OpFailed


def _axes(angle):
    x, y = math.cos(angle), math.sin(angle)
    return (x, y), (-y, x)


def saved_label(ex, display, ref, item):
    """Read the text actually displayed after reopening, including split affixes."""
    try:
        data = ex._qi(display.GetDisplayData(), "DisplayData")
        parts = []
        for i in range(data.GetTextCount()):
            text = "".join(str(data.GetTextAtIndex(i) or "").split())
            if not text:
                continue
            x, y = (float(v) / MM for v in data.GetTextPositionAtIndex(i)[:2])
            angle = float(data.GetTextAngleAtIndex(i))
            height = float(data.GetTextHeightAtIndex(i)) / MM
            if not all(map(math.isfinite, (x, y, angle, height))) or height <= 0:
                raise ValueError("invalid text geometry")
            if not parts:
                heading = angle
                u, v = _axes(heading)
            if abs(math.remainder(angle - heading, math.tau)) > .04:
                raise ValueError("inconsistent text direction")
            parts.append((math.sumprod((x, y), u), math.sumprod((x, y), v), text, (x, y), height))
        parts.sort()
        if not parts or any(abs(part[1] - parts[0][1]) > PRINT_REGISTRATION_MM for part in parts):
            raise ValueError("missing or multiline dimension text")
        text = "".join(part[2] for part in parts)
        prefix = re.escape(item["prefix"])
        if "diameter" in item:
            # The symbol may be strokes rather than part of the display text.
            text = text.replace("<MOD-DIAM>", "Ø")
            prefix += "[ØΦφ⌀]?"
        match = re.fullmatch(prefix + r"([0-9]+(?:[.,][0-9]+)?)" + re.escape(item["suffix"].strip()), text)
        if not match or not math.isclose(float(match[1].replace(",", ".")), item["value"], rel_tol=0, abs_tol=.0005):
            raise ValueError(f"unexpected dimension display {text!r}")
        return dict(ref=ref, text=text, page=1, anchor_mm=list(parts[0][3]), angle_rad=heading,
                    height_mm=max(part[4] for part in parts), **({"diameter": True} if "diameter" in item else {}))
    except (AttributeError, TypeError, ValueError, getattr(getattr(ex, "pythoncom", None), "com_error", OSError)) as exc:
        raise OpFailed(f"{ref}: cannot measure saved hole dimension: {exc}") from exc


def _visible_mark(page, obj, box):
    """Require ink from this text, even if a drawing line crosses its box."""
    import pypdfium2.raw as raw
    from PIL import ImageChops

    printed = _render_print_region(page, box)
    if printed is None or printed.getextrema()[0] >= 200:
        return False
    # Only toggle the object on the private PDFium page loaded from bytes.
    if not raw.FPDFPageObj_SetIsActive(obj.raw, False):
        raise ValueError("cannot isolate dimension text")
    try:
        background = _render_print_region(page, box)
    finally:
        if not raw.FPDFPageObj_SetIsActive(obj.raw, True):
            raise ValueError("cannot restore dimension text")
    return background is not None and ImageChops.subtract(background, printed).getextrema()[1] > 55


def _check_label(page, label, objects, glyphs, used):
    ref = label["ref"]
    starts = [key for key, (point, angle, _) in objects.items() if _ordinate_print_offset(point, angle, label)]
    if len(starts) != 1:
        raise ValueError(f"{ref}: missing or ambiguous printed dimension anchor")
    first, = starts
    origin, angle, _ = objects[first]
    u, v = _axes(angle)
    height = label["height_mm"]
    nearby = []
    for char, box, key in glyphs:
        if key not in objects:
            continue
        left, bottom, right, top = box
        mid = ((left + right) / 2 - origin[0], (bottom + top) / 2 - origin[1])
        along = math.sumprod(mid, u)
        if not (-height <= along <= height * (len(label["text"]) + 1)
                and -.2 * height <= math.sumprod(mid, v) <= height):
            continue
        half = (abs(u[0]) * (right - left) + abs(u[1]) * (top - bottom)) / 2
        nearby.append((along - half, along + half, char, key, box))
    nearby.sort()
    # Find one contiguous string containing the registered first object. A
    # preceding quantity or trailing digit must not disappear at a run break.
    groups = []
    for glyph in nearby:
        if not groups or glyph[0] - groups[-1][-1][1] > .55 * height:
            groups.append([])
        groups[-1].append(glyph)
    matches = [g for g in groups if any(row[3] == first for row in g)]
    if len(matches) != 1 or matches[0][0][3] != first:
        raise ValueError(f"{ref}: cannot isolate printed dimension")
    line, = matches
    text = "".join(row[2] for row in line)
    if text != label["text"]:
        raise ValueError(f"{ref}: printed dimension {text!r} differs from {label['text']!r}")
    for _, _, _, key, box in line:
        point, direction, obj = objects[key]
        if (key in used or abs(math.remainder(direction - angle, math.tau)) > .04
                or abs(math.sumprod(point, v) - math.sumprod(origin, v)) > PRINT_REGISTRATION_MM):
            raise ValueError(f"{ref}: invalid or reused dimension text")
        if not _visible_mark(page, obj, box):
            raise ValueError(f"{ref}: missing visible dimension glyph")
    used.update(row[3] for row in line)
    return dict(label, status="verified", printed=text, printed_anchor_mm=list(origin))


def verify_print(path, labels, digest):
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("PDF changed before hole dimension inspection")
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(data)) as doc:
        if len(doc) != 1:
            raise ValueError("expected one sheet for hole dimensions")
        with closing(doc[0]) as page:
            if page.get_rotation() or any(page.get_bbox()[:2]):
                raise ValueError("unsupported dimension sheet rotation or origin")
            objects = {}
            for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT]):
                m = obj.get_matrix()
                if _visible_pdf_text(obj) and m.a * m.d > m.b * m.c:
                    objects[cast(obj.raw, c_void_p).value] = (
                        (m.e * MM_PER_POINT, m.f * MM_PER_POINT), math.atan2(m.b, m.a), obj)
            glyphs = list(_glyphs(page, (0, 0)))
            used = set()
            return [_check_label(page, label, objects, glyphs, used) for label in labels]
