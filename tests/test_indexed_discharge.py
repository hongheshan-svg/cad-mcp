import asyncio
import math
from types import SimpleNamespace

import pytest

from cadmcp.indexed_landing import IndexedLanding
from cadmcp.indexed_pickup import IndexedPickup, bind_pickup
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.indexed_discharge import _screen
from cadmcp.learn.step_pair import _mounted
from test_guide_travel import box
from test_indexed_pickup import sample


def screen(tray, sign=1, allowance=(1, 1), toward="-Y", stroke=20):
    q = SimpleNamespace(toward=toward, stroke_mm=stroke, resolution_mm=.01, clearance_mm=1,
                        allowance_xy_mm=allowance, export_step=False, basis="test",
                        receiver=SimpleNamespace(source=SimpleNamespace(sha256="x")))
    return _screen(q, {"part": box(-2, -2, -1, 4, 4, 2)}, tray, (0, 0, sign), None)


@pytest.mark.parametrize("sign", [1, -1])
def test_both_vertical_directions_and_inner_bounds(sign):
    r = screen(box(-8, 10, 20 if sign > 0 else -23, 16, 20, 3), sign)
    assert 5.99 <= r["bypass_mm"][1] < 6
    assert 14 < r["catch_mm"][0] <= 14.01
    assert r["first_contact"]["drop_mm"] == pytest.approx(19)
    assert not r["trajectory_verified"] and not r["motion_authorized"]
    assert r["status"] == "hold" and not r["production_release"]


def test_edges_and_wrong_side_fail_closed():
    tray = box(-8, 10, 20, 16, 20, 3)
    assert screen(tray, allowance=(5, 0))["catch_mm"] is None
    assert screen(tray, toward="+Y")["catch_mm"] is None
    assert screen(tray, sign=-1)["issue"] == "release_not_above_receiver"
    assert screen(box(-8, -10, 20, 16, 40, 3))["bypass_mm"] is None


@pytest.mark.parametrize("angle", [-30., 30.])
def test_inclined_surface_first_contact_at_leading_edge(angle):
    pose = matmul(translate(-20, 0, 20), rotate_xyz(angle, 0, 0))
    tray = _mounted(box(-10, -8, 0, 20, 16, 2), pose[:3])
    r = screen(tray, toward="+X")
    assert r["slope_deg"] == pytest.approx(30)
    assert r["first_contact"]["drop_mm"] == pytest.approx(19-2*math.tan(math.radians(30)))


@pytest.mark.parametrize("feature", ["hole", "lip", "between"])
def test_trim_loops_and_obstructions(feature):
    tray = box(-8, 10, 20, 16, 20, 3)
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse

    if feature == "lip":
        tray = BRepAlgoAPI_Fuse(tray, box(2, 22, 16, 1, 1, 5)).Shape()
    else:
        tray = BRepAlgoAPI_Cut(tray, box(2, 15 if feature == "between" else 22, 19, 1, 1, 6)).Shape()
    r = screen(tray)
    if feature == "between":
        assert 20 <= screen(tray, stroke=22)["catch_mm"][0] <= 20.01
    assert r["catch_mm"] is None and r["first_contact"] is None


def inputs(tmp_path):
    route, land, pickup = sample(tmp_path)
    source = land["finish"]["fixed"]["plate"]["source"]
    pickup.update(offset_increment_mm=.3, discharge=dict(basis="test", toward="-Y", stroke_mm=40,
        receiver=dict(source=source, pose_mm=translate(118, 40, 40)), clearance_mm=.5,
        allowance_xy_mm=[.1, .1], release_above_mm=1, export_step=True))
    pickup["surface"]["pitch_trials_mm"] = []
    return route, land, pickup


def test_traverse_bound_to_actual_seating_not_hole_shift(tmp_path, monkeypatch):
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.policy import Policy

    route, land, pickup = inputs(tmp_path)
    monkeypatch.setattr(server, "_svc", CadService(Policy(tmp_path/"ws", tmp_path/"out", read_allow=[tmp_path]), []))
    response = asyncio.run(server.mcp.call_tool("cad_plan_indexed_transfer",
        dict(request=route, landing=land, pickup=pickup))).structured_content
    assert response["ok"], response.get("error")
    for item in response["pickup"]["trials"]:
        d = item["discharge"]
        assert item["offset_trial"]["second_hole_shift_x_mm"] == pytest.approx(-2.1)
        assert d["release_origin_world_mm"] == pytest.approx([118, 0, -1])
        assert d["diagnostic"]["reopened_gap_mm"] < 1e-5
        assert d["diagnostic"]["origin_world_mm"] == [0, 0, 0]
        assert d["first_contact"]["component"] == "Bottle"


def test_reject_excess_lift_and_non_rigid_registration(tmp_path):
    _, land, pickup = inputs(tmp_path)
    pickup["discharge"]["release_above_mm"] = land["lift_mm"]+1
    with pytest.raises(ValueError, match="above registered"):
        bind_pickup(IndexedPickup(**pickup), IndexedLanding(**land))
    pickup["discharge"]["receiver"]["pose_mm"][0][0] = 2
    with pytest.raises(ValueError):
        IndexedPickup(**pickup)
