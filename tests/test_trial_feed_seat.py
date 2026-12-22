import base64
import hashlib
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.feed_seat import FeedSeat, trial_feed_seat
from cadmcp.gateway.station_input import _feed_proxy
from cadmcp.ir.assembly_resolve import identity
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.slot_bridge import _box
from cadmcp.policy import Policy

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse


def config(**kw):
    def proxy(name):
        return dict(file=name, basis="synthetic", sha256="a"*64, drive_from_proxy_mm=identity())

    return FeedSeat(**(dict(basis="synthetic", project="test", revision="A", material="AL6061", part_no="TEST-01",
        product=dict(native="pair", configuration="default", native_sha256="b"*64, step="test", sha256="c"*64),
        drive_from_product_mm=identity(), original=proxy("old"), rear=proxy("rear"),
        following=proxy("following"), track=proxy("track"), support_center_mm=[0, 0, 0],
        center_error_yz_mm=[.2, .1], registration_error_yz_mm=[.1, .1], width_error_mm=.1,
        depth_error_mm=.05, clearance_mm=.2, queue_gap_mm=.8, min_area_mm2=10, lift_mm=8,
        holdback_trials_mm=[.5, 1], length_mm=46, width_mm=46, thickness_mm=12,
        channel_widths_mm=[21.5, 20.5, 21, 24], depth_mm=2, pitch_mm=[32, 33],
        through_mm=4.5, recess_mm=8, recess_depth_mm=4.5, min_web_mm=1.5) | kw))


def scene():
    cap = _solid(BRepAlgoAPI_Fuse(_box(0, 3, -12, 12, -20, 20), _box(-1.5, .5, -10, 10, -16, 16)).Shape())
    parts = dict(old=_box(-3, -1.6, -20, 20, -20, 20), rear=_box(.2, 2, -2, 2, -28.1, -20.1),
                 following=_box(.2, 2, -2, 2, -36.1, -28.1), track=_box(1, 2, 18, 24, -70, -30))
    return cap, parts


def test_seat_recovered_from_product_and_reopened_as_five_distinct_bodies():
    work, parts = scene()
    r = trial_feed_seat(config(), work, lambda ref: parts[ref.file])
    assert not r["original"]["supported"] and r["original"]["reason"] == "separated"
    best = r["trials"][r["trial_index"]]
    assert best["width_mm"] == 21 and best["side_mm"] == pytest.approx(.35)
    assert best["floor_mm"] == pytest.approx(.45)
    assert best["common_support"]["area_mm2"] == pytest.approx(108)
    assert r["trials"][0]["issues"] == ["relief_clearance"]
    assert r["trials"][-1]["issues"] == ["insufficient_land"]
    t = r["trial"]
    assert t["bearing"]["area_mm2"] == pytest.approx(120)
    assert t["issues"] == ["feed_separation"]
    a, b, c = r["queue"]["trials"]
    assert a["lift"]["status"] == b["lift"]["status"] == "blocked"
    assert c["lift"]["status"] == "clear" and c["rear_alone_overlap_mm3"] > 0
    assert t["layout"]["solid_count"] == 5 and len(t["plate"]["mount_readback"]) == 4
    for proof in (t["plate"], t["layout"]):
        assert hashlib.sha256(base64.b64decode(proof["step_base64"])).hexdigest() == proof["sha256"]
    drawing = t["spec"]["drawing"]
    assert drawing["title_block"]["designer"] == "AI"
    assert drawing["sections"][1]["at"] == [16.]
    assert not r["jobs"] and not r["motion_authorized"] and not r["production_release"]


@pytest.mark.parametrize("change", [dict(center_error_yz_mm=[15, .1]), dict(min_area_mm2=110),
                                     dict(depth_mm=1.65), dict(registration_error_yz_mm=[2, .1])])
def test_no_supported_channel_does_not_emit_a_trial(change):
    work, parts = scene()
    r = trial_feed_seat(config(**change), work, lambda ref: parts[ref.file])
    assert r["reason"] == "no_supported_channel" and "trial" not in r


@pytest.mark.parametrize("bad", [dict(channel_widths_mm=[21, 21]), dict(holdback_trials_mm=[1, 1]),
                                 dict(depth_mm=12), dict(pitch_mm=[44, 33]), dict(recess_mm=4)])
def test_invalid_seat_is_rejected(bad):
    with pytest.raises(ValidationError):
        config(**bad)


def test_two_piece_retraction_cannot_clear_a_stationary_third_piece():
    work, parts = scene()
    third = config().following.model_copy(update={"file": "third"})
    q = config(upstream=[third])
    parts["third"] = _box(.2, 2, -2, 2, -44.1, -36.1)
    r = trial_feed_seat(q, work, lambda ref: parts[ref.file])
    queue = r["queue"]
    assert queue["queued_count"] == 3 and queue["lift_and_track_scope"] == "first_two_only"
    assert queue["adjacent_gaps_mm"] == pytest.approx([0, 0])
    final = queue["trials"][-1]
    assert final["lift"]["status"] == "clear"
    boundary = final["prefix_boundaries"][1]
    assert boundary["moving_count"] == 2 and boundary["stationary_index"] == 3
    assert boundary["endpoint_overlap_mm3"] == pytest.approx(7.2)
    assert queue["status"] == "hold" and not queue["motion_authorized"]
    parts["third"] = parts["following"]
    with pytest.raises(ValueError, match="behind"):
        trial_feed_seat(q, work, lambda ref: parts[ref.file])


def test_reversed_queue_and_changed_proxy_are_rejected(tmp_path):
    cap, parts = scene()
    parts["rear"], parts["following"] = parts["following"], parts["rear"]
    with pytest.raises(ValueError, match="behind"):
        trial_feed_seat(config(), cap, lambda ref: parts[ref.file])
    f = tmp_path/"test.step"
    f.write_bytes(b"changed")
    with pytest.raises(CadError, match="digest"):
        _feed_proxy(Policy(tmp_path/"ws", tmp_path/"hold", read_allow=[tmp_path]),
                    SimpleNamespace(file=str(f), sha256="a"*64))
