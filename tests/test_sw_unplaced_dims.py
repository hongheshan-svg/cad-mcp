"""SolidWorks 出图放不下的线性尺寸要给警告，不能静默丢掉。"""
from cadmcp.adapters.solidworks.compile import compile_drawing
from cadmcp.detailing import plan_part_drawing
from cadmcp.detailing.base import Dim
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def test_linear_dimension_without_a_native_position_is_reported():
    part = resolve_part(PartSpec.model_validate(dict(
        name="Test", part_no="Test", title="垫块", material="AL6061", surface_treatment="无",
        base=dict(type="extrude", profile=dict(shape="rect", width=94, height=52), thickness=18))))
    plan = plan_part_drawing(DrawingSpec.model_validate(dict(
        model="Test", sheet="A3", views=[{"type": "front"}, {"type": "top"}])), part, frame_left_mm=25.)
    assert not [o for o in compile_drawing(plan, "Test.SLDPRT") if o.op == "warn"]
    plan.dims.append(Dim("front", "linear", "x", 9.0, "9±0.08", "extra", (1.0, 2.0)))
    warning, = (o for o in compile_drawing(plan, "Test.SLDPRT") if o.op == "warn")
    assert "9±0.08" in warning.args["message"]
