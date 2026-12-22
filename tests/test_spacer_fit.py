from types import SimpleNamespace

import pytest

from cadmcp.spacer_fit import SpacerFit, spacer_fit


def request(**changes):
    values = dict(reference="first", axis="Y", nominal_mm=64, limits_mm=[63.97, 64.04],
                  size_stage="finished", opening_error_mm=[-.02, .025], required_clearance_mm=.05,
                  basis="hypothetical limits")
    return SpacerFit(**{**values, **changes})


def test_separate_slide_and_seating_and_no_double_coating():
    result = spacer_fit(request())
    assert result["size_only_gap_mm"] == [-.07, .07]
    assert result["gap_mm"] == [-.09, .095]
    assert result["minimum_extra_opening_mm"] == .14
    assert result["issues"] == ["possible_interference", "possible_seating_gap",
                                "insufficient_insertion_clearance"]
    assert not result["production_release"]
    with pytest.raises(ValueError):
        request(buildup_mm=[.015, .025])
    coated = spacer_fit(request(size_stage="before_coating", buildup_mm=[.015, .025]))
    assert coated["finished_limits_mm"] == [63.985, 64.065]
    assert coated["gap_mm"] == [-.1, .105]


def test_missing_dimensions_remain_unknown():
    assert spacer_fit(request(size_stage="unknown"))["gap_mm"] is None
    assert spacer_fit(request(size_stage="before_coating"))["gap_mm"] is None
    assert spacer_fit(request(opening_error_mm=None))["gap_mm"] is None
    assert spacer_fit(request(required_clearance_mm=None))["minimum_extra_opening_mm"] is None
    for changes in (dict(limits_mm=[64.1, 64.2]), dict(opening_error_mm=[.1, 0])):
        with pytest.raises(ValueError):
            request(**changes)


def test_spacer_pair_requires_matching_faces_and_instances():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from cadmcp.learn.step_access import _paired_supports

    keys = ("first", "second")
    shapes = {k: BRepPrimAPI_MakeBox(45., 64., 11.).Shape() for k in keys}
    sites = [SimpleNamespace(tap=k, plate=p, inward=[0, n, 0], entry_mm=[6, y, 5])
             for k in keys for p, n, y in (("base", 1, 0), ("cap", -1, 64))]
    parts = [SimpleNamespace(id=k, sha256="a"*64) for k in keys]
    scene = SimpleNamespace(parts=parts, sites=sites)
    assert _paired_supports(shapes, scene, "second", request())["supports"] == ["base", "cap"]
    sites[-1].plate = "different"
    with pytest.raises(ValueError, match="share"):
        _paired_supports(shapes, scene, "second", request())
    parts[1].sha256 = "b"*64
    with pytest.raises(ValueError, match="distinct"):
        _paired_supports(shapes, scene, "second", request())
