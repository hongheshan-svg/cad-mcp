"""Independent dimensions and rejection cases for a full-width end step."""
from copy import deepcopy
import math

import pytest

from cadmcp.relief import infer_end_relief


def _trial():
    # Fictional block and end overlap. The part box is converted from paired
    # intervals; the interference box already uses native XYZ.
    paired = [-20., 25.000000000000004, -15., 15., 0., 16.]
    return dict(part_box_mm=paired[::2] + paired[1::2],
                longitudinal_clearance_mm=.5, depth_clearance_mm=.5,
                interference=dict(components=["Seat-1", "Cover-1"],
                                  volume_mm3=224.99999999999912,
                                  location=dict(centroid_mm=[-18.5, 9.044118172064515e-17, 14.750000000000002],
                                                body_box_mm=[-20., -15., 13.500000000000007,
                                                             -16.999999999999998, 15.000000000000007, 16.])))


def test_infers_trial_cut_without_mutating_evidence():
    data = _trial()
    original = deepcopy(data)
    result = infer_end_relief(**data)
    assert data == original
    assert result["components"] == ["Seat-1", "Cover-1"]
    assert (result["lip_mm"], result["cut_depth_mm"], result["end_thickness_mm"]) == (3.5, 3., 13.)
    assert result["cut_box_mm"] == [-20, -15, 13, -16.5, 15, 16]
    assert result["interference_volume_mm3"] == pytest.approx(3 * 30 * 2.5)


def _hit(box):
    lo, hi = box[:3], box[3:]
    return dict(components=["A", "B"], volume_mm3=math.prod(b-a for a, b in zip(lo, hi)),
                location=dict(centroid_mm=[(a+b)/2 for a, b in zip(lo, hi)], body_box_mm=box))


def test_dimensions_relative_to_stock_not_the_world_origin():
    result = infer_end_relief(part_box_mm=[10, 21, -30, 40, 29, -10],
                              interference=_hit([10, 21, -16, 12, 29, -10]),
                              longitudinal_clearance_mm=1.5, depth_clearance_mm=.125)
    assert result["lip_mm"] == 3.5
    assert result["end_thickness_mm"] == 13.875
    assert result["cut_depth_mm"] == 6.125
    assert result["cut_box_mm"] == [10, 21, -16.125, 13.5, 29, -10]


@pytest.mark.parametrize("index,value", [
    (0, -20.01), (0, -19), (1, -14.9), (1, -15.1), (4, 14.9), (4, 15.1),
    (5, 15.99), (5, 16.01), (3, 25), (3, 26), (2, 0), (2, -1), (0, -17), (4, -18),
])
def test_correct_volume_and_centroid_cannot_excuse_the_wrong_boundaries(index, value):
    data = _trial()
    box = [-20, -15, 13.5, -17, 15, 16]
    box[index] = value
    data["interference"] = _hit(box)
    with pytest.raises(ValueError):
        infer_end_relief(**data)


@pytest.mark.parametrize("field,value", [
    ("volume_mm3", 0), ("volume_mm3", True), ("volume_mm3", math.inf),
    ("volume_mm3", 224.999), ("volume_mm3", 225.001), ("volume_mm3", 112.5),
    ("components", ["Seat-1", "Seat-1"]), ("components", ["A", " "]),
    ("components", ["A", "B", "C"]), ("location", None), ("location", {}),
    ("possible", True),
])
def test_require_one_rectangular_confirmed_body(field, value):
    data = _trial()
    data["interference"][field] = value
    with pytest.raises(ValueError):
        infer_end_relief(**data)


@pytest.mark.parametrize("field,value", [
    ("centroid_mm", [-18.5, .01, 14.75]), ("centroid_mm", [-18.5, 0, math.nan]),
    ("centroid_mm", [-18.5, 0]), ("body_box_mm", [-20, -15, 13.5, -17, 15, math.inf]),
    ("body_box_mm", [-20, -17, -15, 15, 13.5, 16]),
])
def test_reject_bad_localization(field, value):
    data = _trial()
    data["interference"]["location"][field] = value
    with pytest.raises(ValueError):
        infer_end_relief(**data)


@pytest.mark.parametrize("field,value", [
    ("part_box_mm", [-20, 25, -15, 15, 0, 16]), ("part_box_mm", [-20, -15, 0, 25, 15]),
    ("part_box_mm", [-20, -15, False, 25, 15, 16]), ("part_box_mm", [-20, -15, 0, 25, 15, math.nan]),
    ("depth_clearance_mm", .0), ("depth_clearance_mm", 13.5), ("depth_clearance_mm", 14),
    ("depth_clearance_mm", "0.2"), ("longitudinal_clearance_mm", False),
    ("longitudinal_clearance_mm", -1), ("longitudinal_clearance_mm", 42),
    ("longitudinal_clearance_mm", math.inf), ("longitudinal_clearance_mm", 1e-16),
])
def test_reject_bad_stock_or_clearance(field, value):
    data = _trial()
    data[field] = value
    with pytest.raises(ValueError):
        infer_end_relief(**data)
