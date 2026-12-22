import math

import pytest

from cadmcp.indexed_mount import IndexedMount, plan_indexed_mount
from cadmcp.indexed_joint import _bounds, _segment
from test_indexed_mount import example


def hardware(sites=("A", "B")):
    def end(d, h, tool):
        return dict(bearing_min_mm=8.2, relief_max_mm=5.6, diameter_max_mm=d, height_mm=h,
                    height_error_mm=.12, tool_diameter_mm=tool, extra_axial_mm=7.)

    options = {}
    for side in ("plate", "valve"):
        for L in (35, 40, 45):
            options[f"{side}{L}"] = dict(basis="nominal M5 trial only", safety="unknown", residual_risk=1,
                                        head_on=side, length_mm=L, length_error_mm=.25,
                                        first_full_max_mm=12., tip_loss_max_mm=1.)
    return dict(basis="M5 candidate envelopes only, unverified", cost_basis="no quote",
                interface_confirmed=False, thread_confirmed=False, valve_grip_mm=22., valve_grip_error_mm=.25,
                valve_opening_max_mm=5.6, valve_land_min_mm=10., plate_thickness_error_mm=.15, plate_edge_loss_mm=.5,
                washer_thickness_mm=1.2, washer_thickness_error_mm=.12, washer_bore_min_mm=5.3, washer_bore_max_mm=5.5,
                washer_relief_max_mm=5.6, washer_runout_mm=.06, shank_min_mm=4.8, head=end(8.7, 5., 10.),
                nut=end(9.4, 4.7, 14.), nut_thread_loss_mm=.8, min_full_thread_mm=3.2, min_tail_mm=1.2,
                max_tail_mm=5.2, socket_depth_mm=6.2, min_band_mm=.6, tool_gap_mm=.3,
                rooms={s: dict(plate=dict(radial_mm=12., axial_mm=60.), valve=dict(radial_mm=12., axial_mm=60.))
                       for s in sites}, options=options)


def case():
    return example(fastening=hardware())


def test_adjusted_arm_and_unverified_options():
    r = plan_indexed_mount(case())
    assert not r["issues"] and r["status"] == "hold" and not r["production_release"]
    joint = r["fastening"]
    assert joint["geometry_only"] == ["plate40", "valve40"]
    assert joint["count"] == 4 and not joint["review"]["preferred"]
    assert not joint["purchase_authorized"] and "verified_bolt_and_nut_threads" in r["pending"]
    assert "short" in joint["options"]["plate35"]["issues"]
    assert "long" in joint["options"]["valve45"]["issues"]
    row = joint["options"]["plate40"]
    assert row["length_interval_mm"] == pytest.approx([37.99, 40.21])
    assert row["tail_mm"] == pytest.approx([3.21, 4.99])
    assert row["usable_nut_thread_mm"] == pytest.approx(3.78)
    assert row["sides"]["plate"]["depth_mm"] == pytest.approx(53.69)
    assert joint["washer"]["play_mm"] == pytest.approx(.41)
    assert r["plate"]["part"]["parameters"]["ArmHalf"] == 26.
    size = r["candidates"][1]
    assert size["original_half_mm"] < size["required_half_mm"] <= 26
    assert size["min_lip_mm"] == min(s["lip_mm"] for s in joint["washer"]["tracks"])
    assert all(t["edge_gap_mm"] >= .06 and t["supported_area_lower_mm2"] > 0
               for t in joint["washer"]["tracks"])


def test_washer_shift_and_geometry_limits():
    q = case()
    q["fastening"]["shank_min_mm"] = 4.2
    r = plan_indexed_mount(q)
    assert not r["plate"] and all("washer_lip" in c["issues"] for c in r["candidates"])
    r = plan_indexed_mount(dict(case(), arm_width_limit_mm=51.))
    assert not r["plate"] and all("arm_width" in c["issues"] for c in r["candidates"])


def test_continuous_bounds_and_segment_lower_limit():
    q = IndexedMount.model_validate(case())
    bounds = _bounds(q, dict(home_mm=[13., 48.], radius_mm=12.))
    assert bounds[0] == pytest.approx(13.)
    assert bounds[1] == pytest.approx(25.-12*math.cos(math.radians(6)))
    assert _segment(3., 3.) == 0 and _segment(3., 4.) == 0
    assert _segment(3., 0.) == pytest.approx(4.5*math.pi)
    assert _segment(2., 1.) == pytest.approx(4*math.pi/3-math.sqrt(3))


