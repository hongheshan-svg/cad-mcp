"""Round centering, including intermediate wall clearance and asymmetric fixture errors."""
import asyncio
import math

import pytest

from cadmcp.design_workflow import plan_workflow
from cadmcp.gateway import server
from cadmcp.library import Library
from cadmcp.round_centering import RoundCentering, plan_centering


def case(**changes):
    values = dict(basis="orthogonal centering test", initial_gap_mm=.25, running_gap_mm=.05,
                  wander_mm=.05, x_bias_mm=.03, y_bias_mm=.12, face_error_mm=.2,
                  nest_offset_mm=.35, nest_min_id_mm=53, part_max_od_mm=49.9, target_mm=.5)
    return RoundCentering(**(values | changes))


def test_round_centering_before_specs_and_standalone_mcp():
    plan = plan_workflow([], Library.default(), activities=["round-centering"])
    assert plan["status"] == "guidance_only"
    assert plan["topics"] == ["station-plan#圆腔双轴定心"]
    assert "cad_plan_round_centering" in plan["activities"]["suggested_tools"]

    def invoke(**changes):
        data = dict(request=case(**changes).model_dump())
        return asyncio.run(server.mcp.call_tool("cad_plan_round_centering", data)).structured_content

    result = invoke()
    assert result["ok"] and result["feasible_orders"] == ["xy"]
    assert not result["production_release"] and not result["purchase_authorized"]
    assert invoke(nest_min_id_mm=49.9)["error"]["code"] == "SPEC_INVALID"
    assert invoke(initial_gap_mm=1.551)["error"]["code"] == "SPEC_INVALID"


def test_corner_can_fail_when_both_endpoints_fit():
    report = plan_centering(case())
    assert report["final_gap_mm"] > .7
    assert report["residual_upper_mm"] == .444082
    assert report["preferred_order"] == "xy"
    xy, yx = report["orders"]["xy"], report["orders"]["yx"]
    assert xy["corner_ok"] and not yx["corner_ok"]
    assert xy["wander_budget_mm"] == .076483 and xy["limiting"] == ["corner"]
    assert yx["wander_budget_mm"] == .037502
    for order, row, need in (("xy", xy, .222), ("yx", yx, .265)):
        assert row["required_initial_mm"] == need
        assert order in plan_centering(case(initial_gap_mm=need))["feasible_orders"]
        assert order not in plan_centering(case(initial_gap_mm=need-.001))["feasible_orders"]
    reverse = plan_centering(case(x_bias_mm=.12, y_bias_mm=.03))
    assert reverse["feasible_orders"] == ["yx"]
    assert reverse["orders"]["yx"]["corner_gap_mm"] == xy["corner_gap_mm"]
    tied = plan_centering(case(y_bias_mm=.03))
    assert tied["preferred_order"] is None and len(tied["feasible_orders"]) == 2
    free = plan_centering(case(initial_gap_mm=0))
    assert set(free["issues"]) == {"corner_wall", "initial_wall"}
    assert free["orders"]["xy"]["corner_gap_mm"] < 0
    assert plan_centering(case(nest_offset_mm=2))["orders"]["xy"]["required_initial_mm"] is None


def test_exact_boundary_uses_full_precision_instead_of_display_rounding():
    req = case(part_max_od_mm=30, nest_min_id_mm=40, initial_gap_mm=1.8,
               running_gap_mm=1, wander_mm=0, x_bias_mm=.3, y_bias_mm=.4, face_error_mm=0,
               nest_offset_mm=2.1, target_mm=.5)
    # (2.1+.3)^2 + (5-1.8)^2 = 4^2, and the end error is exactly 0.5.
    assert plan_centering(req)["orders"]["xy"]["corner_gap_mm"] == 1
    assert plan_centering(req)["feasible_orders"] == ["xy"]
    for field, value, failure in [("target_mm", .499999999, "residual"),
                                  ("initial_gap_mm", 1.799999999, "corner_wall")]:
        report = plan_centering(req.model_copy(update={field: value}))
        assert not report["feasible_orders"] and failure in report["issues"]


@pytest.mark.parametrize("first", ["x", "y"])
def test_bound_encloses_sampled_paths_for_larger_nests(first):
    req = case()
    report = plan_centering(req)
    row = report["orders"]["xy" if first == "x" else "yx"]
    for play in (1.55, 1.9, 2.45):
        for angle in range(0, 360, 15):
            a = math.radians(angle)
            nx, ny = -.35*math.cos(a), -.35*math.sin(a)
            for phi in range(0, 360, 15):
                b = math.radians(phi)
                x, y = nx+(play-.25)*math.cos(b), ny+(play-.25)*math.sin(b)
                mid = (.23, y) if first == "x" else (x, .32)
                for start, stop in [((x, y), mid), (mid, (.23, .32))]:
                    for u in (0, .25, .5, .75, 1):
                        dx, dy = (p+u*(q-p) for p, q in zip(start, stop))
                        assert play-math.hypot(dx-nx, dy-ny)-.05 >= row["corner_gap_mm"]-1e-10
