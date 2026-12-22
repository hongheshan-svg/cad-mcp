"""Slot joint selection, placement search and witness checks."""
import math

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.design_workflow import plan_workflow
from cadmcp.gateway.drawing_pool import DrawingJob, _prepare
from cadmcp.gateway.server import init
from cadmcp.library import Library
from cadmcp.slot_joint import SlotJoint, plan_slot_joint
from slot_clamp_fixture import clamp_jobs, joint_request


def request(**overrides):
    data = joint_request().model_dump(mode="json")
    data["relocation"] = None
    return SlotJoint.model_validate({**data, **overrides})


def result_for(req, code="Compact", index=1):
    row, = [r for r in plan_slot_joint(req)["combinations"]
            if r["code"] == code and r["layout_index"] == index]
    return row


def test_joint_selects_only_after_combined_constraints():
    req = joint_request()
    report = plan_slot_joint(req)
    assert report["status"] == "trial" and report["production_release"] is False
    assert not any(r["feasible"] for r in report["initial_combinations"])
    assert report["initial_combinations"][5]["clearances"]["zone_web"]["gap_mm"] == 2.55
    assert [a["feasible"] for a in report["attempts"]] == [False, False, True]
    assert report["evaluated_zones"][0]["at_mm"] == [-12, -24]
    assert req.zones[0].at_mm == (-15, -24)
    passed, = [r for r in report["combinations"] if r["feasible"]]
    assert passed == report["combinations"][report["selected"]]
    assert passed["code"] == "Compact" and passed["estimated_cost"] == 87
    assert passed["axial"]["projection_min_mm"] == 7.8
    assert passed["axial"]["projection_max_mm"] == 8.2
    assert passed["axial"]["thread_margin_min_mm"] == 3.7
    assert passed["clearances"]["post"]["gap_mm"] == 3.9
    assert passed["side_area_lower_mm2"] == pytest.approx(5.868236852)
    assert [r["failures"] for r in report["combinations"][:6]] == [
        ["post"], ["insufficient_projection"], ["thread_depth_exceeded"],
        ["side_support"], ["post"], []]
    assert report["combinations"][-1]["failures"] == ["side_support"]
    fixed = plan_slot_joint(request(zones=report["evaluated_zones"]))
    assert fixed["combinations"] == report["combinations"]


def test_candidate_screen_finds_midstroke_conflict_and_distinguishes_tool():
    req = request(zones=[dict(name="post", kind="post", at_mm=(-12, -24), diameter_max_mm=12, location_mm=.05)])
    wide = result_for(req, "Wide")["clearances"]["post"]
    assert wide == dict(rod_index=0, other="post", travel_mm=7, gap_mm=-.5, required_mm=.25)
    for shift in (-6, 0, 3, 12):
        assert math.hypot(15, shift-7) > 6 + 18.8/2
    assert result_for(req, "Socket")["clearances"]["post"]["gap_mm"] == -1.1
    zone = req.zones[0].model_dump()
    opening = request(zones=[dict(zone, kind="opening")])
    assert result_for(opening, "Socket")["feasible"]
    assert result_for(opening, "Wide")["failures"] == ["opening"]


def test_no_unrequested_relocation_or_false_recovery():
    data = joint_request().model_dump(mode="json")
    for move in (None, dict(data["relocation"], max_steps=2)):
        report = plan_slot_joint(request(relocation=move))
        assert report["selected"] is None and report["status"] == "hold"
        assert report["evaluated_zones"] == data["zones"]
        assert len(report["attempts"]) == (2 if move else 0)
    data["zones"][0]["at_mm"] = [-10, -24]
    assert not plan_slot_joint(SlotJoint.model_validate(data))["attempts"]


def test_zone_pair_and_edge_cannot_be_bypassed_by_search():
    data = joint_request().model_dump(mode="json")
    data["zones"].append(dict(name="other", kind="opening", at_mm=(0, -24), diameter_max_mm=6, location_mm=.1))
    result = plan_slot_joint(SlotJoint.model_validate(data))
    assert result["status"] == "hold" and "zone_pair" in result["attempts"][-1]["failures"]
    data["zones"][1]["at_mm"] = [47, 0]
    result = plan_slot_joint(SlotJoint.model_validate(data))
    assert result["status"] == "hold" and "zone_edge" in result["attempts"][-1]["failures"]