def test_withdrawal_and_other_station():
    q = case()
    q["fastening"]["rooms"]["B"]["plate"]["axial_mm"] = 45.
    joint = plan_indexed_mount(q)["fastening"]
    assert joint["geometry_only"] == ["valve40"]
    assert joint["options"]["plate40"]["sides"]["plate"]["axial_margin_mm"]["B"] < 0
    q["fastening"]["rooms"]["A"]["plate"]["radial_mm"] = 7.
    r = plan_indexed_mount(q)
    assert r["issues"] == ["no_common_fastening"]
    assert "plate_radial" in r["fastening"]["options"]["valve40"]["issues"]


def test_fixed_and_co_rotating_obstacles():
    q = case()
    # At home this box clears both tool columns. At the negative stop it
    # covers the first fixed-frame corridor, but a co-rotating part stays clear.
    box = dict(co_rotates=False, low_mm=[-68., 103.5, 9.], high_mm=[-66., 104.5, 10.])
    q["fastening"]["rooms"]["A"]["neighbors"] = {"guard": box}
    r = plan_indexed_mount(q)["fastening"]
    assert not r["geometry_only"] and r["unchecked_stations"] == ["B"]
    assert [(v["face"], v["slot"]) for v in r["corridors"] if v["unresolved"]] == [("plate", 1)]
    box["co_rotates"] = True
    r = plan_indexed_mount(q)["fastening"]
    assert r["geometry_only"] and min(v["gap_lower_mm"] for v in r["corridors"]) > 0
    box["low_mm"][2] = 10.
    with pytest.raises(ValueError):
        plan_indexed_mount(q)


def test_mid_arc_obstacle_and_stack_uncertainty():
    q = case()
    q["pivot_mm"] = [25., 91.]
    q["fastening"]["rooms"]["A"]["neighbors"] = {
        "shelf": dict(co_rotates=False, low_mm=[-85., 90., -82.6], high_mm=[-83.2, 92., -82.1])}
    r = plan_indexed_mount(q)
    assert all(p["holes_mm"][0][0]-12 > -83.2 for p in (r["poses"][0], r["poses"][2]))
    assert any(t["face"] == "valve" and t["unresolved"] == ["shelf"] for t in r["fastening"]["corridors"])


@pytest.mark.parametrize("change, issue", [
    (dict(socket_depth_mm=5.2), "socket"), (dict(min_full_thread_mm=3.9), "complete_thread"),
    (dict(valve_land_min_mm=6.8), "valve_band"), (dict(washer_bore_min_mm=5.05), "washer_passage"),
    (dict(valve_grip_mm=19.5), "long"), (dict(valve_grip_mm=24.5), "short")])
def test_unfit_limits(change, issue):
    q = case()
    q["fastening"].update(change)
    r = plan_indexed_mount(q)
    assert issue in r["fastening"]["options"]["plate40"]["issues"]
    assert not r["fastening"]["review"]["preferred"]


@pytest.mark.parametrize("change", [dict(rooms={}), dict(shank_min_mm=5.1), dict(washer_bore_max_mm=5.1),
                                    dict(plate_thickness_error_mm=8.), dict(washer_thickness_error_mm=1.2),
                                    dict(valve_opening_max_mm=4.), dict(valve_land_min_mm=5.5)])
def test_incoherent_data(change):
    q = case()
    q["fastening"].update(change)
    with pytest.raises(ValueError):
        plan_indexed_mount(q)


def test_verified_comparison_requires_data_and_obeys_priorities():
    q = case()
    j = q["fastening"]
    j["interface_confirmed"] = True
    for o in j["options"].values():
        o.update(safety="pass", total_cost_minor=100, manufacturing_difficulty=2, installation_difficulty=2)
    a, b = j["options"]["plate40"], j["options"]["valve40"]
    a["total_cost_minor"] = 20
    a["residual_risk"] = 2

    def review():
        return plan_indexed_mount(q)["fastening"]["review"]

    assert not review()["preferred"]
    j["thread_confirmed"] = True
    assert review()["preferred"] == ["valve40"]
    a["residual_risk"] = 1
    assert review()["preferred"] == ["plate40"]
    a["total_cost_minor"] = 100
    b["manufacturing_difficulty"] = 1
    assert review()["preferred"] == ["valve40"]
    a["manufacturing_difficulty"] = 1
    a["installation_difficulty"] = 1
    assert review()["preferred"] == ["plate40"]
    a["total_cost_minor"] = None
    assert review()["status"] == "incomplete_comparison"
    a["safety"] = "fail"
    assert review()["preferred"] == ["valve40"]
    del j["rooms"]["B"]
    with pytest.raises(ValueError, match="every mounting station"):
        plan_indexed_mount(q)
