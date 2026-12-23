"""Synthetic loads exercise the failure screen, not equipment ratings."""
import asyncio

import pytest
from pydantic import ValidationError

from cadmcp.gateway import server
from cadmcp.grip_drive import GripStudy, screen_grip
from test_grip_drive import option, request
import retired_entries as retired


def case(**changes):
    return dict(basis="synthetic", stopped_ms=100, supported_ms=250, friction_min=.5,
                horizontal_accel_mm_s2=0, vertical_accel_mm_s2=0) | changes


def period(t=250, low=20, high=30):
    return dict(until_ms=t, low_N=low, high_N=high)


def envelope(*periods, **changes):
    return dict(mechanism="spring", basis="fixture", evidence="bounded", projection_limit_mm=40,
                periods=list(periods) or [period()]) | changes


def build(*periods, fault=None, **changes):
    data = request(loss_cases={"air": fault or case()})
    data["candidates"]["a"]["retention"] = {"air": envelope(*periods, **changes)}
    return data


def test_unassessed_and_unknown_case_are_distinct():
    assert screen_grip(GripStudy(**request()))["loss_scope"] == "unassessed"
    data = build()
    del data["duty"]["loss_cases"]
    with pytest.raises(ValidationError, match="declared loss"):
        GripStudy(**data)


def test_mcp_screen_splits_at_stop_and_blocks_a_lower_cost_unprotected_candidate():
    data = build(period(110), period(500, 19.6133))
    data["candidates"]["cheap"] = option(total_cost_minor=1)
    r = asyncio.run(retired.mcp.call_tool("cad_screen_grip_drive", dict(request=data))).structured_content
    assert r["selected"] == "a" and r["loss_scope"] == "declared_cases"
    assert not any(r[k] for k in ("motion_authorized", "production_release", "purchase_authorized"))
    assert "retention" in r["proposals"]["cheap"]["missing"]
    checks = r["proposals"]["a"]["retention"]["air"]
    assert [(s["from_ms"], s["until_ms"], s["minimum_preload_N"]) for s in checks["periods"]] == [
        (0, 100, 20), (100, 110, 19.6133), (110, 250, 19.6133)]


@pytest.mark.parametrize("data, reason", [
    (build(period(249)), "time_coverage"), (build(evidence="nominal"), "residual_bounds"),
    (build(evidence="trial"), "residual_bounds"), (build(projection_limit_mm=39), "projection_coverage"),
    (build(period(1, 0), period()), "slip"), (build(period(99), period(250, 19.6133)), "slip"),
    (build(period(100), period(250, 19.613299)), "slip"), (build(period(250, 20, 30.000001)), "wall"),
    (build(fault=case(vertical_accel_mm_s2=194)), "slip"), (build(fault=case(friction_min=.49)), "slip")])
def test_unbounded_and_unsafe_options_cannot_advance(data, reason):
    r = screen_grip(GripStudy(**data))
    assert r["selected"] is None
    row = r["proposals"]["a"]["retention"]["air"]
    assert reason in row["issues"] + row["missing"]


def test_all_failures_required_and_normal_equalisation_is_not_reused():
    data = build(period(250, 15))
    data["duty"].update(share_max=.5, share_basis="powered only")
    data["duty"]["loss_cases"]["power"] = case()
    r = screen_grip(GripStudy(**data))
    assert r["selected"] is None and r["loads"]["minimum_preload_N"] == 10
    checks = r["proposals"]["a"]["retention"]
    assert checks["power"]["missing"] == ["residual_force"]
    assert checks["air"]["issues"] == ["slip"]


def test_lateral_braking_load_governs_wall_and_root_independently():
    r = screen_grip(GripStudy(**build(fault=case(horizontal_accel_mm_s2=1000))), root_limits={"a": 30.99})
    checks = r["proposals"]["a"]["retention"]["air"]
    assert checks["periods"][0]["max_normal_N"] == 31
    assert checks["periods"][0]["issues"] == ["slip", "wall", "root_limit"]
    assert checks["periods"][1]["issues"] == []
    assert not r["selected"]


@pytest.mark.parametrize("data", [
    build(period(0)), build(period(200), period(200)), build(period(101), period(100)),
    build(period(250, 31)), build(period(True)), build(fault=case(stopped_ms=250)),
    build(fault=case(stopped_ms=0)), build(fault=case(friction_min=0)), build(unit="pair_sum")])
def test_invalid_domains(data):
    with pytest.raises(ValidationError):
        GripStudy(**data)
