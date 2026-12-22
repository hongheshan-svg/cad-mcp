"""Synthetic, registered shapes for the per-region interference review."""
import json

import pytest

from cadmcp.learn import overlap_regions
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.overlap_regions import describe_overlap
from cadmcp.learn.step_pair import _bounds, _overlap, _volume_center

pytest.importorskip("OCP")
from OCP.BRep import BRep_Builder
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.TopAbs import TopAbs_FACE
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS_Compound
from OCP.gp import gp_Pnt


def _box(x, y, z, dx=2, dy=2, dz=2):
    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), dx, dy, dz).Shape()


def _cut(a, b):
    return _solid(BRepAlgoAPI_Cut(a, b).Shape())


def _compound(*solids):
    builder, shape = BRep_Builder(), TopoDS_Compound()
    builder.MakeCompound(shape)
    for solid in solids:
        builder.Add(shape, solid)
    return shape


@pytest.fixture
def fork():
    a = _cut(_box(0, 0, 0, 10, 6), _box(2, 2, -1, 6, 5, 4))
    b = _box(-1, 3, -1, 12, 2, 4)
    return a, b


def test_two_separate_equal_volume_regions_are_bound_independent_of_order(fork):
    a, b = fork
    reverse_order = _compound(_box(8, 3, 0), _box(0, 3, 0))
    for volume, common in (_overlap(a, b), (16., reverse_order)):
        report = describe_overlap(a, b, volume, common)
        assert report["matched"] and report["reason"] is None
        assert report["count"] == report["reverse_count"] == 2
        assert report["reverse_volume_mm3"] == pytest.approx(16)
        assert json.loads(json.dumps(report, allow_nan=False)) == report
        for x, region in zip((0, 8), sorted(report["regions"], key=lambda r: r["centroid_mm"])):
            assert region["volume_mm3"] == pytest.approx(8)
            assert region["centroid_mm"] == pytest.approx([x+1, 4, 1])
            assert region["body_box_mm"] == [[x, 3, 0], [x+2, 5, 2]]


def test_merged_missing_shifted_or_reused_region_cannot_pass(fork):
    a, b = fork
    left = _box(0, 3, 0)
    for volume, shape in [
        (16., _box(3, 3, 0, 4)),
        (8., left),
        (16., _compound(left, _box(8.0001, 3, 0))),
        (16., _compound(left, _box(0, 3, 0))),
    ]:
        report = describe_overlap(a, b, volume, shape)
        assert not report["matched"] and report["reason"]


def test_equal_bounds_moments_and_volume_do_not_mask_changed_interior():
    def plate(dx, dy):
        body = _box(-5, -5, 0, 10, 10)
        for sign in (-1, 1):
            body = _cut(body, _box(sign*dx-1, sign*dy-1, -1, dz=4))
        return body

    a, b = plate(3, 0), _box(-6, -6, -1, 12, 12, 4)
    wrong = plate(0, 3)
    volume, center = _volume_center(a)
    assert _bounds(wrong) == _bounds(a)
    assert _volume_center(wrong)[0] == pytest.approx(volume)
    assert _volume_center(wrong)[1] == pytest.approx(center)
    report = describe_overlap(a, b, volume, wrong)
    assert not report["matched"] and "region 1" in report["reason"]


def test_empty_intersection_requires_both_orders_to_agree(fork):
    a, b = fork
    touching = _box(10, 3, 0)
    empty = _overlap(a, touching)
    report = describe_overlap(a, touching, *empty)
    assert report["matched"] and report["regions"] == []
    assert not describe_overlap(a, touching, 1e-12, empty[1])["matched"]
    assert not describe_overlap(a, b, *empty)["matched"]


def test_stray_surface_cannot_be_silently_dropped(fork):
    a, b = fork
    volume, common = _overlap(a, b)
    mixed = _compound(common, TopExp_Explorer(a, TopAbs_FACE).Current())
    result = describe_overlap(a, b, volume, mixed)
    assert not result["matched"] and "topology" in result["reason"]


def test_invalid_totals_and_failed_reverse_boolean_are_unresolved(fork, monkeypatch):
    a, b = fork
    volume, common = _overlap(a, b)
    for bad in (-1., 0., 8., float("nan"), float("inf")):
        report = describe_overlap(a, b, bad, common)
        assert not report["matched"] and report["reason"]
        json.dumps(report, allow_nan=False)

    def failed(first, second):
        assert first is b and second is a
        raise RuntimeError("failed reverse Boolean")

    monkeypatch.setattr(overlap_regions, "_overlap", failed)
    report = describe_overlap(a, b, volume, common)
    assert not report["matched"] and "reverse" in report["reason"]
    assert len(report["regions"]) == 2 and report["reverse_volume_mm3"] is None
