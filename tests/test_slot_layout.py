from itertools import product

import anyio
import pytest
from pydantic import ValidationError

from adjustment_plate import adjustment_jobs, adjustment_request
from cadmcp import calc
from cadmcp.design_workflow import plan_workflow
from cadmcp.errors import CadError
from cadmcp.gateway.drawing_pool import DrawingJob, _prepare
from cadmcp.gateway.server import init
from cadmcp.library import Library
from cadmcp.slot_layout import SlotLayout, plan_slot_layout
from cadmcp.slot_travel import common_slot_travel
import retired_entries as retired


def request_for(**changes):
    return SlotLayout.model_validate({**adjustment_request().model_dump(), **changes})


def test_cost_after_worst_case_clearance_and_recompute_corners():
    req = adjustment_request()
    report = plan_slot_layout(req)
    assert report["selected"] == 1 and report["status"] == "trial"
    rejected, best, other = report["candidates"]
    assert rejected["reason"] == "transverse_clearance" and "feature" not in rejected
    assert best["estimated_cost"] == 79 < other["estimated_cost"]
    assert best["edge_web_mm"] == 17.3 and best["pair_web_mm"] == 14.6
    feature = best["feature"]
    assert feature["slot_length"] == 18.5 and best["overall_mm"] == 25.1
    for rod, center in zip(req.rods, feature["positions"], strict=True):
        assert center == [rod.at_mm[0], rod.at_mm[1] - 3]
        for x, y in product([-.1, .1], repeat=2):
            slot = dict(width_mm=feature["size"] - req.width_error_mm,
                        rod_diameter_mm=rod.diameter_max_mm + 2 * req.gap_mm,
                        axial_offset_mm=rod.at_mm[1] - center[1] + y, transverse_offset_mm=x,
                        center_distance_mm=feature["slot_length"] - req.pitch_error_mm)
            a, b = common_slot_travel([slot])["interval_mm"]
            assert -b <= -6 and -a >= 12
            slot["center_distance_mm"] -= req.pitch_step_mm
            a, b = common_slot_travel([slot])["interval_mm"]
            assert -b > -6 or -a < 12


def test_swap_moving_frame_and_axis():
    req = request_for(axis="x", moving="rods", rods=[dict(at_mm=(0, 3), diameter_max_mm=6)])
    row = plan_slot_layout(req)["candidates"][1]
    assert row["feature"]["slot_angle"] == 0 and row["feature"]["positions"] == [[3, 3]]
    assert row["interval_mm"] == pytest.approx([-6.2118034, 12.2118034])
    assert row["pair_web_mm"] is None


def test_shift_center_to_preserve_web_when_pitch_is_rounded_up():
    req = request_for(plate_mm=[40, 40], rods=[dict(at_mm=(0, 10), diameter_max_mm=6)],
                      tools=[dict(width_mm=8, setup_cost=0, cost_per_mm=1)],
                      pitch_step_mm=4, pitch_error_mm=0, width_error_mm=0,
                      rod_location_mm=0, slot_location_mm=0, gap_mm=0, travel_mm=[-2, 2])
    best, = plan_slot_layout(req)["candidates"]
    assert best["feature"]["positions"] == [[0, 9]]
    assert best["interval_mm"] == [-2, 4] and best["edge_web_mm"] == 5


@pytest.mark.parametrize(("points", "reason"), [
    ([(0, 0), (0, 30)], "between_slots"),
    ([(0, 0), (11.7, 0)], "between_slots"),
    ([(40, 0)], "edge_or_stroke"),
    ([(0, 42)], "edge_or_stroke"),
])
def test_no_feature_when_unbuildable(points, reason):
    req = request_for(rods=[dict(at_mm=p, diameter_max_mm=6) for p in points])
    result = plan_slot_layout(req)
    assert result["selected"] is None and result["status"] == "hold"
    assert result["candidates"][1]["reason"] == reason
    assert all("feature" not in row for row in result["candidates"])


@pytest.mark.parametrize("updates", [dict(travel_mm=(1, 2)), dict(travel_mm=(0, 0)), dict(plate_mm=[True, 2]),
                                     dict(tools=[]), dict(gap_mm=float("nan")), dict(basis="  "),
                                     dict(axis="z"), dict(pitch_step_mm=1e-30)])
def test_invalid_request(updates):
    with pytest.raises(ValidationError):
        request_for(**updates)


def test_design_scope_and_drawings():
    job = adjustment_jobs()
    plate, pin = [DrawingJob.model_validate(row) for row in job["plan"]["jobs"]]
    lib = Library.default()
    assert plan_workflow([pin.part, pin.drawing], lib)["topics"] == ["shaft", "drawing"]
    assert "slot-adjustment" not in plan_workflow([plate.part], lib)["topics"]
    result = plan_workflow([plate.part], lib, activities=["slot-adjustment"])
    assert "slot-adjustment" in result["topics"] and "motion" not in result["topics"]
    assert retired.recommended(result["activities"]) == ["cad_calc", "cad_check_slot_readback", "method/slot-layout"]
    for job in (plate, pin):
        assert not _prepare(job, 25)["findings"]


def test_mcp_plan_and_recheck(svc):
    server = retired.init(svc)
    svc.change_begin("SlotTrial")

    async def main():
        request = adjustment_request().model_dump(mode="json")
        tool = next(t for t in await server.list_tools() if t.name == "cad_plan_slot_layout")
        assert tool.annotations.read_only_hint
        report = (await server.call_tool(tool.name, {"request": request})).structured_content
        f = report["candidates"][report["selected"]]["feature"]
        params = dict(axis=request["axis"], moving=request["moving"], slots=[
            dict(axis="y", dx_mm=rod["at_mm"][0]-x, dy_mm=rod["at_mm"][1]-y,
                 width_mm=f["size"], center_distance_mm=f["slot_length"], rod_diameter_mm=rod["diameter_max_mm"])
            for rod, (x, y) in zip(request["rods"], f["positions"], strict=True)])
        args = dict(kind="directed_slot_travel", params=params)
        response = (await server.call_tool("cad_calc", args)).structured_content
        assert response["result"]["interval_mm"] == [-6.55, 12.55]
        assert svc.prepare_review(assemblies=[])["verified_calculations"] == 1

    anyio.run(main)
    for params in [{}, dict(axis="z", moving="plate", slots=[])]:
        with pytest.raises(CadError):
            calc.run("directed_slot_travel", params)
