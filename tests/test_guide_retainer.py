from types import SimpleNamespace

import pytest

from cadmcp.learn.guide_motion import PoseLimit, cover_boundary
from cadmcp.learn.guide_retainer import GuideRetainer, screen_retainer, strip_clear


def study(**changes):
    r = dict(basis="trial", model="Strip", part_no="S-1", title="Strip", material="AL6061",
             strip_width_mm=14, strip_length_mm=46, strip_thickness_mm=8, rear_space_mm=11,
             thread="M4", full_thread_lengths_mm=[30, 25, 20], head_diameters_mm=[6.78, 7.22],
             head_height_max_mm=4, passage_mm=4.5, passage_error_mm=.08, radial_error_mm=.12,
             stack_error_mm=.2, thread_loss_mm=.7, minimum_engagement_mm=4, minimum_wall_mm=1.5,
             minimum_bearing_mm=.8)
    g = SimpleNamespace(retainer=GuideRetainer(**{**r, **changes}), radial_float_mm=.03,
                        stem_length_mm=7.6, y_range_mm=(17, 17), projection_above_support_mm=6.35)
    fit = dict(stem_mm=[9.003, 9.006], guide_mm=[11.994, 12], bore_mm=[9.012, 9.015],
               maximum_slope=.0013, outer_radius_mm=6.031, core_radius_mm=5.968,
               maximum_height_mm=6.38)
    return screen_retainer(g, fit, dict(base_thickness_mm=8, pad_height_mm=3))


def test_length_and_two_strip_clearance():
    trial = study()
    assert trial["selected_length_mm"] == 25
    assert trial["entry_height_mm"] == pytest.approx(10.58)
    assert trial["tail_recess_mm"] == pytest.approx(.2)
    short, good, long = trial["options"]
    assert short["rejected_by"] == ["engagement"]
    assert long["rejected_by"] == ["tip_protrusion"]
    assert good["engagement_min_mm"] == pytest.approx(6.75)
    assert good["tip_recess_min_mm"] == pytest.approx(.15)
    assert not trial["retention_verified"] and not trial["production_release"]
    assert strip_clear(30, 50, 25, [((15, 4), 1)], .6, trial)
    for side in (30, -30):
        assert not strip_clear(30, 50, 25, [((side, 0), 1)], .6, trial)
    assert not strip_clear(30, 50, 23, [], .6, trial)
    assert not strip_clear(5, 50, 25, [], .6, trial)


@pytest.mark.parametrize("changes,issue", [
    (dict(strip_length_mm=40), "strip_edge"),
    (dict(head_diameters_mm=[5.5, 7.22]), "head_bearing"),
    (dict(passage_mm=4.2), "shank_clearance"),
    (dict(passage_mm=6.5), "sleeve_wall"),
    (dict(stack_error_mm=.45), "tail_bottoms"),
    (dict(rear_space_mm=8.1), "rear_space"),
    (dict(full_thread_lengths_mm=[20, 30]), "no_length"),
])
def test_retainer_holds(changes, issue):
    trial = study(**changes)
    assert issue in trial["rejected_by"] and trial["selected_length_mm"] is None


def test_annular_witness_must_be_outside_the_passage():
    limit = PoseLimit(shift_mm=.1, yaw_deg=1)
    assert cover_boundary([[0, 0]], [[0, 0]], 4, limit)["covered"]
    assert not cover_boundary([[0, 0]], [[0, 0]], 4, limit, void=2)["covered"]
    assert cover_boundary([[3, 0]], [[0, 0]], 4, limit, void=2)["covered"]
