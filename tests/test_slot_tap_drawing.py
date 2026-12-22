"""Slot travel uses arc centers. Blind thread depth stops at the cylindrical pilot."""
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError, SPEC_INVALID
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.rules import check_part


def plate(thickness, **hole):
    return PartSpec.model_validate(dict(
        name="Plate", part_no="TEST-01", title="试装板", material="Q235",
        base=dict(type="extrude", profile=dict(shape="rect", width=150, height=64), thickness=thickness),
        features=[dict(feature="hole", name="Pair", positions=[[-38, 0], [38, 0]], **hole)]))


def compiled(spec):
    part = resolve_part(spec)
    drawing = DrawingSpec(model=spec.name, sheet="A3", scale=1, title_block={"designer": "AI"})
    plan = plan_part_drawing(drawing, part)
    ops = compile_model_drawing(plan, "Plate.SLDPRT", part, {}, "cut")
    label, = (op.args["text"] for op in ops if op.op == "leader_note" and op.args["ref"] == "Pair")
    return compile_part(spec, part, holes_via="cut"), label


def test_sw_slot_endpoints_and_width_match_the_printed_center_distance():
    ops, text = compiled(plate(8, type="slot", size="M5", slot_length=12))
    slots = [op.args for op in ops if op.op == "sketch_slot_uv"]
    assert len(slots) == 2
    for slot, center in zip(slots, (-38, 38)):
        assert slot["end1"] == (center-6, 0) and slot["end2"] == (center+6, 0)
        assert slot["width"] == 5.5
        assert math.dist(slot["end1"], slot["end2"]) + slot["width"] == pytest.approx(17.5)
    assert text == "2×腰型孔 宽5.5 中心距12 通"


def test_sw_blind_thread_pilot_and_point_have_separate_depths():
    ops, text = compiled(plate(24, type="tapped", size="M8", depth=17, thread_depth=13, drill_point_angle=118))
    hole = {op.op: op.args for op in ops if op.args.get("feature") == "Pair"}
    assert hole["extrude_cut"]["depth"] == 17
    assert hole["cosmetic_thread"]["depth"] == 13
    point = hole["drill_points"]
    assert point["diameter"] == 6.8 and point["bottoms"] == [[-38, 0, 7], [38, 0, 7]]
    assert point["length"] == pytest.approx(3.4 / math.tan(math.radians(59)))
    assert text == "2×M8-6H <HOLE-DEPTH>13 底孔Φ6.8<HOLE-DEPTH>17"


@pytest.mark.parametrize("depth,thread", [(17, 18), (17, -1), (17, 0), (3, None)])
def test_invalid_blind_threads_cannot_become_cosmetic_threads_or_notes(depth, thread):
    spec = plate(24, type="tapped", size="M8", depth=depth, thread_depth=thread, drill_point_angle=118)
    with pytest.raises(CadError, match="Pair.*blind thread depth") as error:
        resolve_part(spec)
    assert error.value.code == SPEC_INVALID


def test_small_but_nonnegative_tap_reserve_remains_a_process_warning():
    spec = plate(24, type="tapped", size="M8", depth=17, thread_depth=17)
    part = resolve_part(spec)
    assert any(f["rule"] == "R010" and f["severity"] == "warning" for f in check_part(part))
