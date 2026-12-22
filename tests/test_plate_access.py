import asyncio
from pathlib import Path

import pytest

from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService
from cadmcp.ir.assembly_resolve import translate
from cadmcp.plate_access import PlateAccess, fit_order, head_conflicts
from cadmcp.plate_installation import PlateInstallation
from cadmcp.policy import Policy
from test_plate_installation import sample  # noqa: F401


def driver(radius, end, withdrawal):
    return dict(start_mm=0, bands=[dict(radius_mm=radius, end_mm=end)], withdrawal_mm=withdrawal)


def task(**overrides):
    def kit(name, tool):
        return dict(code=name, basis=name, drivers={"X": tool, "Y": tool})

    values = dict(basis="fixture", heads={k: dict(radius_mm=4, height_mm=4) for k in ("X", "Y")},
                  kits=[kit("short", driver(5, 1, 5)), kit("long", driver(5, 5, 5)),
                        kit("engaged", driver(5, 4, 2))], resolution_mm=.01)
    return PlateAccess(**dict(values, **overrides))


def test_head_order_uses_continuous_strokes_and_separates_service():
    axes = [dict(center_mm=(x, 0), head_radius_mm=4, head_height_mm=5) for x in (0, 12)]
    narrow = [(0, 4, 6), (6, 14, 12)]
    wide = [(0, 12, 8)]
    assert not head_conflicts(axes, .2)
    assert fit_order(axes, [narrow, wide], .2) == dict(before=[(1, 0)], cycle=[], order=[1, 0])
    cycle = fit_order(axes, [wide, wide], .2)
    assert not cycle["order"] and cycle["cycle"][0] == cycle["cycle"][-1]
    assert head_conflicts(axes, 4)


@pytest.mark.parametrize("required", [False, True])
def test_later_members_cannot_waive_independent_access(tmp_path, sample, required):
    req, _, setup = sample
    setup["members"][1]["pose"] = translate(10, 1, -13)[:3]
    api = init(CadService(Policy(tmp_path/"ws", tmp_path/"hold", read_allow=[tmp_path]), []))
    access = task(later_members=["Wall"], require_in_place=required)
    args = dict(request=req.model_dump(mode="json"), installation=setup, access=access.model_dump(mode="json"))
    out = asyncio.run(api.call_tool("cad_plan_plate_access", args)).structured_content
    assert out["selected_trial"] == "Plate" and out["trial_steps"]
    first = out["trials"][0]
    assert first["reference_tool_holds"] == ["tool_obstruction"] and not first["holds"]
    plan = first["access"]
    assert plan["feasible_kits"] == (["short"] if required else ["short", "long"])
    assert plan["kits"]["short"]["independent_in_place_clear"]
    long = plan["kits"]["long"]
    assert not long["independent_in_place_clear"] and long["fastening_stage_clear"]
    assert long["obstructions"][0]["member"] == "Wall"
    assert "insufficient_withdrawal" in plan["kits"]["engaged"]["holds"]
    assert not plan["kits"]["engaged"]["independent_in_place_clear"]
    # The 5 mm seated body clears; sweeping its 5 mm withdrawal hits the wall at 8 mm.
    limit = plan["axes"][0]["reference_limit"]
    assert limit["clear_to_mm"] < 7.9 <= limit["blocked_at_mm"]+.00001
    assert limit["blocked_at_mm"]-limit["clear_to_mm"] <= .01
    assert plan["axes"][1]["reference_limit"]["blocked_at_mm"] is None
    assert not plan["selection_review"]["preferred"] and not out["production_release"]


def test_no_kit_blocks_export_and_head_stays_installed(sample):
    from cadmcp.learn.plate_installation import review_installation

    req, spec, setup = sample
    setup["members"][1]["pose"] = translate(10, 1, -8)[:3]
    access = task(later_members=["Wall"], require_in_place=False)
    out = review_installation(req, spec, PlateInstallation(**setup), lambda ref: Path(ref.file).read_bytes(),
                              True, access=access)
    assert out["trials"][0]["holds"] == ["no_feasible_kit"]
    assert not out["trial_steps"] and "assembly_step" not in out
    assert "installed_head" in out["trials"][0]["access"]["kits"]["short"]["holds"]
    with pytest.raises(ValueError, match="non-support"):
        task(later_members=["Seat"]).validate_scene(req, PlateInstallation(**setup))


def test_no_missing_or_discontinuous_driver():
    with pytest.raises(ValueError, match="every kit"):
        task(kits=[dict(code="X", basis="fixture", drivers=dict(X=driver(4, 6, 1)))])
    with pytest.raises(ValueError, match="increasing"):
        task(kits=[dict(code="X", basis="fixture", drivers=dict(X=dict(driver(4, 6, 1), start_mm=6)))])
