"""Drawing witnesses must survive the edge finishes on a polygonal extrusion."""
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_drawing
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def _plan(points, features, thickness=15):
    part = resolve_part(PartSpec(
        name="Post", part_no="Test", title="立柱", material="S45C",
        base={"type": "extrude", "profile": {"shape": "polygon", "points": points}, "thickness": thickness},
        features=features,
    ))
    spec = DrawingSpec(model=part.name, sheet="A3", scale=1, sections="none",
                       views=[{"type": role} for role in ("front", "top", "left", "iso")])
    return plan_part_drawing(spec, part, frame_left_mm=25)


def _finish(name, kind, points, size):
    return {"name": name, "feature": kind, "edges": "points", "points": points, "size": size}


def test_adjustable_post_preserves_machining_coordinates_without_virtual_picks():
    points = [(0, -31), (52, -31), (74, -9), (74, 9), (52, 31), (0, 31)]
    plan = _plan(points, [
        {"feature": "pocket", "name": "EndSeat", "depth": 3,
         "profile": {"shape": "polygon", "points": points[1:5]}},
        {"feature": "hole", "name": "AdjustSlots", "type": "slot", "size": "M5", "slot_length": 9,
         "pattern": {"kind": "grid", "origin": [13, -18], "nx": 2, "ny": 2, "dx": 23, "dy": 36}},
        {"feature": "hole", "name": "Pin", "type": "simple", "size": 10, "at": 14,
         "positions": [[64, 0]], "diameter_tolerance": {"lower": .01, "upper": .02}},
        _finish("LeftCorners", "chamfer", [(0, -31, 8.5), (0, 31, 8.5)], 2.5),
        _finish("EndRounds", "fillet", [(74, -9, 7), (74, 9, 7)], 14),
        _finish("RearEdge", "chamfer", [(74, 0, 0)], 1.5),
    ], thickness=17)
    dims = {d.ref: d for d in plan.dims}
    assert {d.ref for d in plan.dims if d.ref.startswith("ord:top.")} == {
        "ord:top.x=0", "ord:top.x=13", "ord:top.x=36", "ord:top.x=52", "ord:top.x=64",
        "ord:top.y=0", "ord:top.y=13", "ord:top.y=31", "ord:top.y=49",
    }
    assert dims["ord:top.x=0"].at == (0, -28.5)
    assert dims["ord:top.y=0"].at == (2.5, -31)
    assert dims["Pin"].extra["toleranced_diameter"]["deviations"] == (.01, .02)
    assert dims["EndRounds"].text == "2×R14 理论交点Y=22、40"
    x, y = dims["EndRounds"].at
    assert math.dist((x, abs(y)), (60, 9 - 14 * math.tan(math.pi / 8))) == pytest.approx(14)
    assert dims["RearEdge"].text == "C1.5"
    ops = compile_drawing(plan, "Post.SLDPRT")
    leaders = {op.args["ref"]: op.args for op in ops if op.op == "leader_note"}
    assert leaders["EndSeat"]["at_model"] == (52, 0)
    assert "深3" in leaders["EndSeat"]["text"]
    assert leaders["LeftCorners"]["text"] == "2×C2.5"
    assert leaders["LeftCorners"]["at_model"] in {(1.25, -29.75), (1.25, 29.75)}
    assert not any(target["ref"] in {"ord:top.y=22", "ord:top.y=40"}
                   for op in ops if op.op == "ordinate_dimensions" for target in op.args["targets"])


def test_hole_at_the_same_ordinate_supplies_a_real_witness():
    plan = _plan([(0, 0), (40, 0), (50, 10), (50, 30), (0, 30)], [
        {"feature": "hole", "type": "simple", "name": "DatumHole", "size": 3, "positions": [[20, 10]]},
        _finish("Corner", "fillet", [(50, 10, 7.5)], 3),
    ])
    dims = {d.ref: d for d in plan.dims}
    assert dims["ord:top.y=10"].at == (20, 10)
    assert dims["Corner"].text == "R3"


def test_translated_stock_and_single_right_angle_chamfer():
    plan = _plan([(-15, 10), (40, 10), (40, 30), (0, 30), (0, 45), (-15, 45)],
                 [_finish("Corner", "chamfer", [(-15, 10, 7.5)], 1.2)])
    dims = {d.ref: d for d in plan.dims}
    assert dims["Corner"].at == pytest.approx((-14.4, 10.6))
    assert dims["Corner"].text == "C1.2"
    assert dims["ord:top.x=0"].at == pytest.approx((-15, 11.2))
    assert dims["ord:top.y=0"].at == pytest.approx((-13.8, 10))
    assert {"ord:top.x=15", "ord:top.y=20"} <= dims.keys()
