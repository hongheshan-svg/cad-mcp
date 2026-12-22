import json
from pathlib import Path

import anyio
import pytest

from cadmcp import calc
from cadmcp.blind_screw import SIZES
from cadmcp.errors import CadError
from cadmcp.gateway.server import init
from cadmcp.ir import PartSpec


EG = dict(length_mm=20, grip_mm=9.5, thread_depth_mm=8, pilot_depth_mm=10)


def result(**changes):
    return calc.run("blind_screw", {**EG, **changes})["result"]


def test_catalog_length_overruns_the_blind_pilot():
    r = result()
    assert r["projection_max_mm"] == 10.5
    assert r["thread_margin_min_mm"] == -2.5
    assert r["straight_pilot_margin_min_mm"] == -.5
    assert r["failures"] == ["thread_depth_exceeded", "no_straight_pilot_reserve"]
    assert not r["production_release"]
    # The recessed mouth shortens the guide's cylindrical wall, not the grip.
    assert result(grip_mm=9.2)["projection_max_mm"] == 10.8
    lift = result(length_mm=10, grip_mm=5.5)
    assert lift["status"] == "review" and lift["projection_min_mm"] == 4.5
    assert not lift["minimum_projection_specified"] and lift["basis"] == "nominal"


def test_single_change_windows_require_independent_projection_evidence():
    assert result()["length_window"] is result()["grip_window"] is None
    r = result(min_projection_mm=5, min_thread_margin_mm=1)
    assert r["length_window"] == dict(min_mm=14.5, max_mm=16.5, min_inclusive=True, max_inclusive=True)
    assert r["grip_window"] == dict(min_mm=13, max_mm=15, min_inclusive=True, max_inclusive=True)
    assert r["status"] == "conflict" and not r["production_release"]
    for changes in (dict(pilot_depth_mm=7), dict(min_projection_mm=9),
                    dict(pilot_depth_mm=8, min_projection_mm=8)):
        r = result(**{"min_projection_mm": 5, **changes})
        assert r["length_window"] is r["grip_window"] is None


@pytest.mark.parametrize("changes", [
    dict(min_projection_mm=5, pilot_depth_mm=8),
    dict(min_projection_mm=8),
    dict(min_projection_mm=1, length_mm=4),
    dict(min_projection_mm=5, grip_mm=9.500000000000002, min_thread_margin_mm=.0000000000000001),
    dict(min_projection_mm=5, **{f"{s}_{k}_mm": v for s in SIZES
                                for k, v in (("lower", -.1), ("upper", .2))}),
])
def test_inverse_endpoints_match_forward_check(changes):
    r = result(**changes)
    for key in ("grip", "length"):
        window = r[key + "_window"]
        for end, direction in (("min", -1), ("max", 1)):
            boundary = window[end + "_mm"]
            for delta in (-.001, 0, .001):
                value = boundary + delta
                if value <= 0:
                    assert not window[end + "_inclusive"]
                    continue
                forward = result(**{**changes, key + "_mm": value})
                if delta == 0:
                    assert (not forward["failures"]) == window[end + "_inclusive"]
                elif direction * delta > 0 or window["min_mm"] == window["max_mm"]:
                    assert forward["failures"]
                else:
                    assert not forward["failures"]


def test_limits_and_exact_boundary():
    limits = {f"{s}_{k}_mm": v for s in SIZES for k, v in (("lower", -.1), ("upper", .1))}
    r = result(**limits, length_mm=17.2, min_projection_mm=7.5)
    assert r["basis"] == "limits" and not r["failures"]
    assert (r["projection_min_mm"], r["projection_max_mm"], r["thread_margin_min_mm"]) == (7.5, 7.9, 0)
    assert result(**limits, length_mm=17.2, min_projection_mm=7.51,
                  min_thread_margin_mm=.1)["failures"] == ["insufficient_projection", "thread_margin"]
    assert "insufficient_projection" in result(length_mm=9.5)["failures"]
    assert "thread_beyond_pilot" in result(pilot_depth_mm=7)["failures"]
    assert "no_straight_pilot_reserve" in result(length_mm=19.5)["failures"]


@pytest.mark.parametrize("invalid", [
    {"length_mm": True}, {"length_mm": float("nan")}, {"length_mm": 10**400},
    {"thread_depth_mm": 0}, {"grip_mm": "9"}, {"length_lower_mm": -.3},
    {"min_projection_mm": 0}, {"extra": 2}, {"min_thread_margin_mm": -.1},
])
def test_invalid_inputs(invalid):
    with pytest.raises(CadError):
        result(**invalid)


def test_conflict_reaches_review_and_release(svc):
    svc.change_begin("Guide")
    svc.build(PartSpec(name="Block", part_no="TEST-01", title="支承板", material="Q235",
                       parameters={"TapDepth": 8}, base={"type": "extrude", "profile": {
                           "shape": "rect", "width": 48, "height": 30}, "thickness": 14}))
    tool = init(svc)

    async def call():
        data = dict(kind="blind_screw", params=dict(EG, min_projection_mm=5), parameter_bindings={
            "thread_depth_mm": dict(model="Block", parameter="TapDepth")})
        return (await tool.call_tool("cad_calc", data)).structured_content

    report = anyio.run(call)
    assert report["ok"] and report["result"]["status"] == "conflict"
    assert report["result"]["length_window"]["max_mm"] == 17.5
    assert report["result"]["grip_window"]["min_mm"] == 12
    review = svc.prepare_review(assemblies=[])
    evidence = json.loads(Path(review["evidence"]).read_text(encoding="utf-8"))
    assert "thread_depth_exceeded" in str(evidence["calculations"])
    with pytest.raises(CadError, match="thread_depth_exceeded"):
        svc.commit("A")
