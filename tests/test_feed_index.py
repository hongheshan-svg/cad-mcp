"""A local release does not establish that a whole train can be indexed."""
import pytest

pytest.importorskip("OCP")
from pydantic import ValidationError

from cadmcp.feed_index import FeedIndex, _pin_trial
from cadmcp.feed_seat import trial_feed_seat
from cadmcp.learn.slot_bridge import _box
from test_trial_feed_seat import config, scene


def index(**changes):
    def fixture(key):
        return config().track.model_copy(update={"file": key})

    return FeedIndex(**(dict(basis="independent pull, straight guides",
        platform=fixture("platform"), stop=fixture("stop"), sensor=fixture("sensor"),
        stop_shift_mm=2.5, sensor_shift_mm=2.5, pin_tip_x_mm=.3,
        pin_length_mm=4., retract_mm=5, pin_error_mm=.1, running_gap_mm=.12, max_follow_mm=.65,
        axial_error_mm=.1, refill_pitch_mm=40.,
        advances_mm=[1., 1.8, 2.5], pins=[dict(diameter_mm=2, half_pitch_mm=1.5, z_mm=-23.1)]) | changes))


def station():
    work, parts = scene()
    parts.update(platform=_box(-15, -12, -5, 5, -20, 20),
        stop=_box(.1, 2, -3, 3, 20, 21), sensor=_box(.1, 2, 4, 6, 20.05, 21),
        rear=_box(.2, 2, -2, 2, -32.5, -24.5), following=_box(.2, 2, -2, 2, -40.5, -32.5))
    return work, parts


def test_first_item_index_and_worst_follow_reopen_with_both_gates():
    work, parts = station()
    r = trial_feed_seat(config(indexing=index(), queue_gap_mm=5), work, lambda ref: parts[ref.file])
    idx = r["indexing"]
    assert idx["issues"] == [] and idx["gate_index"] == 0 and idx["trial_index"] == 1
    short, candidate, far = idx["trials"]
    assert "lift_gap" in short["issues"] and "fixtures" in far["issues"]
    assert candidate["lift_gap_lower_mm"] == pytest.approx(5.55)
    refill = idx["refill"]
    assert not refill["continuous_support_verified"]
    assert "Track_bearing" in refill["cases"]["repeated_product"]["issues"]
    assert "Plate_bearing" in refill["cases"]["registered_rear"]["issues"]
    assert candidate["support"]["supported"] and candidate["original_overlap_mm3"]["Stop"] > 0
    assert candidate["plate_lift"]["status"] == "no_nominal_overlap"
    assert idx["layout"]["solid_count"] == 10 and idx["layout"]["readback"]
    assert idx["layout"]["bounds_mm"]["Product"][0][2] == pytest.approx(-18.2)
    assert idx["status"] == "hold" and not idx["jobs"] and not idx["motion_authorized"]
    # The copy at pitch 40 is not held by the gate sized for the proxy.
    alt = idx["matched_transfer"]
    assert "repeat_pin" in alt["issues"] and "layout" not in alt


def test_two_seat_refill_rechecks_spacing_and_all_closed_intervals():
    work, parts = station()
    q = index(refill_pitch_mm=44.5, advances_mm=[1.8], pins=[
        dict(diameter_mm=2, half_pitch_mm=1.5, z_mm=-22),
        dict(diameter_mm=2, half_pitch_mm=1.5, z_mm=-23.1)])
    r = trial_feed_seat(config(indexing=q), work, lambda ref: parts[ref.file])
    t = r["indexing"]["matched_transfer"]
    assert t["continuous_support_verified"] and t["gate_index"] == 1
    assert t["gates"][0]["issues"] == ["unproven_restraint"]
    assert t["gates"][1]["refill"]["status"] == "clear"
    assert t["min_area_mm2"] > 10 and t["min_margin_mm"] > 0
    assert t["intervals"][0]["start_mm"] == 0 and t["intervals"][-1]["end_mm"] == 44.5
    assert all(a["end_mm"] == b["start_mm"] for a, b in zip(t["intervals"], t["intervals"][1:]))
    assert t["layout"]["solid_count"] == 9 and t["layout"]["readback"]
    assert not t["motion_authorized"] and t["status"] == "hold"


@pytest.mark.parametrize("change", [dict(pin_error_mm=1.), dict(pin_length_mm=.2),
                                     dict(advances_mm=[1., 1.]), dict(pins=[])])
def test_invalid_pin_or_duplicate_motion(change):
    with pytest.raises(ValidationError):
        index(**change)


def test_full_insertion_not_only_down_position_and_both_pins_must_engage():
    q = index()
    _, parts = station()
    items = {"Rear": parts["rear"]}
    assert not _pin_trial(q, q.pins[0], 0., items)["issues"]
    # In the withdrawal stroke, clear of either end position.
    items["CrossBar"] = _box(4.6, 5., -3, 3, -24., -23.)
    assert _pin_trial(q, q.pins[0], 0., items)["issues"] == ["insertion"]
    items = {"Rear": _box(.2, 2, -2, 0, -32.5, -24.5)}
    assert _pin_trial(q, q.pins[0], 0., items)["issues"] == ["unproven_restraint"]


def test_platform_penetration_and_following_piece_cannot_be_ignored():
    work, parts = station()
    parts["platform"] = _box(-15, -11, -5, 5, -20, 20)
    idx = trial_feed_seat(config(indexing=index()), work, lambda ref: parts[ref.file])["indexing"]
    assert idx["static_overlap_mm3"]["Stand/Plate"] > 0
    assert "seat_on_platform" in idx["issues"] and "layout" not in idx
