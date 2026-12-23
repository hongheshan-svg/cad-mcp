import asyncio

import pytest

from cadmcp.design_workflow import plan_workflow
from cadmcp.gateway import server
from cadmcp.library import Library
from cadmcp.slide_support import SlideSupport, check_slide_support
import retired_entries as retired


def rect(x, end, lo=-5, hi=5):
    return dict(low_mm=[x, lo], high_mm=[end, hi])


def load(x=5, y=0, margin=0, uncertainty=(0, 0)):
    return dict(center_mm=[x, y], margin_mm=margin, uncertainty_mm=uncertainty)


def example():
    return dict(direction="+X", basis="test", stroke_mm=30, feet={"foot": rect(0, 10)},
                seats={"table": rect(0, 20)}, loads={"empty": load(), "full": load(6, 0, 1, (2, 0))})


def check(**changes):
    return check_slide_support(SlideSupport.model_validate({**example(), **changes}))


def test_tool():
    plan = plan_workflow([], Library.default(), activities=["slide-support"])
    assert "motion#等高滑移与支承交接" in plan["topics"]
    assert "method/support-reactions" in retired.recommended(plan["activities"])
    r = asyncio.run(retired.mcp.call_tool("cad_check_slide_support", dict(request=example()))).structured_content
    assert r["ok"] and r["status"] == "hold" and not r["production_release"] and not r["motion_authorized"]
    assert r["loads"]["empty"]["first_hold_mm"] == pytest.approx(15)
    assert r["loads"]["full"]["first_hold_mm"] == pytest.approx(11)
    assert r["loads"]["full"]["remaining_stroke_mm"] == pytest.approx(19)
    assert r["contacts"][0]["leaves_mm"] == 20


@pytest.mark.parametrize("direction", ["-X", "+X", "-Y", "+Y"])
def test_direction(direction):
    def point(x, y):
        x = x if direction[0] == "+" else -x
        return [x, y] if direction[1] == "X" else [y, x]

    def patch(size):
        a, b = point(0, -5), point(size, 5)
        return dict(low_mm=list(map(min, a, b)), high_mm=list(map(max, a, b)))

    r = check(direction=direction, feet=dict(a=patch(10)), seats=dict(b=patch(20)),
              loads=dict(test=load(*point(6, 1))))
    assert r["loads"]["test"]["first_hold_mm"] == pytest.approx(14)


def test_transfer_and_edge_only():
    ok = check(seats=dict(a=rect(0, 20), b=rect(20.5, 40)))
    assert ok["status"] == "projection_inside"
    assert ok["loads"]["empty"]["first_hold_mm"] is None
    late = check(seats=dict(a=rect(0, 20), b=rect(22, 40)))
    assert late["loads"]["full"]["first_hold_mm"] == pytest.approx(11)
    assert late["loads"]["empty"]["status"] == "projection_inside"
    gap = check(seats=dict(a=rect(0, 20), b=rect(30, 40)))
    issues = gap["loads"]["empty"]["holds"]
    assert dict(from_mm=20, to_mm=20, reason="no_contact") in issues
    assert any(i["reason"] == "rear_limit" for i in issues)
    assert all(0 < i["from_mm"] <= i["to_mm"] < 30 for i in issues)


def test_bridge_diagonal_section_and_offset():
    # The outer tangent joins (10, -4) to (6, 5), so x(y)=10-4*(y+4)/9.
    r = check(seats=dict(a=rect(0, 10, -5, -4), b=rect(0, 6, 4, 5)),
              loads=dict(center=load(), side=load(5, 0, 0, (0, 2)), transverse=load(4, 4, 1)))
    assert r["loads"]["center"]["first_hold_mm"] == pytest.approx(5-4*4/9)
    assert r["loads"]["side"]["first_hold_mm"] == pytest.approx(5-4*6/9)
    assert r["loads"]["transverse"]["holds"][0]["reason"] == "transverse_limit"


def test_narrow_interior_loss_and_endpoint_equality():
    r = check(seats=dict(a=rect(0, 15), b=rect(25.001, 40)))
    assert any(h["reason"] == "no_contact" and h["to_mm"]-h["from_mm"] == pytest.approx(.001)
               for h in r["loads"]["empty"]["holds"])
    assert check(stroke_mm=15)["loads"]["empty"]["status"] == "hold"
    assert check(stroke_mm=14.99)["loads"]["empty"]["status"] == "projection_inside"


def test_unrelated_faces_and_invalid_data():
    assert check(seats=dict(a=rect(0, 40, 5, 10)))["loads"]["empty"]["holds"][0]["reason"] == "no_contact"
    for key, value in (("feet", {"zero": rect(5, 5)}), ("direction", "Z"), ("loads", {"bad": load(margin=-1)}),
                       ("stroke_mm", float("nan"))):
        with pytest.raises(ValueError):
            check(**{key: value})
    pads = {str(i): rect(i, i+1) for i in range(9)}
    with pytest.raises(ValueError):
        check(feet=pads, seats=pads)
