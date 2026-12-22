import math

import pytest

from cadmcp.fork_joint import ForkJoint, JointIdentity, axial_fit
from cadmcp.learn.fork_joint import check_fork
from cadmcp.mount_offset import ThroughMount, check_offsets


def fork(**changes):
    data = dict(basis="hypothetical envelope", origin_mm=(.4, 0, 0), axis=(0, 0, 1), opening=(1, 0, 0),
                slot_width_mm=17.4, neck_diameter_mm=14.5, radial_loss_mm=.05,
                window_mm=(-6, 6), axial_loss_mm=.05)
    return ForkJoint.model_validate(data | changes)


def screws():
    q = ThroughMount(basis="trial", expected_count=2, clearance_mm=9., recess_mm=15.,
                     pilot_mm=6.8, shank_mm=8., head_mm=13., radial_loss_mm=.05,
                     shift_axis=(-1, 0, 0), trial_shift_mm=.4)
    sites = [dict(tap_entry_mm=(0, 0, z+.3), clearance_exit_mm=(0, 0, z),
                  clearance_mm=9., recess_mm=15.) for z in (14, 48)]
    return check_offsets(q, sites, (0., 1., 0.), eps=1e-5)


def test_catalog_identity_disagreement_is_not_resolved_by_a_face_edit():
    record = JointIdentity(source_sha256="a"*64, file_code="F-5", order_code="F-5",
                           model_codes=["F-4", "_F-4"], face_edit=True)
    assert record.review()["issues"] == ["conflicting_joint_codes", "joint_face_edit"]
    same = record.model_copy(update=dict(model_codes=["F-5"], face_edit=False))
    assert not same.review()["issues"] and not same.review()["purchase_authorized"]
    with pytest.raises(ValueError, match="perpendicular"):
        fork(opening=(0, 0, -1))
    with pytest.raises(ValueError, match="order"):
        fork(window_mm=(1, 1))


def test_one_position_must_fit_both_the_screws_and_the_axial_window():
    fit = axial_fit(fork(), (-5.9, 5.9), screws(), 1e-5)
    assert fit["fits"] and fit["end_margins_mm"] == pytest.approx([.05, .05])
    result = fit["mount_and_window_only"]
    assert result["shift_outer_bound_mm"][1] < .39
    assert result["translation_mm"] is None
    assert result["fixed_center_width_lower_mm"] == pytest.approx(12.087753, abs=1e-5)
    for sign in (1, -1):
        q = fork(axis=(0, 0, sign), window_mm=(-6.1, 6.1))
        fit = axial_fit(q, (-5.9, 5.9), screws(), 1e-5)
        delta = fit["mount_and_window_only"]["translation_mm"]
        assert delta == pytest.approx([-.4, 0., -.121928], abs=1e-6)
        moved = [x+sign*delta[2] for x in (-5.9, 5.9)]
        assert axial_fit(q, moved, None, 1e-5)["fits"]
        assert math.hypot(delta[0], .3+delta[2]) < .45
    with pytest.raises(ValueError, match="transverse adjustment"):
        axial_fit(fork(axis=(0, 1, 0)), (-5.9, 5.9), screws(), 1e-5)


def test_axial_boundary_and_noncentral_datum():
    fit = axial_fit(fork(window_mm=(-6.2, 5.75)), (-6.15, 5.55), screws(), 1e-5)
    assert not fit["fits"]
    assert fit["end_margins_mm"] == pytest.approx([0, .15])
    assert not axial_fit(fork(window_mm=(-5.95, 5.95)), (-5.9, 5.9), None, 1e-5)["axial_shift_open_mm"]


def part(*, bridge=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    stock = BRepPrimAPI_MakeBox(gp_Pnt(-13.5, -15, -5.9), 30, 30, 11.8).Shape()
    ax = gp_Ax2(gp_Pnt(0, 0, -7), gp_Dir(0, 0, 1))
    root = BRepPrimAPI_MakeCylinder(ax, 8.7, 14).Shape()
    block = BRepPrimAPI_MakeBox(gp_Pnt(0, -8.7, -7), 14 if bridge else 21, 17.4, 14).Shape()
    return BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(stock, root).Shape(), block).Shape()


