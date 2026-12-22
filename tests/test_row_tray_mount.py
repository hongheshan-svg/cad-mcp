from copy import deepcopy

import pytest

from cadmcp.bridge_stock import resolve_offer
from cadmcp.receiver_bridge import ReceiverBridge
from cadmcp.tray_mount import PlaneClearance, plan_mount, tray_hardware
from test_row_bridge_stock import _offer, _spec
from test_row_receiver_bridge import _pair


def _mount():
    screws = _pair(thread="M3", head_diameter_mm=5.5, head_height_mm=3,
                   solid=dict(material="S45C", across_flats_mm=2.5, depth_mm=1.7),
                   driver_radius_mm=2.9, radial_allowance_mm=.07, recess_allowance_mm=.12,
                   min_head_cover_mm=.3, min_web_mm=2.7, min_overlap_mm=5, min_tip_reserve_mm=.9,
                   seats=[dict(depth_mm=d, pair_cost=.6) for d in (3.35, 3.8, 5)],
                   options=[dict(code=f"T{n}", length_mm=n, length_error_mm=.12, full_start_mm=1.4,
                                 tip_loss_mm=.6, root_mm=3.15, unit_cost=c, pack_size=8)
                            for n, c in ((8, .12), (10, .18), (12, .26), (20, .31))])
    return dict(tray_no="T2", basis="test", screws=screws, pitch_step_mm=4,
                land_mm=1.8, min_pitch_mm=13, max_tap_ratio=6)


def _setup():
    data = _spec(_offer("one", 12, arm_width_mm=36))
    data["post_screws"]["solid"] = dict(material="S45C", across_flats_mm=3, depth_mm=2.3)
    data["tray_mount"] = _mount()
    return data


def _trial():
    spec = resolve_offer(ReceiverBridge(**_setup()), 0)
    h = dict(shoe_size_mm=[40, 200, 11], arm_size_mm=[40, 232, 16], post_size_mm=[26, 26, 134],
             tray_pitch_mm=38)
    tray = dict(part_no="T1", parameters=dict(BaseT=7, Length=52, PadD=5, PassD=10),
                features=[dict(name="Pad"+str(i), profile=dict(center=c)) for i, c in
                          enumerate(((-7, -34), (7, -34), (0, 39)), 1)]+[dict(name="Passages")])
    loads = dict(issues=[], groups={k: dict(cases=[dict(station=1, opening_N=85, transverse_N=3)])
                                  for k in ("bottom", "top")})
    return spec, h, tray, loads


def test_tray_independent_holes_and_combined_accounting():
    spec, h, tray, loads = _trial()
    original = deepcopy(tray)
    info, post = plan_mount(spec, h, tray, 6, loads)
    assert original == tray and not info["issues"]
    assert info["sites_xy_mm"] == [[-14, 0], [14, 0]]
    shallow, seat, deep = info["seats"]
    assert "head_cover" in shallow["options"][1]["issues"]
    assert "thin_web" in deep["options"][1]["issues"]
    assert "insufficient_overlap" in seat["options"][0]["issues"]
    assert "thread_reserve" in seat["options"][-1]["issues"]
    row = info["selected"]
    assert row["code"] == "T10" and row["overlap_mm"] == 5.56 and row["grip_mm"] == 3.2
    assert row["supply"]["quantity"] == 16 and row["supply"]["required"] == 12
    assert row["combined_cost"] == 32.16 and post["selected"]["total_variable_cost"] == 25.68
    h["tray_mount"] = info
    part, bolts = tray_hardware(spec.tray_mount, h)
    assert part["part_no"] == "T10" and not info["location_verified"]
    assert [v["place"]["offset"] for v in bolts] == [[-14, 0, 167.2], [14, 0, 167.2]]
    spec.tray_mount.screws.options[1].available_packs = 1
    assert plan_mount(spec, h, tray, 6, loads)[0]["selected"]["code"] == "T12"
    spec.hardware_upper_kg = .025
    assert plan_mount(spec, h, tray, 6, loads)[1] is None


@pytest.mark.parametrize("failure", ["tray_tap_ratio", "tray_mount_pitch", "tray_passage_land", "tray_pad_land"])
def test_tray_rejects_occupied_or_unmachinable_position(failure):
    spec, h, tray, loads = _trial()
    if failure == "tray_tap_ratio":
        spec.tray_mount.max_tap_ratio = 5
    elif failure == "tray_mount_pitch":
        spec.tray_mount.min_pitch_mm = 29
    elif failure == "tray_passage_land":
        h["tray_pitch_mm"] = 19.5
    else:
        tray["features"][0]["profile"]["center"] = [-12, 0]
    info, post = plan_mount(spec, h, tray, 6, loads)
    assert info["issues"] == [failure] and not info["selected"] and not post


def test_tray_cannot_reuse_unmodified_drawing_or_post_codes():
    spec, h, tray, loads = _trial()
    tray["part_no"] = "T2"
    with pytest.raises(ValueError, match="new number"):
        plan_mount(spec, h, tray, 6, loads)
    data = _setup()
    data["tray_mount"]["screws"]["options"][0]["code"] = "S14"
    with pytest.raises(ValueError, match="distinct catalogue"):
        ReceiverBridge(**data)


def test_tray_clearance_precedes_cost_and_limits_both_depth_and_height():
    spec, h, tray, loads = _trial()
    tray["parameters"]["PadH"] = 4
    cfg = spec.tray_mount
    cfg.plane_clearance = PlaneClearance(basis="trial", required_mm=4.6, loss_mm=.15)
    info, post = plan_mount(spec, h, tray, 6, loads)
    assert not post and info["issues"] == ["no_tray_screw"]
    limits = info["head_window"]
    assert limits["plane_depth_exclusive_mm"] == 3.87
    assert limits["depth_max_mm"] == 4.18
    assert limits["head_height_exclusive_by_web_mm"] == 3.31
    assert all("tray_head_clearance" in s["issues"] for s in info["seats"][1]["options"])
    assert all("thin_web" in s["issues"] for s in info["seats"][2]["options"])
    cfg.screws.head_height_mm = 2.4
    cfg.screws.solid.depth_mm = 1.3
    cfg.screws.seats[1].pair_cost = .8
    assert plan_mount(spec, h, tray, 6, loads)[0]["selected"]["plane_gap_lower_mm"] == 4.68
    cfg.plane_clearance.required_mm = 4.68
    assert plan_mount(spec, h, tray, 6, loads)[0]["selected"]["plane_gap_lower_mm"] == 5.13
    cfg.plane_clearance.required_mm = 5.129999
    assert not plan_mount(spec, h, tray, 6, loads)[0]["selected"]
    data = _setup()
    data["tray_mount"]["plane_clearance"] = dict(basis="trial", required_mm=3.2, loss_mm=.15)
    with pytest.raises(ValueError, match="cannot relax"):
        ReceiverBridge(**data)
