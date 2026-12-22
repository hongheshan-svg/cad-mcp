"""Distinguish two-sided persistent solid overlap from a failed search."""
import pytest

from cadmcp.learn.guide_correction import GuideCorrection, correction_window, match_regions
from cadmcp.learn.guide_travel import GuideTravel, check_guide_travel, diagnostic_trial, evaluate_correction
from test_guide_travel import box
from test_rest_slide import source


def study(**updates):
    return GuideCorrection(**(dict(basis="test", lateral_mm=.3, vertical_mm=.25) | updates))


def pair():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    bridge = box(-13, 0, -1.5, 26, 8, 3)
    slot = box(-7.5, -1, -3, 15, 7, 6)
    return BRepAlgoAPI_Cut(bridge, slot).Shape(), box(-7.65, 0, -30, 15.3, 4, 60)


@pytest.mark.parametrize("start,stop", [(-11, 17), (17, -11)])
def test_opposed_patches_and_shifted_trial(start, stop):
    block, rail = pair()
    q = GuideTravel(basis="test", block=source("Block", "a"), rail=source("Rail", "b"), trial_no="Trial",
                    start_mm=start, stop_mm=stop, end_reserve_mm=2.5, correction=study(probe_xy_mm=(.3, .25)))
    result = check_guide_travel(block, rail, start, stop, 2.5)
    evaluate_correction(q, result, block, rail)
    diagnostic_trial(q, result, {})
    c = result["correction"]
    assert c["entire_window_penetrates"] and not c["physical_fit_verified"]
    assert c["witnesses"]["left"]["dx_mm"] == [0, .3]
    assert c["witnesses"]["right"]["dx_mm"] == [-.3, 0]
    assert c["witnesses"]["right"]["rail_z_mm"] == [-11, 17]
    assert c["probe"]["covered_by_witness"] and len(c["probe"]["regions"]) == 1
    assert c["probe"]["overlap_mm3"] == pytest.approx(.45*3.75*3)
    assert result["samples"][0]["overlap_mm3"] == pytest.approx(.3*4*3)
    part, fixed = result["trial"]["assembly"]["components"]
    assert part["place"]["offset"] == [.3, .25, start]
    assert fixed["place"]["offset"] == [0., 0., 0.]


def test_hidden_void_in_middle_of_rail_breaks_rectangle():
    block, rail = pair()
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.guide_correction import _witness

    # A completely internal void away from the midpoint and end positions.
    cavity = box(-7.595, 2.03, 9, .05, .06, .12)
    cut = BRepAlgoAPI_Cut(rail, cavity).Shape()
    assert _witness(block, rail, -11, 17, study(), -1, -7.575, 2.0, 0)
    assert not _witness(block, cut, -11, 17, study(), -1, -7.575, 2.0, 0)


def test_one_side_does_not_rule_out_both_directions():
    block, _ = pair()
    rail = box(-7.2, 0, -30, 14.85, 4, 60)
    report = correction_window(block, rail, -11, 17, study())
    assert set(report["witnesses"]) == {"right"} and not report["entire_window_penetrates"]
    assert report["status"] == "inconclusive" and not report["motion_authorized"]
    wide = correction_window(block, rail, -11, 17, study(vertical_mm=2.5))
    assert not wide["witnesses"]


def test_bad_probe_and_trial_binding():
    with pytest.raises(ValueError, match="outside"):
        study(probe_xy_mm=(.301, .1))
    with pytest.raises(ValueError, match="trial number"):
        GuideTravel(basis="test", block=source("Block", "a"), rail=source("Rail", "b"),
                    start_mm=1, stop_mm=2, end_reserve_mm=2, correction=study(probe_xy_mm=(.1, .1)))


def test_equal_total_is_not_sufficient():
    def region(x):
        return dict(volume_mm3=1., low_mm=[x, 0, 0], high_mm=[x+1, 1, 1], centroid_mm=[x+.5, .5, .5])

    def hit(x):
        return dict(volume_mm3=1., location=dict(centroid_mm=region(x)["centroid_mm"],
                                                body_box_mm=[x, 0, 0, x+1, 1, 1]))

    targets = [region(-5), region(5)]
    assert match_regions(targets, [hit(5), hit(-5)])["consistent"]
    assert not match_regions(targets, [hit(5), hit(5)])["consistent"]
    assert not match_regions(targets, [hit(5), hit(-4)])["consistent"]
    assert not match_regions(targets, [hit(5), dict(volume_mm3=1.)])["consistent"]
