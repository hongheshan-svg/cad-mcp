"""Check the small vector placement changes SolidWorks can introduce when reprinting a rebound drawing."""
from contextlib import closing
from ctypes import byref, c_float, c_int, c_uint, create_string_buffer
import math
import re

from .pdf_delivery import MM_PER_POINT, _printed_circle_outlines


STROKE_REPLAY_MM = .13
GLYPH_REPLAY_MM = .05


def _colors(obj, raw):
    colors = []
    for getter in (raw.FPDFPageObj_GetFillColor, raw.FPDFPageObj_GetStrokeColor):
        channels = [c_uint() for _ in range(4)]
        if not getter(obj.raw, *(byref(channel) for channel in channels)):
            return None
        colors.append(tuple(channel.value for channel in channels))
    return tuple(colors)


def _stroke_style(obj, raw):
    width, phase = c_float(), c_float()
    count = raw.FPDFPageObj_GetDashCount(obj.raw)
    if count < 0 or not raw.FPDFPageObj_GetStrokeWidth(obj.raw, byref(width)):
        return None
    dash = (c_float * count)()
    if count and not (raw.FPDFPageObj_GetDashArray(obj.raw, dash, count)
                      and raw.FPDFPageObj_GetDashPhase(obj.raw, byref(phase))):
        return None
    return width.value, phase.value, tuple(dash), raw.FPDFPageObj_GetLineCap(obj.raw), raw.FPDFPageObj_GetLineJoin(obj.raw)


def _text_style(obj, raw):
    font = raw.FPDFTextObj_GetFont(obj.raw)
    if not font:
        return None
    length = raw.FPDFFont_GetBaseFontName(font, None, 0)
    name, size = create_string_buffer(length), c_float()
    if not length or not (raw.FPDFFont_GetBaseFontName(font, name, length)
                          and raw.FPDFTextObj_GetFontSize(obj.raw, byref(size))):
        return None
    mode = raw.FPDFTextObj_GetTextRenderMode(obj.raw)
    return re.sub(rb"^[A-Z]{6}\+", b"", name.value), size.value, mode, obj.get_matrix().get()[:4]


def _subpaths(obj, raw):
    groups = []
    x, y = c_float(), c_float()
    a, b, c, d, e, f = obj.get_matrix().get()
    for index in range(raw.FPDFPath_CountSegments(obj.raw)):
        segment = raw.FPDFPath_GetPathSegment(obj.raw, index)
        kind = raw.FPDFPathSegment_GetType(segment)
        if not raw.FPDFPathSegment_GetPoint(segment, byref(x), byref(y)):
            return None
        point = ((a * x.value + c * y.value + e) * MM_PER_POINT,
                 (b * x.value + d * y.value + f) * MM_PER_POINT)
        if kind == raw.FPDF_SEGMENT_MOVETO:
            groups.append([])
        if not groups or not all(math.isfinite(value) for value in point):
            return None
        groups[-1].append((kind, bool(raw.FPDFPathSegment_GetClose(segment)), point))
    return groups


def _distance_to_segment(point, start, end):
    x, y = end[0] - start[0], end[1] - start[1]
    length_squared = x * x + y * y
    if length_squared == 0:
        return math.dist(point, start)
    along = ((point[0] - start[0]) * x + (point[1] - start[1]) * y) / length_squared
    fraction = min(1., max(0., along))
    return math.dist(point, (start[0] + fraction * x, start[1] + fraction * y))


def _circle_replay(left, right, raw):
    """Circle tessellation may add one segment while tracing the same closed contour."""
    if abs(len(left) - len(right)) > 1 or min(len(left), len(right)) < 17:
        return False
    if any(kind != raw.FPDF_SEGMENT_LINETO for path in (left, right) for kind, _, _ in path[1:]):
        return False
    a, b = ([point for _, _, point in path] for path in (left, right))
    for points in (a, b):
        outlines = list(_printed_circle_outlines(zip(points, points[1:])))
        if len(outlines) != 1 or len(outlines[0][1]) != len(points):
            return False
    for source, target in ((a, b), (b, a)):
        edges = list(zip(target, target[1:]))
        points = [*source, *[((x[0] + y[0]) / 2, (x[1] + y[1]) / 2) for x, y in zip(source, source[1:])]]
        if any(not any(_distance_to_segment(point, start, end) <= STROKE_REPLAY_MM for start, end in edges)
               for point in points):
            return False
    return True


def _same_subpath(a, b, raw):
    return (len(a) == len(b) and all(x[:2] == y[:2] and math.dist(x[2], y[2]) <= STROKE_REPLAY_MM
                                    for x, y in zip(a, b, strict=True))) or _circle_replay(a, b, raw)


def _same_path(a, b, raw):
    styles = []
    for obj in (a, b):
        fill, stroke = c_int(), raw.FPDF_BOOL()
        if not raw.FPDFPath_GetDrawMode(obj.raw, byref(fill), byref(stroke)):
            return False
        style = _stroke_style(obj, raw) if stroke.value else ()
        if style is None:
            return False
        styles.append((fill.value, bool(stroke.value), style))
    if styles[0] != styles[1]:
        return False
    old, new = _subpaths(a, raw), _subpaths(b, raw)
    return old is not None and new is not None and len(old) == len(new) and all(
        _same_subpath(x, y, raw) for x, y in zip(old, new, strict=True))


def same_vector_replay(before, after, old_ink, new_ink):
    """Require the same printable objects, glyphs and strokes within submillimetre bounds."""
    from PIL import ImageChops, ImageFilter
    import pypdfium2.raw as raw

    if ImageChops.subtract(old_ink, new_ink.filter(ImageFilter.MaxFilter(3))).getbbox() or ImageChops.subtract(
            new_ink, old_ink.filter(ImageFilter.MaxFilter(3))).getbbox():
        return False
    original, reprinted = list(before.get_objects()), list(after.get_objects())
    if len(original) != len(reprinted):
        return False
    for a, b in zip(original, reprinted, strict=True):
        colors = _colors(a, raw)
        if a.type != b.type or colors is None or colors != _colors(b, raw):
            return False
        if a.type == raw.FPDF_PAGEOBJ_PATH:
            if not _same_path(a, b, raw):
                return False
        elif a.type == raw.FPDF_PAGEOBJ_TEXT:
            style = _text_style(a, raw)
            if style is None or style != _text_style(b, raw):
                return False
        else:
            return False
    with closing(before.get_textpage()) as a, closing(after.get_textpage()) as b:
        count = a.count_chars()
        if count != b.count_chars() or a.get_text_range() != b.get_text_range():
            return False
        return all(all(abs(x - y) * MM_PER_POINT <= GLYPH_REPLAY_MM
                       for x, y in zip(a.get_charbox(index), b.get_charbox(index), strict=True)) for index in range(count))
