import math

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.design_workflow import plan_workflow
from cadmcp.dovetail import DovetailFit, screen_dovetail
from cadmcp.gateway.server import init
from cadmcp.library import Library
import retired_entries as retired


def dim(nominal, lower=0, upper=0):
    return dict(nominal=nominal, upper=upper, lower=lower)


def pair():
    return dict(tongue=dict(basis="male", neck_width_mm=dim(40, -.05, -.03), depth_mm=dim(10, -.05, -.02),
                            straight_mm=dim(5, .02, .05), included_deg=dim(90)),
                groove=dict(basis="female", neck_width_mm=dim(40, .03, .05), depth_mm=dim(10, .03, .05),
                            straight_mm=dim(5), included_deg=dim(90)),
                offset_max_mm=.01, required_side_mm=.02, required_bottom_mm=.05)


def run(data):
    return screen_dovetail(DovetailFit.model_validate(data))


def test_worst_independent_limits():
    result = run(pair())
    assert result["status"] == "section_screen_passed"
    assert result["neck_total_gap_mm"] == [.06, .1]
    assert result["bottom_gap_mm"] == [.05, .1]
    assert result["limiting_section"] == dict(depth_mm=0, horizontal_gap_mm=.02)
    assert not result["production_release"]


def test_do_not_sort_reversed_or_fill_missing_values():
    data = pair()
    data["tongue"]["neck_width_mm"] = dim(40, -.03, -.05)
    data["groove"].pop("included_deg")
    data["groove"]["straight_mm"] = dict(nominal=5)
    result = run(data)
    assert result["issues"] == ["tongue.neck_width_mm:reversed_limits"]
    assert result["pending"] == ["groove.straight_mm", "groove.included_deg"]
    assert result["neck_total_gap_mm"] is None and result["profile"] == []
    assert result["bottom_gap_mm"] == [.05, .1]


def test_flank_interference_at_kink_with_clear_ends():
    data = pair()
    data["groove"].update(straight_mm=dim(5.08), included_deg=dim(94))
    result = run(data)
    assert result["profile"][0]["horizontal_gap_mm"] > 0
    assert result["profile"][-1]["horizontal_gap_mm"] > 0
    assert result["issues"] == ["profile_contact_possible"]
    assert result["limiting_section"] == dict(depth_mm=5.08, horizontal_gap_mm=-.04)


@pytest.mark.parametrize("angle", [64, 88, 90, 100, 120])
def test_compare_with_dense_sweep(angle):
    data = pair()
    data["groove"].update(straight_mm=dim(5.1, -.02, .03), included_deg=dim(angle, -.2, .1))
    data["tongue"]["included_deg"] = dim(90, -.1, .2)
    result = run(data)
    def gap(z):
        return (.02 + max(0, z-5.13)*math.tan(math.radians((angle-.2)/2))
                - max(0, z-5.02)*math.tan(math.radians(45.1)))
    assert result["limiting_section"]["horizontal_gap_mm"] == pytest.approx(
        min(gap(i/1000) for i in range(9981)), abs=1e-8)


def test_bottom_overlap_blocks_extrapolation():
    data = pair()
    data["tongue"]["depth_mm"] = dim(10.04)
    result = run(data)
    assert result["issues"] == ["bottom_contact_possible"]
    assert result["bottom_gap_mm"] == [-.01, .01] and result["limiting_section"] is None


def test_missing_offset_and_invalid_inputs():
    data = pair()
    del data["offset_max_mm"]
    assert run(data)["status"] == "incomplete" and not run(data)["profile"]
    data["groove"]["included_deg"] = dim(180)
    data["tongue"]["straight_mm"] = dim(10)
    assert len(run(data)["issues"]) == 2
    for v in (True, -1, float("nan")):
        with pytest.raises(ValidationError):
            run(dict(data, offset_max_mm=v))
    with pytest.raises(ValidationError):
        run(dict(data, groove=dict(data["groove"], depth_mm=dict(nominal=10, lower=.05))))


def test_mcp_and_workflow(svc):
    from cadmcp.ir import PartSpec

    blank = PartSpec(name="Blank", part_no="Q-1", title="快换座", material="45#",
                     base=dict(type="extrude", thickness=20, profile=dict(shape="rect", width=110, height=60)))
    assert "card/linear-guide" not in retired.recommended(plan_workflow([blank], Library.default())["activities"])
    flow = plan_workflow([blank], Library.default(), activities=["dovetail"])
    assert "card/linear-guide" in retired.recommended(flow["activities"])
    assert "method/dovetail-clearance" in retired.recommended(flow["activities"])
    server = retired.init(svc)

    async def invoke():
        result = await server.call_tool("cad_screen_dovetail", {"request": pair()})
        assert result.structured_content["bottom_gap_mm"] == [.05, .1]

    anyio.run(invoke)
