"""Use independent turned recess cuts and offset world coordinates."""
import json

import pytest

pytest.importorskip("OCP")

from cadmcp.learn.channel_export import _solid
from cadmcp.learn.pin_retention import screen_retention
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_access import _cylinder
from cadmcp.learn.step_change import _cut_shape


YZ = (8., -15.)
PIN = dict(shoulder_span_mm=24, groove_mm=1.1, root_diameter_mm=11.5, ring_mm=1.,
           envelope_radius_mm=10., opening_radius_mm=11.5, approach_mm=12.)


def _round(r, x, end):
    return _cylinder((0., *YZ), (1., 0., 0.), r, x, end)


def _cut(obj, tool):
    return _solid(_cut_shape(obj, tool))


def _pin(recesses=((-10, -8.9), (15.1, 16.2))):
    shaft = _round(6, -13, 19.2)
    for start, end in recesses:
        shaft = _cut(shaft, _cut(_round(8, start, end), _round(5.75, start-1, end+1)))
    return shaft


@pytest.fixture(scope="module")
def models():
    seat = _cut(_box(-8.9, 15.1, -6, 22, -29, -1), _round(6, -10, 16.2))
    return dict(anchor=seat, axle=_pin())


def test_offset_pin_centers_and_outer_seating(models):
    data = screen_retention(models, YZ, **PIN)
    json.dumps(data, allow_nan=False)
    assert data["seated_clear"] and data["approach_clear"] and not data["issues"]
    assert not any(data[k] for k in ("inner_opening_verified", "retention_verified",
                                     "production_release", "motion_authorized"))
    assert data["shaft_diameter_mm"] == 12 and data["shoulder_span_mm"] == 24
    left, right = data["sides"]
    assert left["center_mm"] == [-9.5, *YZ] and right["center_mm"] == [15.7, *YZ]
    assert left["groove_x_mm"] == [-10, -8.9] and right["groove_x_mm"] == [15.1, 16.2]
    assert left["approach"]["x_mm"] == pytest.approx([-26, -9])
    assert right["approach"]["x_mm"] == pytest.approx([15.2, 32.2])
    for side in data["sides"]:
        assert side["seated"]["nearest"] == "anchor"
        assert side["seated"]["gap_mm"] == pytest.approx(.1)
        assert side["stroke_mm"] == pytest.approx(16)


def test_midstroke_and_outer_face_hits_reported_per_side(models):
    # A rib inside the sweep but clear of the ring's start and end.
    rib = _box(-22, -20, 19, 20.5, -16, -14)
    lip = _box(-25.98, -25.9, 19, 20.5, -16, -14)
    report = screen_retention(dict(models, rib=rib, lip=lip), YZ, **PIN)
    assert report["seated_clear"] and not report["approach_clear"]
    left, right = report["sides"]
    hits = left["approach"]["hits"]
    assert {h["member"] for h in hits} == {"lip", "rib"}
    assert all(h["overlap_mm3"] > 0 and h["overlap_bounds_mm"] for h in hits)
    assert right["approach"]["clear"]
    assert report["issues"] == ["-X:approach_envelope_unresolved"]


def test_seated_overlap_and_touching_are_not_proven_clear(models):
    obstacle = _box(15.4, 15.9, 17, 18.5, -16, -14)
    report = screen_retention(dict(models, obstacle=obstacle), YZ, **PIN)
    assert not report["seated_clear"] and not report["approach_clear"]
    assert report["sides"][1]["seated"]["hits"][0]["member"] == "obstacle"
    contact = screen_retention(models, YZ, **dict(PIN, ring_mm=1.1))
    assert not contact["seated_clear"] and not contact["approach_clear"]
    assert contact["sides"][0]["seated"]["hits"][0]["overlap_mm3"] == 0.


@pytest.mark.parametrize("recesses", [
    ((-10, -8.9),), ((-10, -8.9), (15.1, 16.2), (8, 9.1)), ((-10, -8.9), (15.1, 16.3)),
    ((-10, -8.9), (14.6, 15.7)),
])
def test_exactly_two_registered_grooves(models, recesses):
    with pytest.raises(ValueError):
        screen_retention(dict(models, axle=_pin(recesses)), YZ, **PIN)


def test_hidden_axial_void_invalidates_apparently_correct_wall_list(models):
    hollow = _cut(models["axle"], _round(.5, -8, 14))
    with pytest.raises(ValueError, match="solid"):
        screen_retention(dict(models, axle=hollow), YZ, **PIN)


@pytest.mark.parametrize("change", [
    dict(shoulder_span_mm=24.1), dict(groove_mm=1.05), dict(root_diameter_mm=11.7),
    dict(ring_mm=1.2), dict(opening_radius_mm=9.), dict(envelope_radius_mm=5.99),
    dict(approach_mm=False), dict(ring_mm=float("nan")),
])
def test_bad_dimensions_never_yield_clearance(models, change):
    with pytest.raises(ValueError):
        screen_retention(models, YZ, **(PIN | change))


def test_missing_anchor_or_wrong_axis(models):
    with pytest.raises(ValueError):
        screen_retention(dict(axle=models["axle"]), YZ, **PIN)
    with pytest.raises(ValueError):
        screen_retention(models, (8., -15.01), **PIN)
