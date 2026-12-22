"""Print evidence for the horizontal through-hole diameter of a trial finger."""
from contextlib import closing
from ctypes import c_void_p, cast
import hashlib
import math

from ..hole_frame import _glyphs
from ..pdf_delivery import (MM_PER_POINT, PRINT_REGISTRATION_MM, _PDFIUM_LOCK, _circle_center,
                            _drawing_lines, _ordinate_print_offset, _printed_circle_outlines,
                            _render_print_region, _visible_pdf_text)
from .station_input import _check


_SYMBOLS = "ØΦφ⌀"


def _stroked_symbol(page, left, right, baseline, height):
    """Require both a closed round contour and one rising slash in the actual gap."""
    bounds = left, baseline-.3*height, right, baseline+1.3*height
    lines = [(a, b) for a, b in _drawing_lines(page, bounds, crossing=True)
             if all(left <= x <= right and bounds[1] <= y <= bounds[3] for x, y in (a, b))]
    circles = list(_printed_circle_outlines(lines))
    _check(len(circles) == 1, "Mounts: no unique printed diameter ring")
    box, chain = circles[0]
    ring = list(zip(chain, chain[1:]))
    remaining = [edge for edge in lines if edge not in ring]
    _check(len(remaining) == 1 and len(lines) == len(ring)+1, "Mounts: missing or ambiguous slash")
    a, b = sorted(remaining[0])
    x, y = _circle_center(box)
    radius = (box[2]-box[0])/2
    angle = math.atan2(b[1]-a[1], b[0]-a[0])
    _check(.20*height <= radius <= .55*height and abs(y-baseline-.42*height) <= .25*height
           and 30 <= math.degrees(angle) <= 75 and a[0] < x < b[0] and a[1] < y < b[1]
           and abs((a[1]-y)*math.cos(angle)-(a[0]-x)*math.sin(angle)) <= .1*radius
           and all(1.05*radius <= math.dist(point, (x, y)) <= 1.8*radius for point in (a, b)),
           "Mounts: misplaced or invalid diameter slash")
    # Geometry alone also sees white strokes and covered paths. Check the
    # printed ring and slash, with clear interior on both sides of the slash.
    image = _render_print_region(page, bounds)
    _check(image is not None, "Mounts: diameter symbol outside page")

    def ink(point):
        i = int((point[0]-left)*image.width/(right-left))
        j = int((bounds[3]-point[1])*image.height/(bounds[3]-bounds[1]))
        return any(image.getpixel((u, v)) < 190 for u in range(max(0, i-1), min(i+2, image.width))
                   for v in range(max(0, j-1), min(j+2, image.height)))

    _check(all(ink((x+radius*math.cos(t*math.tau/24), y+radius*math.sin(t*math.tau/24))) for t in range(24))
           and all(ink(tuple(u+(v-u)*t/12 for u, v in zip(a, b))) for t in range(1, 12))
           and not any(ink((x+s*radius*math.sin(angle), y-s*radius*math.cos(angle))) for s in (-.5, .5)),
           "Mounts: incomplete or obscured printed diameter symbol")
    return dict(kind="strokes", bounds_mm=box, slash_mm=[a, b])


def _measure(page, label):
    import pypdfium2.raw as raw
    from ..adapters.solidworks.pitch_print import _visible_mark

    height = label["height_mm"]
    _check(abs(math.remainder(label["angle_rad"], math.tau)) <= .015, "Mounts: expected horizontal text")
    objects = {}
    for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT]):
        m = obj.get_matrix()
        if _visible_pdf_text(obj) and m.a*m.d > m.b*m.c:
            objects[cast(obj.raw, c_void_p).value] = ((m.e*MM_PER_POINT, m.f*MM_PER_POINT), math.atan2(m.b, m.a), obj)
    starts = [key for key, (p, angle, _) in objects.items() if _ordinate_print_offset(p, angle, label)]
    _check(len(starts) == 1, "Mounts: missing or ambiguous diameter anchor")
    x, y = objects[starts[0]][0]
    nearby = sorted((box, char, key) for char, box, key in _glyphs(page, (0, 0))
                    if key in objects and x-height < (box[0]+box[2])/2 < x+height*(len(label["text"])+2)
                    and y-.2*height < (box[1]+box[3])/2 < y+height)
    i = next((i for i, row in enumerate(nearby) if row[2] == starts[0]), None)
    _check(i is not None, "Mounts: no readable quantity at the saved anchor")
    _check(i == 0 or nearby[i][0][0]-nearby[i-1][0][2] > .6*height, "Mounts: unexpected quantity prefix")
    actual = nearby[i:]
    number = label["text"][2:-1].lstrip(_SYMBOLS)
    textual = len(actual) > 2 and actual[2][1] in _SYMBOLS
    expected = "2×"+(actual[2][1] if textual else "")+number+"通"
    run = actual[:len(expected)]
    _check("".join(r[1] for r in run) == expected, "Mounts: wrong printed quantity, diameter or through mark")
    if len(actual) > len(run):
        _check(actual[len(run)][0][0]-run[-1][0][2] > .6*height, "Mounts: unexpected trailing text")
    for i, (box, _, key) in enumerate(run):
        point, angle, obj = objects[key]
        _check(abs(point[1]-y) <= PRINT_REGISTRATION_MM and abs(math.remainder(angle, math.tau)) <= .02
               and _visible_mark(page, obj, box), "Mounts: displaced or obscured diameter text")
        if i:
            gap = box[0]-run[i-1][0][2]
            _check(-.1*height <= gap <= (1.6 if i == 2 and not textual else .6)*height,
                   "Mounts: separated or overlapping diameter text")
    symbol = (dict(kind="text", glyph=run[2][1], bounds_mm=run[2][0]) if textual else
              _stroked_symbol(page, run[1][0][2], run[2][0][0], y, height))
    return dict(label, status="verified", printed_text=expected, symbol=symbol, printed_anchor_mm=[x, y],
                quantity=2, number=number, quantity_boxes_mm=[r[0] for r in run[:2]],
                number_boxes_mm=[r[0] for r in run[3 if textual else 2:-1]], through_bounds_mm=run[-1][0])


def verify_mount_print(path, label, digest):
    import pypdfium2 as pdfium

    data = path.read_bytes()
    _check(hashlib.sha256(data).hexdigest() == digest, "Mounts: changed PDF")
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(data)) as doc:
        _check(len(doc) == 1, "Mounts: expected one sheet")
        with closing(doc[0]) as page:
            _check(not page.get_rotation() and not any(page.get_bbox()[:2]), "Mounts: unsupported PDF coordinates")
            return _measure(page, label)
