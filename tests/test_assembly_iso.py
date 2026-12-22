import math
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.assembly_drawing import _iso_strokes
from cadmcp.adapters.solidworks.part_drawing_geometry import part_isometric_samples


BOX = (33, 38, 67, 62)
CENTER = (50, 50)
PATH = [(-30, -20), (-10, -20), (30, 10), (30, 20), (10, 20), (-30, -10), (-30, -20)]
PATHS = [[a, b] for a, b in zip(PATH, PATH[1:])]


def test_iso_native_strokes_use_sheet_coordinates_without_pdf_alignment():
    local = _iso_strokes(PATHS, BOX, CENTER, .5)
    assert len(local) == 6 and all(len(edge) == 3 for edge in local)
    actual = [[(50 + x/2, 50 + y/2) for x, y in pair] for pair in PATHS]
    assert not _iso_strokes(actual, BOX, CENTER, .5)
    assert not _iso_strokes(actual, BOX, CENTER, 1.)
    assert all(35 <= x <= 65 and 40 <= y <= 60 for edge in local for x, y in edge)


def test_iso_wrong_scale_missing_end_and_unrelated_detail_cannot_support_view():
    assert not _iso_strokes(PATHS, BOX, CENTER, .1)
    assert not _iso_strokes(PATHS, BOX, (45, 50), .5)
    assert not _iso_strokes(PATHS[2:5], BOX, CENTER, .5)
    assert not _iso_strokes(PATHS, (0, 0, 100, 100), CENTER, .5)
    assert not _iso_strokes([[(0, 0), (0, 1)]]*10, BOX, CENTER, .5)
    assert not _iso_strokes(PATHS, BOX, CENTER, math.nan)


def test_read_saved_assembly_uses_only_visible_native_geometry(monkeypatch):
    from cadmcp.adapters.solidworks import shaft_drawing

    ex = SimpleNamespace(c=SimpleNamespace(swDocPART=1, swDocASSEMBLY=2))
    view = SimpleNamespace(ReferencedDocument=SimpleNamespace(GetType=lambda: 2), ScaleDecimal=.5,
                           Position=(.05, .05, 0), GetOutline=lambda: tuple(x*.001 for x in BOX))
    calls = []

    def native(executor, v, mode, *, assembly_outline):
        assert assembly_outline
        calls.append((executor, v, mode))
        return PATHS

    monkeypatch.setattr(shaft_drawing, "_native_polylines", native)
    assert part_isometric_samples(ex, view) == _iso_strokes(PATHS, BOX, CENTER, .5)
    assert calls == [(ex, view, 1)]


def test_paired_curves_exclude_all_five_records_only_with_matching_flanks_and_chords():
    from cadmcp.adapters.solidworks.shaft_drawing import OpFailed, polylines

    line = [0, 0, 0, 0, -1, 1, -1, 0, 2]
    def curve(points):
        return [0, 17, 0, 0, -1, 1, -1, 0, len(points)]+[n for pt in points for n in pt]
    arc = [(i/1000, i*(8-i)/10000, 0.) for i in range(9)]
    left = line + [*arc[-1], .014, 0., 0.]
    middle = line + [.004, 0., 0., *arc[0]]
    right = line + [*arc[-1], *arc[0]]
    clip = [(.014-x, y, z) for x, y, z in arc[:5]] + [(.0099, .00159, 0.)]
    group = left + curve(clip) + middle + curve(arc) + right
    short = clip[:4] + [(.0109, .00151, 0.)]
    five = left + curve(short) + middle + curve(arc) + right
    assert polylines(right+five+left, assembly_outline=True) == polylines(right+left)
    for bad in (short[:-1], short[:-1]+[(.007, .002, 0.)], [*short[:2], (.01, 0., 0.), *short[3:]]):
        with pytest.raises(OpFailed):
            polylines(left+curve(bad)+middle+curve(arc)+right, assembly_outline=True)
    assert polylines(group, assembly_outline=True) == []
    assert polylines(right+group+left, assembly_outline=True) == polylines(right+left)
    with pytest.raises(OpFailed):
        polylines(group)
    for index, value in [(16, 16), (23, 7), (24, .013), (27, .015), (39, .008),
                         (52, .004), (58, 18), (72, math.nan), (-3, .001)]:
        broken = list(group)
        broken[index] = value
        with pytest.raises(OpFailed):
            polylines(broken, assembly_outline=True)
    with pytest.raises(OpFailed):
        polylines(group[:-1], assembly_outline=True)


