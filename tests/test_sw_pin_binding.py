"""Offline planning for native SolidWorks solid-pin dimensions."""
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.adapter import REQUIRED_DRAWING_OPERATIONS, SolidWorksAdapter
from cadmcp.adapters.solidworks.compile import compile_drawing
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def _sample(length=55, diameter=7, **base):
    spec = PartSpec(name="Pin", part_no="PIN", title="Pin", material="45#",
                    base={"type": "shaft", "steps": [{"length": length, "diameter": diameter}], **base})
    part = resolve_part(spec)
    return part, plan_part_drawing(DrawingSpec(model=spec.name), part)


def _ops(part, plan):
    adapter = SimpleNamespace(templates={}, holes_via="cut")
    return SolidWorksAdapter._drawing_ops(adapter, plan, "Pin.SLDPRT", part)


@pytest.mark.parametrize("length, diameter", [(55, 7), (18, 18)])
def test_solid_pin_binds_length_to_end_rims_even_when_diameter_has_same_value(length, diameter):
    part, plan = _sample(length, diameter)
    ops = _ops(part, plan)
    names = [op.op for op in ops]
    overall, = [op for op in ops if op.args.get("ref") == "overall_z"]
    assert overall.op == "overall_dimension"
    assert (overall.args["axis"], overall.args["orient"], overall.args["value"]) == ("z", "h", length)
    assert all(overall.args[key] for key in ("shaft_end_rims", "part_extent", "verify_nominal"))
    assert names.count("record_overall_dimension_bindings") == 1
    assert names.index("overall_dimension") < names.index("record_overall_dimension_bindings") < names.index("save_as")
    assert "record_shaft_drawing" not in names and "broken_out_section" not in names
    dia, = [op.args for op in ops if op.op == "shaft_dimension"]
    assert (dia["ref"], dia["kind"], dia["orient"], dia["expected"]) == ("step0_dia", "diameter", "v", diameter)
    assert "managed" not in dia
    axis, = [op for op in ops if op.op == "shaft_centerline"]
    assert axis.args == {"view": "front", "points": dia["pts"]}
    assert axis.op in REQUIRED_DRAWING_OPERATIONS
    assert "sheet_centerlines" not in names


def test_unverified_model_or_section_does_not_enable_pin_bindings():
    part, plan = _sample()
    assert not any(op.op == "record_overall_dimension_bindings" for op in compile_drawing(plan, "Pin.SLDPRT"))
    plan.views[0].local_sections = [{"boundary": [(1, 1), (2, 1), (2, 2)], "depth": 1, "name": "S"}]
    assert not any(op.op in {"record_overall_dimension_bindings", "shaft_centerline"} for op in _ops(part, plan))


def test_pin_axis_follows_adjusted_picks_without_overwriting_segmented_centerlines():
    part, plan = _sample()
    dia = next(d for d in plan.dims if d.ref == "step0_dia")
    picks = [(x + 1, y) for x, y in dia.extra["sheet_pts"]]
    dia.extra["pick_pts"] = picks
    ops = _ops(part, plan)
    assert next(op.args["points"] for op in ops if op.op == "shaft_centerline") == picks
    assert next(op.args["pts"] for op in ops if op.op == "shaft_dimension") == picks
    plan.shaft_axis = [((51, 216), (73, 216)), ((82, 216), (112, 216))]
    ops = _ops(part, plan)
    assert not any(op.op == "shaft_centerline" for op in ops)
    assert next(op.args["lines"] for op in ops if op.op == "sheet_centerlines") == [
        [[51, 216], [73, 216]], [[82, 216], [112, 216]]]


@pytest.mark.parametrize("options", [
    {"length": 1000, "diameter": 35},
    {"chamfer": .3},
    {"steps": [{"length": 20, "diameter": 7}, {"length": 35, "diameter": 12}]},
])
def test_broken_chamfered_and_stepped_pins_keep_original_plan(options):
    part, plan = _sample(**options)
    assert _ops(part, plan) == compile_drawing(plan, "Pin.SLDPRT")


def test_sleeve_keeps_managed_dimensions_and_bore_centerline():
    part, plan = _sample(diameter=25, bores=[{"diameter": 12}])
    ops = _ops(part, plan)
    assert any(op.op == "record_shaft_drawing" for op in ops)
    assert not any(op.op == "record_overall_dimension_bindings" for op in ops)
    overall, = [op for op in ops if op.args.get("ref") == "overall_z"]
    assert overall.op == "shaft_dimension" and overall.args["managed"]
    bore = next(d for d in plan.dims if d.ref == "bore0_dia")
    axis, = [op for op in ops if op.op == "shaft_centerline"]
    assert axis.args["points"] == bore.extra["sheet_pts"]