def test_straight_exit_needs_a_clear_sweep_not_just_a_fitting_start():
    passed = check_fork(part(), fork(), screws())
    assert not passed["failures"] and not passed["shoulder_capture_verified"]
    assert passed["axial"]["thickness_mm"] == pytest.approx(11.8)
    assert passed["toward_opening_mm"] == pytest.approx(.4)
    assert passed["radial_margin_mm"] == pytest.approx(1.4)
    closed = check_fork(part(bridge=True), fork(), None)
    assert closed["neck_overlap_mm3"] == 0 and closed["failures"] == ["fork_neck_access"]
    hit = check_fork(part(), fork(origin_mm=(.4, 1.75, .35)), None)
    assert hit["neck_overlap_mm3"] > 0
    assert set(hit["failures"]) == {"fork_neck_access", "fork_neck_penetration", "fork_axial_window"}
    for q in (fork(slot_width_mm=18), fork(opening=(-1, 0, 0))):
        with pytest.raises(ValueError, match="one complete"):
            check_fork(part(), q, None)


def test_open_space_beyond_one_prong_does_not_count_as_engagement():
    stock = part()
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    tool = BRepPrimAPI_MakeBox(gp_Pnt(1, 0, -7), 21, 19, 14).Shape()
    shorter = BRepAlgoAPI_Cut(stock, tool).Shape()
    report = check_fork(shorter, fork(origin_mm=(4, 0, 0)), None)
    assert report["radial_margin_mm"] > 0 and not report["midplane_flanks"]
    assert report["failures"] == ["fork_flanks_unconfirmed"]


def shoulders(land=21., travel=31., **changes):
    band = dict(diameter_mm=21., land_diameter_mm=21., thickness_mm=1.8)
    return dict(basis="trial", lower=band, upper=band | dict(land_diameter_mm=land),
                travel_mm=travel, edge_loss_mm=.05, min_patch_per_prong_mm2=2.) | changes


def test_land_is_independent_of_outer_envelope():
    for value in (14.5, 21.01):
        with pytest.raises(ValueError, match="shoulder land"):
            fork(shoulders=shoulders(value))
    with pytest.raises(ValueError):
        fork(shoulders=shoulders(travel=0))


def test_measure_each_arm_on_each_end_even_if_combined_area_is_large():
    stock = part()
    q = fork(origin_mm=(.4, .55, 0), shoulders=shoulders(18, min_patch_per_prong_mm2=.5))
    r = check_fork(stock, q, None)
    assert r["failures"] == ["fork_upper_patch"]
    upper = r["shoulders"]["patch_mm2"]["upper"]
    assert upper["negative"] == 0 and upper["positive"] > 1
    reversed_axis = fork(axis=(0, 0, -1), origin_mm=q.origin_mm, shoulders=q.shoulders)
    other = check_fork(stock, reversed_axis, None)["shoulders"]["patch_mm2"]["upper"]
    assert other["negative"] == pytest.approx(upper["positive"])
    assert other["positive"] == 0


def test_plane_patch_excludes_real_pockets_and_the_curved_root():
    stock = part()
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    q = fork(origin_mm=(0, 0, 0), shoulders=shoulders())
    r = check_fork(stock, q, None)
    assert not r["failures"] and not r["shoulder_capture_verified"]
    radius, h = 10.45, 8.75
    expected = (radius**2*math.acos(h/radius)-h*math.sqrt(radius**2-h**2))/2
    assert list(r["shoulders"]["patch_mm2"]["lower"].values()) == pytest.approx([expected]*2)
    tool = BRepPrimAPI_MakeBox(gp_Pnt(0, 8.71, 4.5), 14, 8, 3).Shape()
    pocket = BRepAlgoAPI_Cut(stock, tool).Shape()
    r = check_fork(pocket, q, None)
    assert r["shoulders"]["patch_mm2"]["upper"]["positive"] == 0
    assert r["failures"] == ["fork_upper_patch"]


def test_detached_shoulder_must_clear_the_whole_path_and_finish_beyond_the_fork():
    stock = part()
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    obstacle = BRepPrimAPI_MakeBox(gp_Pnt(15, 0, 6.5), 1, 1, 1).Shape()
    r = check_fork(stock, fork(shoulders=shoulders()), None, neighbors={"Stop": obstacle})
    assert r["failures"] == ["fork_upper_withdrawal"]
    assert r["shoulders"]["expanded_exit"]["upper"] == dict(start=[], intermediate_only=["Stop"], end=[])
    r = check_fork(stock, fork(shoulders=shoulders(travel=26.3)), None)
    assert r["failures"] == ["fork_exit_short"]
    assert r["shoulders"]["terminal_fork_projection"]["min_margin_mm"] == pytest.approx(-.35)


def test_axial_take_up_can_be_blocked_despite_a_clear_detached_exit():
    stock = part()
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    obstacle = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 7.87), 1, 1, 1).Shape()
    r = check_fork(stock, fork(shoulders=shoulders()), None, neighbors={"Stop": obstacle})
    assert r["failures"] == ["fork_lower_seating"]
    assert r["shoulders"]["nominal_seating"]["lower"]["hits"]["upper"] == ["Stop"]
