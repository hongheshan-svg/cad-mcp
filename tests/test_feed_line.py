"""A single product proxy cannot prove that a full queue fits the inherited tooling."""
import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from cadmcp.feed_line import FeedLine, _refill_log, trial_feed_line
from cadmcp.learn.slot_bridge import _box
from test_feed_index import index, station
from test_trial_feed_seat import config


def request(**changes):
    idx = index(refill_pitch_mm=44.5, advances_mm=[1.8])
    feed = config(indexing=idx)
    return FeedLine(**(dict(basis="identical parts", feed=feed, floor_pitch_mm=24.,
        rail_no="Guide", rail_length_mm=91., rail_holes_z_mm=(-92., -48.), seam_mm=.3,
        neighbors={"inlet": feed.track.model_copy(update={"file": "inlet"})}, advance_mm=1.8) | changes))


@pytest.mark.parametrize("kw", [
    dict(rail_holes_z_mm=(-40., -90.)), dict(rail_no="test-01"), dict(rail_length_mm=40.),
    dict(seam_mm=.2), dict(floor_pitch_mm=9.), dict(advance_mm=1.), dict(neighbors={}),
    dict(rail_holes_z_mm=(-112., -28.)), dict(feed=config()),
])
def test_rejects_ambiguous_line_registration(kw):
    with pytest.raises(ValidationError):
        request(**kw)


def test_reopened_line_catches_tail_and_unexpected_return_mid_pitch():
    work, parts = station()
    parts["inlet"] = _box(-1, 1, 11, 14, -100, -96)
    q = request(interlock=dict(events=dict(power=dict(
        basis="control signal only", evidence="trial", takeover_ms=200, return_speed_mm_s=100))))
    r = trial_feed_line(q, work, lambda ref: parts[ref.file])
    assert r["interlock"]["events"]["power"]["witness_in_envelope"]
    assert r["interlock"]["clearance_lower_mm"] == r["pin_return"]["clearance_lower_mm"]
    assert r["support"]["sufficient"] and r["queue_count"] == 2
    for n in (1, 2):
        intervals = [t for t in r["support"]["intervals"] if t["piece"] == n]
        assert intervals[0]["start_mm"] == 0 and intervals[-1]["end_mm"] == 44.5
        assert all(a["end_mm"] == b["start_mm"] for a, b in zip(intervals, intervals[1:]))
    assert r["gates"][0]["refill"]["status"] == "clear"
    assert r["premature_return"]["witnesses"][0]["overlap_mm3"]["PinL"] > 0
    link = r["neighbors"]["inlet"]
    assert link["historical_queue_mm3"] == [0, 0]
    assert link["replacement_queue_mm3"][0] == 0 < link["replacement_queue_mm3"][1]
    assert link["replacement_rail_mm3"] > 0
    assert r["layout"]["excludes_neighbors"] and r["layout"]["solid_count"] == 10
    assert r["issues"] == ["return_interlock_required", "neighbor:inlet"]
    assert r["rail"]["spec"]["drawing"]["title_block"]["designer"] == "AI"
    assert len(r["rail"]["step"]["mount_readback"]) == 2
    log = r["step_log"]
    assert log["removed"] == ["Product"] and log["vacated_slot"] == "Rear2"
    assert log["after_sha256"] == r["after"]["sha256"]
    assert r["after"]["solid_count"] == 9 and not log["native_execution"]
    for row, key, slot in zip(log["moved"], ["Rear", "Rear2"], ["Product", "Rear"], strict=True):
        assert row["occurrence"] == key and row["destination_slot"] == slot
        assert row["end_mm"] == r["layout"]["bounds_mm"][slot]
    assert r["status"] == "hold" and not r["production_release"] and not r["motion_authorized"]


def test_shifted_equal_volume_is_not_the_predecessor_slot():
    work, _ = station()
    # The bounding volume and occurrence name cannot establish the pitch.
    from cadmcp.feed_index import _move

    queue = {"Rear": _move(work, -44.3)}
    with pytest.raises(ValueError, match="slot geometry"):
        _refill_log(request(), dict(Product=work, **queue), queue, {})


def test_short_rail_and_unproven_pitch_do_not_pass():
    work, parts = station()
    parts["inlet"] = _box(-1, 1, 30, 31, -93, -92)
    q = request(rail_length_mm=49., rail_holes_z_mm=(-60., -35.), feed=config(indexing=index()))
    r = trial_feed_line(q, work, lambda ref: parts[ref.file])
    assert not r["support"]["sufficient"]
    assert {"continuous_support", "pitch", "no_pin_pair"} <= set(r["issues"])
    assert not r["jobs"] and not r["native_verified"] and "step_log" not in r