def simple_layout(points, travel=(-10, 10), plate=(50, 60), axis="y", moving="plate"):
    return dict(basis="nominal", rods=[dict(at_mm=p, diameter_max_mm=6) for p in points],
                tools=[dict(width_mm=6.6, setup_cost=1, cost_per_mm=1)], axis=axis, moving=moving,
                travel_mm=travel, plate_mm=plate, pitch_step_mm=1, pitch_error_mm=0,
                width_error_mm=0, rod_location_mm=0, slot_location_mm=0, gap_mm=.1, web_mm=2)


def simple_request(points, zones=(), **kwargs):
    head = joint_request().hardware[-1].model_dump()
    head.update(head_max_mm=12, bearing_outer_min_mm=12)
    return request(layout=simple_layout(points, **kwargs), hardware=[head],
                   edge_loss_mm=0, clearance_mm=0, zones=zones)


def test_clear_slot_does_not_imply_head_fits_or_ring_is_fully_supported():
    row = result_for(simple_request([(19.5, 0)]), index=0)
    assert "edge" in row["failures"] and row["clearances"]["edge"]["gap_mm"] == -.5
    row = result_for(simple_request([(0, 0)]), index=0)
    # Integrate the cap numerically, independent of the analytic implementation.
    area = sum(2*math.sqrt(36 - (3.3 + (i+.5)*.0001)**2)*.0001 for i in range(27000))
    assert row["side_area_lower_mm2"] == pytest.approx(area)
    assert 2*area < math.pi*(36-3.2**2)/2


def test_neighbour_hole_and_synchronous_heads():
    row = result_for(simple_request([(-4.5, 0), (4.5, 0)]), index=0)
    assert row["clearances"]["centers"]["gap_mm"] == -3
    assert row["clearances"]["slot"]["gap_mm"] == -.3
    # Two collinear heads stay 35 apart, not 35 minus their stroke.
    row = result_for(simple_request([(0, -17.5), (0, 17.5)], plate=(60, 100)), index=0)
    assert row["feasible"] and row["clearances"]["centers"]["gap_mm"] == 23
    zone = dict(name="opening", kind="opening", at_mm=(7, 10), diameter_max_mm=3, location_mm=0)
    row = result_for(simple_request([(0, 0)], [zone], travel=(-20, 20), plate=(60, 100)), index=0)
    assert row["clearances"]["opening"]["travel_mm"] == -10
    assert row["clearances"]["opening"]["gap_mm"] == -.5
    zone["at_mm"] = [10, 7]
    row = result_for(simple_request([(0, 0)], [zone], travel=(-20, 20), plate=(100, 60),
                                    axis="x", moving="rods"), index=0)
    assert row["clearances"]["opening"]["travel_mm"] == 10


def test_all_slot_widths_fail():
    result = plan_slot_joint(request(layout=simple_layout([(24, 0)])))
    assert not result["combinations"] and result["selected"] is None and result["status"] == "hold"


@pytest.mark.parametrize("key,value", [
    ("grip", dict(nominal_mm=1, error_mm=1)), ("pilot_depth", dict(nominal_mm=8, error_mm=-.1)),
    ("min_side_area_mm2", 0), ("zones", None), ("basis", " "), ("clearance_mm", True),
    ("relocation", dict(name="unknown", basis="test", step_mm=[1, 0], max_steps=1)),
    ("relocation", dict(name="Follower", basis="test", step_mm=[0, 0], max_steps=1))])
def test_incomplete_inputs(key, value):
    with pytest.raises(ValidationError):
        request(**{key: value})


def test_explicit_activity_and_mcp(svc):
    server = init(svc)
    job = clamp_jobs()
    jobs = [DrawingJob.model_validate(item) for item in job["plan"]["jobs"]]
    for item in jobs:
        assert not _prepare(item, 25)["findings"]
    part = jobs[1].part
    lib = Library.default()
    static = plan_workflow([part], lib, activities=["slot-adjustment"])
    assert "slot-fastening" not in static["topics"]
    dynamic = plan_workflow([part], lib, activities=["slot-fastening"])
    assert dynamic["activities"]["suggested_tools"] == ["cad_plan_slot_joint", "cad_calc"]
    assert {"mounting", "slot-fastening", "slot-adjustment"} <= set(dynamic["topics"])
    assert job["plan"]["assembly"]["components"][2]["place"]["offset"] == [-12, -24, 28]

    async def run():
        tool = next(t for t in await server.list_tools() if t.name == "cad_plan_slot_joint")
        assert tool.annotations.read_only_hint
        result = await server.call_tool(tool.name, {"request": job["report"]["request"]})
        assert result.structured_content == job["report"]
    anyio.run(run)
