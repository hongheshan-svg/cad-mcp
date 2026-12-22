import base64
import hashlib

import pytest

from cadmcp.bank_reversal import BankDampers
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.bank_dampers import _event, _window, check_dampers
from test_guide_travel import box
from test_rest_slide import source


def _spec():
    pose = translate(0, 0, 0)
    return BankDampers(basis="test", damper=source("D", "1"), collar=source("C", "2"),
                       mounts=[dict(occurrence="one", seat="seat", stop="stop", damper_pose_mm=pose,
                                    collar_pose_mm=pose)], compression_mm=(1.2, 4.8), min_collar_gap_mm=.6,
                       error_mm=.12, max_nut_shift_mm=1.8)


def test_stop_change_must_cover_work_and_unpowered_travel():
    spec = _spec()
    spec.compression_mm, spec.min_collar_gap_mm, spec.error_mm = (1.5, 5.5), .8, .15
    assert _window(spec, 37.4, 44.1, 46., 46.)["stop_retreat_window_mm"] == pytest.approx([3.25, 6.95])
    assert _window(spec, 37.4, 44.1, 46., 49.5)["stop_retreat_window_mm"] == pytest.approx([6.75, 6.95])
    assert _window(spec, 37.4, 44.1, 46., 49.8)["stop_retreat_window_mm"] is None
    spec.min_collar_gap_mm = 2.5
    assert _window(spec, 37.4, 44.1, 46., 46.)["min_stop_retreat_mm"] == pytest.approx(4.55)


@pytest.fixture
def example():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.step_access import _cylinder

    def cylinder(r, start, end):
        return _cylinder((0., 0., 0.), (0., 1., 0.), r, start, end)

    def hole(solid, r, start=-1.):
        return BRepAlgoAPI_Cut(solid, cylinder(r, start, 70.)).Shape()

    parts = dict(front=hole(cylinder(6., 34., 39.), 3.6), body=cylinder(4., 0., 60.),
                 rear=hole(cylinder(6., 18., 23.), 3.6))
    sleeve = dict(collar=hole(hole(cylinder(5., 39., 51.), 3.7), 4.2, 43.))
    data = [_roundtrip(group)[1] for group in (parts, sleeve)]
    items = dict(seat=hole(box(-9., 22.4, -9., 18., 12.1, 18.), 3.5),
                 stop=box(-7., 83.4, -7., 14., 10., 14.), nut=box(30., 8., 0., 3., 3., 3.),
                 rod=box(30., 3., 0., 3., 2., 3.), housing=box(30., -4., 0., 5., 2., 5.))
    drives = [dict(occurrence="one", axis=(0., 1., 0.), rod="rod", nut="nut", housing="housing",
                   followers=["seat"], reference_mm=1.8, play_mm=.3, working_range_mm=[1.8, 34.8])]
    axes = [dict(follower_at_extend_mm=34.4, follower_at_retract_mm=-1.8, follower_range_mm=[-2.1, 34.7])]
    return _spec(), data, drives, axes, items


def test_stops_checked_even_when_base_bank_was_clear(example):
    report = check_dampers(*example, True, 37., .4, 128)
    row, = report["axes"]
    assert report["status"] == "hold" and not report["motion_authorized"]
    assert report["external_pairs"]["status"] == "clear"
    assert row["saved"]["nut_space_mm"] == 11.
    assert row["saved"]["seat_thickness_mm"] == pytest.approx(12.1)
    assert "saved_nut_overlap" in row["issues"] and "work_collar_gap" in row["issues"]
    assert row["rear_relative_shift_mm"] == pytest.approx(-1.1)
    assert row["reseated"]["head_touch_mm"] == pytest.approx(22.9)
    assert row["saved"]["states"]["work"]["signed_collar_gap_mm"] == pytest.approx(-.6)
    state = row["reseated"]["states"]["work"]
    assert state["signed_collar_gap_mm"] == pytest.approx(-1.1)
    assert state["collar_intersection"]["volume_mm3"] > 0.
    diag = row["diagnostic"]
    assert diag["collar_gap_mm"] == pytest.approx(9.)
    assert hashlib.sha256(base64.b64decode(diag["step_base64"])).hexdigest() == diag["sha256"]
    assert not diag["production_release"] and not report["thread_verified"]
    example[-1]["obstacle"] = box(-1., 68., -1., 2., 1., 2.)
    report = check_dampers(*example, False, 37., .4, 128)
    assert report["external_pairs"]["status"] == "blocked"
    assert "obstacle" in report["external_pairs"]["pair"]


@pytest.mark.parametrize("sign", [-1, 1])
def test_event_rod_direction_and_guide_end_sign(sign):
    axis = dict(follower_at_extend_mm=34.4, follower_at_retract_mm=-1.8, follower_range_mm=[-2.1, 34.7])
    guide = dict(direction=sign, ranges=dict(free=dict(end_gaps_mm=[1.45, 22.05][::-sign])))
    event = _event(axis, guide, 31.)
    assert event["rod_on_push_mm"] == pytest.approx(33.1)
    assert event["rod_on_pull_mm"] == pytest.approx(32.8)
    assert event["remaining_push_mm"] == pytest.approx(3.4)
    assert event["rail_extension_gap_mm"] == pytest.approx(5.15)
    assert event["rail_retraction_gap_mm"] == pytest.approx(55.15)
    assert not _event(axis, guide, 39.)["within_free_range"]


def test_no_diagnostic_when_adjustment_exceeds_limit_or_axis_is_wrong(example):
    spec, data, drives, axes, items = example
    spec.max_nut_shift_mm = .5
    result = check_dampers(*example, True, 37., .4, 128)
    row, = result["axes"]
    assert "nut_adjustment_limit" in row["issues"] and "diagnostic" not in row
    assert result["external_pairs"]["status"] == "unresolved"
    drives[0]["axis"] = (0., -1., 0.)
    with pytest.raises(ValueError, match="direction"):
        check_dampers(*example, True, 37., .4, 128)
