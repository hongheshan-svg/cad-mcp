import base64
import hashlib
import math

import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway.step_change import review_radial_seat
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.radial_seat import RadialSeat, radial_trial

pytest.importorskip("OCP")


def geometry():
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from cadmcp.learn.channel_export import _solid
    from test_guide_travel import box

    bar = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(-12, 0, 0), gp_Dir(1, 0, 0)), 9, 24).Shape()
    flat = BRepAlgoAPI_Cut(bar, box(-15, -12, 8, 30, 24, 5)).Shape()
    drill = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 2.6, 12).Shape()
    return _solid(BRepAlgoAPI_Cut(flat, drill).Shape())


def setup_seat(tmp_path, svc):
    svc.policy.read_allow.append(tmp_path)
    path = tmp_path/"shaft.step"
    path.write_bytes(_roundtrip({"shaft": geometry()})[1])
    return RadialSeat(original=dict(file=str(path), sha256=_sha256(path)), basis="test",
                      axis_center_mm=(0, 0, 0), outward="+Z", bar_radius_mm=9, flat_offset_mm=8,
                      inner_radius_mm=3, outer_radius_mm=4.25, edge_budget_mm=.1,
                      tap_depth_mm=6., projection_mm=3.3, tip_reserve_mm=1.2, tool_diameter_mm=10.,
                      depth_step_mm=.04, max_cut_mm=.3)


def test_ring_on_round_bar_is_cut_and_remeasured(tmp_path, svc):
    q = setup_seat(tmp_path, svc)
    out = review_radial_seat(svc.policy, q)
    assert out["original_ring"]["unsupported_mm2"] == pytest.approx(2*(4.25**2*math.atan(.25) - 4.25), abs=1e-6)
    assert out["candidate"]["depth_mm"] == pytest.approx(.16)
    assert out["status"] == "trial_only", out
    assert out["trial_ring"]["full_area"]
    trial = out["trial"]
    assert hashlib.sha256(base64.b64decode(trial["step_base64"])).hexdigest() == trial["sha256"]
    assert not out["production_release"] and not out["thread_verified"]


def test_no_change_registration_and_limits(tmp_path, svc):
    q = setup_seat(tmp_path, svc)
    q.tap_depth_mm = 4.4
    assert "tap_reserve" in radial_trial(q)["reasons"]
    q.tool_diameter_mm = 8.5
    assert "tool_too_small" in radial_trial(q)["reasons"]
    q.tap_depth_mm = 6.
    q.tool_diameter_mm = 10.
    q.outward = "-Z"
    assert radial_trial(q)["change"]["edits"][0]["tool"]["span_mm"] == pytest.approx([-10, -7.84])
    assert "flat_registration" in review_radial_seat(svc.policy, q)["reasons"]
    q.outward = "+Z"
    q.outer_radius_mm = 3.9
    out = review_radial_seat(svc.policy, q)
    assert out["status"] == "no_cut_indicated" and out["change"] is None


def test_failed_material_balance_never_returns_a_trial(tmp_path, svc, monkeypatch):
    from cadmcp.learn import step_change

    def fail(*args, **kwargs):
        raise ValueError("inconsistent material operation")

    monkeypatch.setattr(step_change, "_replay", fail)
    out = review_radial_seat(svc.policy, setup_seat(tmp_path, svc))
    assert out["status"] == "hold" and "step_replay" in out["reasons"] and "trial" not in out
