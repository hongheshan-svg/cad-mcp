import base64
import hashlib
from types import SimpleNamespace

import pytest

from cadmcp.handoff_tools import BenchPose, HandoffTools, MountTrial, _backoff, _grip_gap, screen_handoff_tools
from cadmcp.ir.assembly_resolve import translate
from cadmcp.locknut_access import NutTurn


@pytest.mark.parametrize("hand,angle", [("right", -30), ("left", 30)])
def test_loose_nut_can_lose_engagement_even_when_seated_case_passes(hand, angle):
    turn = NutTurn(basis="test", hand=hand, backoff_deg=30)
    nut = dict(interval_mm=[-4, -1], lower_mm=3, minimum_mm=2.99)
    row = dict(projection_range_mm=[9, 10], current_meets_case=True, external_from_tip_mm=[1, 14],
               interfaces=dict(nut=nut))
    r = _backoff(turn, dict(geometry=dict(pitch_mm=1.2), cases={"loss": row}))
    assert r["delta_angle_deg"] == angle and r["axial_backoff_mm"] == pytest.approx(.1)
    assert r["cases"]["loss"]["nut_lower_mm"] == pytest.approx(2.9)
    assert not r["engagement_margin"]
    assert not _backoff(turn, dict(geometry=dict(pitch_mm=1), cases={}))["engagement_margin"]


def test_grip_signed_gap_uses_finite_handle_and_open_throat():
    q = SimpleNamespace(thickness_mm=3.2, width_mm=26, nose_mm=8, throat_mm=8, length_mm=126)
    assert _grip_gap(6.3, 0, 62, 16, q, 10.2) == pytest.approx(-11.3)
    assert _grip_gap(6.3, 180, 62, 16, q, 10.2) > 38
    assert _grip_gap(0, 0, 1, 2, q, 10.2) == pytest.approx(3.1)
    assert _grip_gap(0, 0, 121, 2, q, 10.2) == pytest.approx(1)