def test_inline_curve_requires_intact_adjacent_records_and_is_never_a_witness():
    from cadmcp.adapters.solidworks.shaft_drawing import OpFailed, polylines

    line = [0, 0, 0, 0, -1, 1, -1, 0, 2]
    left = line + [-.01, 0, 0, 0, 0, 0]
    right = line + [.008, 0, 0, .02, 0, 0]
    run = [0, 17, 0, 0, -1, 1, -1, 0, 9]
    for i in range(9):
        run.extend((i/1000, i*(8-i)/10000, 0))
    raw = left + run + right
    assert polylines(raw, assembly_outline=True) == polylines(left + right)
    with pytest.raises(OpFailed):
        polylines(raw)
    for index, value in [(16, 18), (23, 8), (24, .01), (30, math.nan), (50, .001), (52, 17)]:
        bad = list(raw)
        bad[index] = value
        with pytest.raises(OpFailed):
            polylines(bad, assembly_outline=True)
    for bad in (left+run, run+right, raw[:-1]):
        with pytest.raises(OpFailed):
            polylines(bad, assembly_outline=True)


def test_padded_assembly_needs_both_peripheral_edges_and_correct_scale():
    from PIL import Image, ImageDraw
    from cadmcp.pdf_delivery import _view_marks

    bounds = (20, 30, 80, 70)
    samples = _iso_strokes(PATHS, bounds, CENTER, .5)
    assert len(samples) == 6
    view = dict(type="iso", native_iso_scale=.5, origin_on_sheet=CENTER, size_mm=(60, 40),
                native_outline_mm=bounds, native_outline_samples_mm=samples)
    marks = Image.new("L", (1000, 1000))
    draw = ImageDraw.Draw(marks)
    draw.line([(500+x*5, 500-y*5) for x, y in PATH], fill=255, width=2)
    assert _view_marks(marks, view, (100., 100.))["verified_outline_samples"] == 18
    # A similar-looking drawing cannot be rescued by moving or scaling the measurements.
    for scale, origin in ((.45, CENTER), (.5, (53., 50.))):
        shifted = _iso_strokes(PATHS, bounds, origin, scale)
        with pytest.raises(ValueError, match="incomplete printed view"):
            _view_marks(marks, dict(view, native_outline_samples_mm=shifted), (100., 100.))
    x, y = samples[0][1]
    draw.rectangle((10*x-8, 1000-10*y-8, 10*x+8, 1000-10*y+8), fill=0)
    with pytest.raises(ValueError, match="incomplete printed view"):
        _view_marks(marks, view, (100., 100.))


def test_sparse_side_uses_saved_role_position_scale_and_keeps_planned_span():
    from PIL import Image, ImageDraw
    from cadmcp.pdf_delivery import _view_marks, bind_saved_print_views

    paths = [[a, b] for dx, dy in [(-27, -18), (27, 18)]
             for ring in [[(dx+x, dy+y) for x, y in [(-4, -4), (4, -4), (4, 4), (-4, 4), (-4, -4)]]]
             for a, b in zip(ring, ring[1:])]
    samples = _iso_strokes(paths, BOX, CENTER, .5)
    saved = dict(role="left", scale=.5, position_mm=CENTER, bounds_mm=BOX, native_outline_samples_mm=samples)
    view = dict(type="left", native_side_scale=.5, origin_on_sheet=CENTER, size_mm=(31, 22))
    marks = Image.new("L", (1000, 1000))
    draw = ImageDraw.Draw(marks)
    for path in paths:
        draw.line([(500+x*5, 500-y*5) for x, y in path], fill=255, width=2)
    bound, = bind_saved_print_views([view], [saved])
    assert _view_marks(marks, bound, (100., 100.))["verified_outline_samples"] == 24
    for rows in ([], [saved, saved], [dict(saved, role="right")], [dict(saved, scale=.4)],
                 [dict(saved, position_mm=(51, 50))]):
        assert bind_saved_print_views([view], rows) == [view]
    for bad in (view, dict(bound, size_mm=(72, 50))):
        with pytest.raises(ValueError, match="incomplete printed view"):
            _view_marks(marks, bad, (100., 100.))
    x, y = samples[0][1]
    draw.rectangle((10*x-6, 1000-10*y-6, 10*x+6, 1000-10*y+6), fill=0)
    with pytest.raises(ValueError, match="incomplete printed view"):
        _view_marks(marks, bound, (100., 100.))
