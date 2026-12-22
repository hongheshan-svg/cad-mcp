"""Loaded trials must restore both frames and bound the whole turn."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import identity, matmul, rotate_xyz, same_frame, translate
from cadmcp.jaw_family import JawFamily
from cadmcp.pivot_sweep import transform
from cadmcp.top_transfer import FeedTurn, plan_feed
from test_jaw_pickup import box
from test_top_pickup import args


def setup(**kw):
    return dict(basis="registered", receiver="base", stop_above_mm=2, levels_mm=[3, 6],
                resolution_mm=.005) | kw


def trial(*, rx=180, rz=0, fixed=None, budget=256, **kw):
    moving = {"Product": box(0, -1, -1, 1, 2, 2), "Plate": box(3, 0, -.3, .5, 10, .6)}
    walls = {"base": box(-3, -3, -3, 3.5, 6, 6), **(fixed or {})}
    initial = matmul(translate(1, -2, 3), rotate_xyz(0, 0, 90))
    feed = matmul(translate(.25, 2, -40), rotate_xyz(rx, 0, rz))
    destination = SimpleNamespace(drive_from_product_mm=matmul(feed, initial))
    route = SimpleNamespace(destination=destination, clearance_mm=.5, error_mm=.3, checks_per_path=budget)
    return plan_feed(FeedTurn(**setup(**kw)), route, initial, translate(3, 0, 0), moving, walls)


@pytest.mark.parametrize("rx", [0, 45, -90, 180])
def test_recover_feed_frame_and_stop_short_of_rigid_overlap(rx):
    r = trial(rx=rx)
    assert r["status"] == "preseat_geometry_only" and not r["motion_authorized"] and not r["production_release"]
    t, = r["trials"]
    assert t["rise_mm"] == pytest.approx(2.75)
    assert t["turn_deg"] == pytest.approx(180 if rx == 180 else -rx)
    assert t["pivot_mm"] == pytest.approx([6, 2, -40])
    frames = t["from_seated_mm"]
    spin = transform(0, t["pivot_mm"], t["turn_deg"])+[[0, 0, 0, 1]]
    assert same_frame(matmul(spin, frames["lifted"]), frames["turned"])
    assert same_frame(frames["stopped"], translate(2, 0, 0))
    assert t["stages"]["transfer"]["points_mm"] == [(3, 2, -40), (3, 0, 0)]
    c = r["closure"]
    assert c["saved"]["matched"] and c["saved"]["volume_mm3"] == pytest.approx(2.)
    lo, hi = c["stop_to_first_mm"]
    assert lo < 1.5 < hi and hi-lo <= .005001


def test_earlier_half_turn_blocked_interior_only_uses_other_direction():
    # The long plate is at -Y in the feed and swings towards -Z under +180.
    r = trial(fixed={"rail": box(5.8, 1.7, -49, 1, .6, 1)}, levels_mm=[3])
    row, = r["trials"]
    assert row["turn_deg"] == -180 and row["status"] == "clear"
    bad, = row["alternate_turns"]
    assert bad["sweep"]["witness"]["witness"]["degrees"]["head"] == 90


def test_both_turns_blocked_need_next_level():
    r = trial(fixed={"rail": box(5.8, -4, -34, 1, .6, 1), "Plate": box(5.8, 1.7, -49, 1, .6, 1)})
    assert r["first_clear_level_mm"] == 6
    assert [t["status"] for t in r["trials"]] == ["blocked", "clear"]
    assert r["trials"][0]["stages"]["turn"]["status"] == "blocked"


def test_orientation_budget_and_feed_height_fail_closed():
    assert trial(rz=1)["reason"] == "requires_non_axial_rotation"
    assert trial(levels_mm=[.2], stop_above_mm=.1)["status"] == "blocked"
    assert trial(budget=1, levels_mm=[3], fixed={"rail": box(5.8, 1.7, -32, 1, .6, 1),
                                               "post": box(5.8, 1.7, -49, 1, .6, 1)})["status"] == "unresolved"


@pytest.mark.parametrize("fault", ["carrier", "several", "unknown", "target", "levels", "error"])
def test_bind_receiver_and_feed(fault):
    data = args()
    c = data["campaign"]
    route = c["routes"]["a"]
    route["obstacles"]["base"] = deepcopy(route["obstacles"]["stop"])
    route["error_mm"] = .3
    cfg = c["top_pickup"]["a"]["feed_turn"] = setup()
    JawFamily(**data)
    if fault == "target":
        del route["destination"]
    elif fault == "several":
        route["obstacles"]["base"]["bodies"] = 2
    elif fault == "levels":
        cfg["levels_mm"] = [3, 3]
    elif fault == "error":
        route["error_mm"] = .2
    else:
        cfg["receiver"] = "stop" if fault == "carrier" else "unknown"
    with pytest.raises(ValidationError):
        JawFamily(**data)
