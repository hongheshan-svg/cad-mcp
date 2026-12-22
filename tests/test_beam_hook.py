import asyncio
import base64
import hashlib
import math

import pytest

from cadmcp.beam_hook import BeamHook, plan_beam_hook
from cadmcp.design_workflow import plan_workflow
from cadmcp.gateway import server
from cadmcp.gateway.checked_build import CheckedBuild
from cadmcp.library import Library
from test_landing_stand import example


def setup_case():
    stand = example()
    stand.update(decks_mm=[10], web_mm=8)
    return dict(stand=stand, basis="trial", beam_setback_mm=12, beam_width_mm=40, underside_mm=40,
                back_flat_top_mm=5, back_flat_bottom_mm=35, back_gap_mm=1, under_gap_mm=1, lip_top_mm=10,
                lip_width_mm=8, bridge_depth_mm=16, thickness_mm=6, ear_length_mm=90,
                ear_bottom_mm=102, bolt_x_mm=[20, 70], bolt_down_mm=78, screw="M6", edge_web_mm=8,
                install_drop_mm=38, install_clearance_mm=.2, tool_radius_mm=12, tool_depth_mm=60,
                grip=dict(basis="assumed", length_mm=16, extra_mm=0, loss_mm=1, minimum_mm=6.75,
                          outside_limit_mm=10))


def plan(**changes):
    return plan_beam_hook(BeamHook.model_validate({**setup_case(), **changes}))


def test_workflow_and_load():
    workflow = plan_workflow([], Library.default(), activities=["beam-hook"])
    assert "motion#可拆梁钩与工具空间" in workflow["topics"]
    assert "cad_plan_beam_hook" in workflow["activities"]["suggested_tools"]
    result = plan()
    assert result["status"] == "hold" and not result["holds"]
    assert not any(result[k] for k in ("production_release", "motion_authorized", "purchase_authorized"))
    assert result["grip"]["effective_mm"] == 7 and result["grip"]["protrusion_mm"] == 2
    c = result["checks"]["case"]
    lift = 10*200/300
    assert c["rear_hold_down_N"] == pytest.approx(lift)
    moment = 10*(78-10)+lift*(61+45)
    assert c["bolt_shear_bound_N"] == pytest.approx(math.hypot(5, lift/2+moment/50))
    assert c["lip_nominal_MPa"] == pytest.approx(6*10*31/(6*8**2))
    assert result["drop_limits_mm"] == pytest.approx([30.2, 51.8])
    checked = CheckedBuild(change_id="test", dry_run=True, steps=result["trial_steps"])
    assert len(checked.steps) == 10 and len(checked.steps[4].spec.components) == 6
    assert all(s.spec.title_block["designer"] == "AI" for s in checked.steps[5:])


def test_reopened_hook_step():
    pytest.importorskip("OCP")
    response = asyncio.run(server.mcp.call_tool("cad_plan_beam_hook", dict(request=setup_case(), export_step=True)))
    r = response.structured_content
    assert r["ok"]
    trial = r["trial_step"]
    assert hashlib.sha256(base64.b64decode(trial["step_base64"])).hexdigest() == trial["sha256"]
    assert trial["solid_count"] == 6 and len(trial["pairs"]) == 15
    assert sorted(v["qty"] for v in trial["bom"]) == [1, 1, 2, 2]
    for end in ("A", "B"):
        for wall, tab in zip(trial["bores_x_z_d_mm"]["Side"+end], trial["bores_x_z_d_mm"]["Hook"+end]):
            assert wall[:2] == pytest.approx(tab[:2]) and wall[2] == 5 and tab[2] > 6


def test_web_change_shifts_hook_without_releasing_or_reusing_old_rows():
    r = plan(web_trials_mm=[6, 10])
    small, large = r["web_trials"]
    assert small["grip"]["effective_mm"] == 5 and "screw_grip" in small["holds"]
    assert any(f["rule"] == "R005" for f in small["findings"])
    assert large["grip"]["effective_mm"] == 9 and not large["holds"]
    assert small["profile_center_offset_mm"]-large["profile_center_offset_mm"] == 4
    assert r["trial_steps"][2]["spec"]["parameters"]["Thickness"] == 8


def test_adjacent_tool_and_grip_limits():
    req = setup_case()
    req["grip"]["outside_limit_mm"] = 2
    result = plan(grip=req["grip"], tool_depth_mm=172)
    assert {"tool_depth", "screw_grip"} <= set(result["holds"])
    assert not result["trial_steps"]


@pytest.mark.parametrize(("changes", "reason"), [
    (dict(install_drop_mm=30.2), "pass_under"), (dict(install_drop_mm=52), "above_base"),
    (dict(under_gap_mm=.2), "under_beam"), (dict(tool_radius_mm=55), "tool_swing"),
    (dict(edge_web_mm=18), "hole_ligament"), (dict(lip_width_mm=.5), "nominal_bending")])
def test_rejection(changes, reason):
    r = plan(**changes)
    assert reason in r["holds"] and not r["trial_steps"]


@pytest.mark.parametrize("change", [dict(lip_top_mm=0), dict(bolt_x_mm=[70, 20]),
                                     dict(web_trials_mm=[8]), dict(thickness_mm=100), dict(ear_length_mm=400)])
def test_invalid(change):
    with pytest.raises(ValueError):
        plan(**change)
