import asyncio
import base64
import hashlib
import math

import pytest

from cadmcp.beam_hook import BeamHook, plan_beam_hook
from cadmcp.gateway import server
from cadmcp.gateway.checked_build import CheckedBuild
from cadmcp.learn.beam_hook import export_trial
from test_beam_hook import setup_case


def case(**changes):
    return {**setup_case(), "fastener": dict(code="SHCS-M6x16", tip_gaps_mm=[2, 8]), **changes}


def plan(**changes):
    return plan_beam_hook(BeamHook.model_validate(case(**changes)))


def test_registered_screws_and_last_tool_access():
    report = plan(web_trials_mm=[10])
    assert not report["holds"] and not report["web_trials"][0]["holds"]
    assert not report["motion_authorized"] and not report["purchase_authorized"]
    rows = CheckedBuild(change_id="test", dry_run=True, steps=report["trial_steps"]).steps
    asm = rows[4].spec
    assert len(asm.mounting_sites) == 4 and len(asm.components) == 10
    assert all(c.source == "lib:SHCS-M6x16" for c in asm.components[-4:])
    assert asm.mounting_sites[-1].inward == (0, -1, 0)
    assert asm.mounting_sites[-1].drill_diameter_mm == 5
    assert asm.mounting_sites[-1].clearance_diameter_mm == 6.6
    assert rows[4].expect.bbox_mm[1] == 204
    install = report["installation"]
    assert install["radial_gap_mm"] == pytest.approx(.3)
    short, long = install["options"]
    assert short["candidate_orders_mm"] == [[20, 70]] and short["drive_mm"] == 18
    assert short["opposite_gap_mm"] == 82 and short["reverse_head_margin_mm"] == -4
    assert long["candidate_orders_mm"] == [[20, 70], [70, 20]]
    assert long["reverse_head_margin_mm"] == 2 and long["drive_mm"] == 24
    assert not install["thread_verified"] and not install["native_file_verified"]


@pytest.mark.parametrize(("kwargs", "hold"), [
    (dict(tool_depth_mm=141.8), "front_feed"),
    (dict(install_clearance_mm=.3), "screw_clearance"),
    (dict(bolt_x_mm=[20, 36], edge_web_mm=6), "adjacent_head"),
    (dict(bolt_x_mm=[5, 60], edge_web_mm=1), "head_seat")])
def test_no_installation_on_contact(kwargs, hold):
    result = plan(**kwargs)
    assert hold in result["holds"] and not result["trial_steps"]


@pytest.mark.parametrize("kwargs", [dict(grip=None), dict(grip={**setup_case()["grip"], "extra_mm": 1}),
                                     dict(screw="M5"), dict(fastener=dict(code="SHCS-M6x20", tip_gaps_mm=[2]))])
def test_incompatible_stack(kwargs):
    with pytest.raises(ValueError):
        plan(**kwargs)


def test_step_intersections_separate_from_actual_threads():
    pytest.importorskip("OCP")
    response = asyncio.run(server.mcp.call_tool("cad_plan_beam_hook", dict(request=case(), export_step=True)))
    result = response.structured_content
    assert result["ok"] and not result["production_release"]
    trial = result["trial_step"]
    assert hashlib.sha256(base64.b64decode(trial["step_base64"])).hexdigest() == trial["sha256"]
    assert trial["solid_count"] == 10 and len(trial["pairs"]) == 45
    assert sorted(v["qty"] for v in trial["bom"]) == [1, 1, 2, 2, 4]
    pending = trial["unresolved_thread_overlaps"]
    assert len(pending) == 4 and not trial["thread_verified"]
    assert sum(p["overlap_mm3"] > 0 for p in trial["pairs"]) == 4
    for pair in pending:
        assert pair["overlap_mm3"] == pytest.approx(math.pi*22)


@pytest.mark.parametrize("offset", [True, False])
def test_shifted_screw_or_reversed_axis_cannot_hide_inside_pilot(offset):
    pytest.importorskip("OCP")
    request = BeamHook.model_validate(case())
    steps = plan_beam_hook(request)["trial_steps"]
    mount = steps[4]["spec"]["components"][-1]["place"]
    if offset:
        mount["offset"][0] += .05
    else:
        mount["rotate"][0] *= -1
    with pytest.raises(ValueError, match="off station"):
        export_trial(request, steps)