def test_screen_selected_setting_uses_stationary_proxy_and_world_offsets():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from test_counterhold import setup

    q, nut, scene, _ = setup(turn=dict(basis="test", hand="right", backoff_deg=30))
    tools = HandoffTools(gauges=q, stage_ends=["exit"], compare_preassembly=True,
                         withdrawals={"plus": MountTrial(basis="mock", carry_paths=["stop"],
                                                         offsets_mm=[[0, 1, 0]])},
                         export_pose=BenchPose(rod_deg=90, nut_deg=30, loose=True))
    cfg = SimpleNamespace(tool_access=tools, coupling=SimpleNamespace(cylinder_path="drive", joint_path="seat"))
    binding = dict(assembly_from_seat_mm=translate(3., 0., 0.), rod_body_index=1, nut_body_index=0)
    coupling = dict(binding=binding, geometry={}, midpoint=dict(
        geometry=dict(rod_diameter_mm=8, projection_mm=9., pitch_mm=1.25), cases={}))
    bridge = BRepPrimAPI_MakeBox(gp_Pnt(3, -12, -12), 10, 24, 24).Shape()
    solids = [scene["Plate"], nut, scene["Rod"], bridge, None]
    # In the second pose the fixed obstacle reaches the loose tool's withdrawal only.
    outside = [(dict(path=path, body_index=i, role=role), ((19., 143., 0.), (21., 145., 2.)))
               for path, i, role in [("drive", 0, "rod"), ("drive", 1, "rod"), ("seat", 0, "head"),
                                     ("stop", 0, "frame")]]

    def run():
        return screen_handoff_tools(cfg, coupling, solids, outside, {"exit": [(20, 0, 0)]}, 0, (5, 0, 0))

    r = run()
    pickup, exit_pose = r["poses"]
    assert pickup["assembly_from_seat_mm"][0][3] == 8
    assert exit_pose["assembly_from_seat_mm"][0][3] == 28
    assert "tool_obstacle_proxies" in r["issues"] and "backoff_engagement_unverified" in r["issues"]
    assert r["inventory"]["member4"]["proxy"]

    def has_pair(rows):
        return any((s["rod_deg"], s["nut_deg"]) == (90., 30.) for s in rows)

    assert has_pair(pickup["spatial_candidates"])
    assert not has_pair(exit_pose["spatial_candidates"]) and not has_pair(r["common_spatial_pairs"])
    assert has_pair(r["preassembly"]["spatial_candidates"])
    assert set(r["preassembly"]["members"]) == {"Nut", "Rod", "Bridge"}
    assert not r["preassembly"]["mounting_route_verified"]
    assert r["preassembly"]["withdrawals"]["plus"]["tool_check"] == "needs_exports"
    export = r["preassembly"]["export"]
    assert export["solid_count"] == 5 and export["seat_gap_mm"] == pytest.approx(1.25/12)
    assert hashlib.sha256(base64.b64decode(export["step_base64"])).hexdigest() == export["sha256"]
    assert set(export["gauge_gaps_mm"]) == {"NutGauge", "RodGauge"}
    assert not export["production_release"]
    row = next(p for p in exit_pose["rod"]["pairs"] if has_pair([p]))
    assert row["clearance_proven"] and row["turn"]["loose_withdrawal_neighbors"] == ["member4"]
    assert not r["motion_authorized"] and not r["purchase_authorized"] and not r["production_release"]
    tools.stage_ends = ["wrong"]
    with pytest.raises(ValueError, match="unknown tool"):
        run()
    tools.stage_ends = []
    tools.export_pose = BenchPose(rod_deg=90, nut_deg=30, group="plus")
    with pytest.raises(ValueError, match="real solids"):
        run()
    solids[4] = BRepPrimAPI_MakeBox(gp_Pnt(19, 143, 0), 2, 2, 2).Shape()
    bench = run()["preassembly"]
    assert bench["withdrawals"]["plus"]["tool_check"] == "with_carried_members"
    assert bench["export"]["solid_count"] == 6
    assert bench["export"]["seat_gap_mm"] == pytest.approx(0)
    assert "member4" in bench["export"]["member_bounds_mm"]
    # The chosen withdrawal now hits only this extra carried piece.
    solids[4] = BRepPrimAPI_MakeBox(gp_Pnt(-1, 143, 0), 2, 2, 2).Shape()
    with pytest.raises(ValueError, match="screened pair"):
        run()
    solids[1] = None
    with pytest.raises(ValueError, match="real rod"):
        run()


def test_must_select_a_tested_direction_and_a_declared_real_group():
    from cadmcp.learn.bench_export import export_bench

    pose = BenchPose(rod_deg=90, nut_deg=30, group="wrong")
    with pytest.raises(ValueError, match="screened pair"):
        export_bench(None, pose, dict(spatial_candidates=[]), {}, None)
    pytest.importorskip("OCP")
    from test_counterhold import setup
    q = setup()[0]
    with pytest.raises(ValueError, match="declared bench group"):
        HandoffTools(gauges=q, compare_preassembly=True, export_pose=pose)
    with pytest.raises(ValueError, match="loose pose"):
        HandoffTools(gauges=q, compare_preassembly=True, export_pose=dict(rod_deg=90, nut_deg=30, loose=True))


def test_reject_missing_holder_excessive_turn_or_unrelated_trial():
    pytest.importorskip("OCP")
    from test_counterhold import setup
    from test_locknut_access import gauge

    with pytest.raises(ValueError, match="two nominal"):
        HandoffTools(gauges=gauge())
    with pytest.raises(ValueError, match="two nominal"):
        HandoffTools(gauges=setup(low=dict(rod_deg=90., nut_deg=30.))[0])
    with pytest.raises(ValueError, match="exceeds"):
        HandoffTools(gauges=setup(turn=dict(basis="test", hand="left", backoff_deg=31))[0])
