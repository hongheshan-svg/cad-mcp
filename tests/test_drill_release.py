import math

import pytest

from cadmcp.drill_route import DrillRoute
from cadmcp.ir import AssemblySpec, DrawingSpec
from test_arm_mount import mounted
from test_drill_arm import design, screen
from test_drill_route import bound
from test_drill_side import restrained
from test_drill_unload import handoff


def retract(*, travel=2.5, forward=3.5, **options):
    row = mounted()
    row["contacts"]["edges"] = restrained(stops_x_mm=[-18, 14.75], size_mm=2.5, depth_mm=10.5, area_min_mm2=3.5,
                                          mean_limit_mpa=12)["contacts"]["edges"]
    release = {}
    for name, x, y in [("StopA", -18, -18.25), ("StopB", 14.75, -18.25), ("StopX", -24.25, 4.25),
                       ("PushX", 24.25, -.75), ("PushY", -3, 18.25)]:
        row["bounds"][name] = bound(x-2, y-2, x+2, y+2, -8.5)
        release[name] = dict(stroke_mm=forward if name == "PushY" else travel, error_mm=.1, bottom_mm=-13.5)
    row["unload"] = handoff(edge_release=release, **options)["unload"]
    return row


def compare(**rows):
    base = design(draw=True).model_dump()
    base["loads"]["side"] = dict(force_abs_n=[2, 3], torque_abs_nmm=30, max_depth_mm=11)
    return screen(DrillRoute(**(base | dict(setups=rows))))


def test_open_and_exit_move_seat_with_arm_and_rebase_mounting_sites():
    r = compare(a=retract())
    assert r["comparison"]["preferred"] == ["a"]
    arm = r["setups"]["a"]["fixture"]["arm"]
    env = arm["unload"]
    assert env["floor_sources"] == env["exit_sources"] == ["PushY"]
    assert env["required_exit_y_mm"] == 41.55
    assert env["edge_release"]["StopX"]["min_stroke_mm"] == 1.55
    trial = r["fixture_trial"]
    poses = trial["unload_poses"]
    assert set(poses) == {"Open", "Lift", "Exit"}
    closed = {c["id"]: c["place"]["offset"] for c in trial["assembly"]["components"]}
    for name, pose in poses.items():
        asm = AssemblySpec(**pose["assembly"])
        sheet = DrawingSpec(**pose["drawing"])
        assert sheet.model == asm.name and sheet.title_block["designer"] == "AI"
        assert not pose["production_release"] and len(asm.components) == len(closed) == 15
        delta = {c.id: [a-b for a, b in zip(c.place.offset, closed[c.id])] for c in asm.components}
        assert delta["Pad3"] == [0, 0, 0]
        assert delta["Seat1"] == delta["Arm1"] == delta["Tip1"] == [0, 0, 9]
        assert delta["StopA"] == delta["StopB"] == [0, -2.5, 0]
        assert delta["StopX"] == [-2.5, 0, 0] and delta["PushX"] == [2.5, 0, 0] and delta["PushY"] == [0, 3.5, 0]
        assert delta["Workpiece"] == [0, 50 if name == "Exit" else 0, 0 if name == "Open" else 5.7]
        assert len(asm.mounting_sites) == 4
        assert all(s.entry_mm[2] == 26 for s in asm.mounting_sites)
    assert trial["assembly"]["mounting_sites"][0]["entry_mm"][2] == 17


def test_retraction_checks_mid_sweep_overtravel_and_held_extent():
    obstruction = retract(travel=12, park_mm=[60, 11])
    obstruction["bounds"]["post"] = bound(31, -3, 32, -1, -6)
    blocked = retract(park_mm=[38.2, -.75])
    cheap = retract(travel=math.nextafter(1.55, 0))
    for row in (obstruction, blocked, cheap):
        row["total_cost_minor"] = 1
    r = compare(a=retract(travel=1.55), post=obstruction, park=blocked, short=cheap)
    assert r["comparison"]["preferred"] == ["a"]

    def release(key):
        return r["setups"][key]["fixture"]["arm"]["unload"]["edge_release"]["PushX"]

    assert release("a")["margin_mm"] == 0
    assert release("post")["obstacles"] == ["post"]
    assert release("park")["issues"] == ["park_footprint"]
    assert release("park")["park_margin_mm"] == pytest.approx(38.2-26.25-2.6-9.5)
    assert release("short")["issues"] == ["release_distance"]
    assert all("visits" not in r["setups"][k] for k in ("post", "park", "short"))


def test_exit_uses_furthest_held_edge_and_ignores_only_fully_clear_forward_stop():
    r = compare(a=retract(exit_y_mm=41.55), short=retract(exit_y_mm=41.54), far=retract(forward=52))
    assert r["status"] == "tied" and r["comparison"]["preferred"] == ["a", "far"]
    assert "fixture_trial" not in r and "sweep_trial" not in r
    a, short, far = [r["setups"][k]["fixture"]["arm"]["unload"] for k in ("a", "short", "far")]
    assert a["exit_margin_mm"] == 0
    assert short["issues"] == ["exit_distance"]
    assert "PushY" not in far["floor_sources"] and far["min_lift_mm"] < a["min_lift_mm"]


def test_release_requires_full_scope_and_vertical_coverage():
    row = retract()
    row["unload"].pop("edge_release")
    with pytest.raises(ValueError, match="every setup"):
        compare(a=row, b=retract())
    row = retract()
    row["unload"]["edge_release"].pop("StopA")
    with pytest.raises(ValueError, match="all five"):
        compare(a=row)
    row = retract()
    row["unload"]["edge_release"]["PushY"]["bottom_mm"] = -11.8
    with pytest.raises(ValueError, match="bottom"):
        compare(a=row)
