"""Automatic section choice and saved tolerance checks for drilled plates."""
from math import dist

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
from cadmcp.detailing import check_drawing, plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.pdf_delivery import verify_planned_notes


def drawing(*, height=27, slot=(5.8, .2, 90), sections="auto", note="", rows=(-3, 3)):
    lower = (dict(type="slot", size=slot[0], slot_length=slot[1], slot_angle=slot[2]) if slot else
             dict(type="simple", size=6, diameter_tolerance=dict(lower=-.03, upper=.03)))
    spec = PartSpec.model_validate(dict(
        name="Sample", title="Plate", part_no="TEST-02", material="Q235", surface_treatment="none",
        parameters=dict(Height=height),
        base=dict(type="extrude", profile=dict(shape="rect", width=28, height="Height"), thickness=5),
        features=[
            dict(feature="hole", name="Tap", type="tapped", size="M4", positions=[[0, y] for y in rows]),
            dict(feature="hole", name="Upper", type="slot", size=4, slot_length=.1, slot_angle=0,
                 positions=[[-8, 7], [8, 7]]),
            dict(feature="hole", name="Lower", positions=[[-8, -6], [8, -6]], **lower),
        ]))
    part = resolve_part(spec)
    sheet = DrawingSpec(model="Sample", sheet="A3", sections=sections, notes=[note] if note else [])
    plan = plan_part_drawing(sheet, part)
    assert not [e for e in check_drawing(plan) if e["severity"] == "error"]
    ops = compile_model_drawing(plan, "Sample.SLDPRT", part, {}, "cut")
    return plan, ops, compile_part(spec, part, holes_via="cut")


@pytest.mark.parametrize("height", [27, 28])
@pytest.mark.parametrize("slot", [None, (5.8, .2, 90), (5, 2, 30), (5, 3, 90)])
def test_automatic_tap_section_avoids_tangent_and_off_axis_openings(height, slot):
    plan, ops, build = drawing(height=height, slot=slot)
    sec, = plan.sections
    assert sec.features == ["Tap"] and len(sec.geometry["thin"]) == 2
    top = next(v for v in plan.views if v.type == "top")
    cut, = [op.args for op in ops if op.op == "section_cut"]
    assert cut["parent"] == "top" and cut["view"] == "front"
    ordinate = top.origin_on_sheet[1] + 3 * top.scale
    assert [y for _, y in cut["points"]] == pytest.approx([ordinate, ordinate], abs=.001)
    leaders = [op.args for op in ops if op.op in ("leader_note", "through_hole_diameter")]
    assert all(abs(leader["anchor"][1] - ordinate) > .001 for leader in leaders)
    slots = [op.args for op in build if op.op == "sketch_slot_uv"]
    assert [dist(s["end1"], s["end2"]) for s in slots] == pytest.approx(
        [.1, .1] + ([slot[1]] * 2 if slot else []))
    if slot is None:
        native, = [op.args for op in ops if op.op == "through_hole_diameter"]
        assert native["deviations"] == (-.03, .03)
        assert ops[-1].args["expected_deviations"] == [
            dict(ref="Lower", nominal=6, lower=-.03, upper=.03)]


def test_explicit_section_or_only_tap_axis_is_retained_and_leader_moves():
    for args in (dict(sections=[dict(view="front", kind="full", at=[-3])]), dict(rows=(-3,))):
        plan, ops, _ = drawing(**args)
        sec, = plan.sections
        assert sec.path[0][2] == -3
        assert all(abs(op.args["at_model"][1] + 3) > 1e-6 for op in ops if op.op == "leader_note")


def test_static_tolerance_block_is_required_and_stale_sign_or_limit_rejected():
    plan, ops, _ = drawing(note="槽宽 5.8±0.03，端圆心距 0.2±0.05 mm。")
    export = ops[-1].args
    assert export["required"] and export["reopen_saved"] and export["reverse_counterbores"]
    assert export["expected_notes"] == plan.notes
    note, = [op.args for op in ops if op.op == "note"]
    block = dict(page=1, text=note["text"], status="verified")
    assert verify_planned_notes(export["expected_notes"], [block])["status"] == "verified"
    for change in ("0.05", "±0.5"):
        with pytest.raises(ValueError, match="line"):
            verify_planned_notes(plan.notes, [dict(block, text=note["text"].replace("±0.05", change))])
    _, ordinary, _ = drawing(note="去毛刺。")
    assert "expected_notes" not in ordinary[-1].args
