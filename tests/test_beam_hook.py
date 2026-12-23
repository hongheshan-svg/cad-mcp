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
