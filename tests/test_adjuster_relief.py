import asyncio
import base64
import hashlib
import math

import pytest

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from test_adjuster_travel import inputs


def invoke(tool, **kw):
    return asyncio.run(server.mcp.call_tool(tool, kw)).structured_content


def test_adjuster_workflow_is_opt_in_before_specs(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=["adjuster"])
    assert plan["activities"]["suggested_tools"] == ["cad_plan_adjuster_travel", "cad_trial_adjuster_relief"]
    content = invoke("cad_get_workflow", topics=plan["topics"])
    assert "cad_trial_adjuster_relief" in str(content) and "cad_plan_adjuster_travel" in str(content)
    general = invoke("cad_plan_workflow", specs=[], activities=["axial-restraint"])
    assert "cad_trial_adjuster_relief" not in str(invoke("cad_get_workflow", topics=general["topics"]))


def test_adjuster_screening_is_available_from_mcp(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    r = invoke("cad_plan_adjuster_travel", request=inputs())
    assert r["ok"] and r["matching_codes"] == ["A"]
    assert not r["production_release"] and not r["purchase_authorized"] and not svc.sessions


@pytest.fixture
def site(tmp_path, monkeypatch, svc):
    pytest.importorskip("OCP")
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.socket_head import socket_head
    from test_module_board import _write

    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)
    cap = socket_head(10, 55, 16, 10, tip_chamfer=.5, head_chamfer=.5,
                      key_width=8, key_depth=5, key_point=2.5)
    screw = _write(tmp_path/"cap.step", cap)
    board = _write(tmp_path/"stock.step", _box(-20, 20, -80, 0, 0, 15))
    return dict(basis="synthetic assembly", board=board, float_mm=.3,
                screw=dict(part=screw, pose=matmul(translate(1., -12.15, -6.7), rotate_xyz(-90, 0, 0))),
                min_gap_mm=.2, allowance_mm=0., cutters_mm=[8., 12.], increment_mm=.5,
                min_floor_mm=10., min_web_mm=1.5, export_cutter_mm=12.)


def trial(q):
    return invoke("cad_trial_adjuster_relief", request=q)


def test_reopened_slot_is_a_replayable_trial(site, tmp_path, svc):
    result = trial(site)
    assert result["ok"], result
    assert result["initial_overlap_mm3"] > 0
    assert not result["purchase_authorized"] and not result["production_release"]
    small, ok = result["candidates"]
    assert small["issues"] == ["cutter_too_narrow"] and "trial" not in small
    assert ok["verified"] and ok["depth_mm"] == 1.5
    assert ok["center_end_mm"] == pytest.approx([1., -9.])
    assert ok["remaining_gap_mm"] == pytest.approx(.2)
    assert ok["limiting_envelope"] == "head" and ok["closest_points"]
    for pair in ok["closest_points"]:
        assert math.dist(pair["envelope_mm"], pair["board_mm"]) == pytest.approx(.2)
    f = tmp_path/"changed.step"
    f.write_bytes(base64.b64decode(ok["trial"]["step_base64"], validate=True))
    assert hashlib.sha256(f.read_bytes()).hexdigest() == ok["trial"]["sha256"]
    check = invoke("cad_compare_step_change", request=ok["change"],
                   revised=dict(file=str(f), sha256=ok["trial"]["sha256"]))
    assert check["matched"] and not svc.sessions


def test_round_end_is_closer_than_the_slot_floor(site):
    row = trial(dict(site, allowance_mm=.15))["candidates"][-1]
    assert row["verified"] and row["depth_mm"] == 2
    assert .2 <= row["remaining_gap_mm"] < .55
    assert row["remaining_gap_mm"] == pytest.approx(row["head_gap_mm"]-.15)
    assert all(pair["board_mm"][1] < row["center_end_mm"][1] for pair in row["closest_points"])


@pytest.mark.parametrize("fault", ["rod", "clear", "thin", "side", "swapped", "sha", "hole", "denied"])
def test_relief_requires_solid_stock_and_registered_screw(site, tmp_path, fault, svc):
    if fault == "rod":
        site["screw"]["pose"][2][3] = -5.
    if fault == "clear":
        site["screw"]["pose"][2][3] = -10.
    if fault == "thin":
        site["min_floor_mm"] = 14.
    if fault == "side":
        site["screw"]["pose"][0][3] = 14.
    if fault == "swapped":
        site["screw"]["pose"] = matmul(translate(1., -12., -6.7), rotate_xyz(90, 0, 0))
    if fault == "sha":
        site["screw"]["part"]["sha256"] = "0"*64
    if fault == "denied":
        svc.policy.read_allow.clear()
    if fault == "hole":
        from cadmcp.learn.slot_bridge import _box
        from cadmcp.learn.step_change import _cut_shape
        from test_module_board import _write

        site["board"] = _write(tmp_path/"pocket.step",
                               _cut_shape(_box(-20, 20, -80, 0, 0, 15), _box(3, 4, -10, -9, 7, 16)))
    r = trial(site)
    if fault in ("sha", "swapped", "denied"):
        assert r["error"]["code"] == dict(sha="CHECKS_NOT_PASSED", swapped="SPEC_INVALID",
                                           denied="POLICY_DENIED")[fault]
    elif fault in ("rod", "clear"):
        assert ("rod_clearance" if fault == "rod" else "no_relief_required") in r["issues"]
        assert not r["candidates"]
    else:
        row = r["candidates"][-1]
        assert "interrupted_stock_or_insufficient_wall" in row["issues"]
        assert not row["verified"] and "trial" not in row
