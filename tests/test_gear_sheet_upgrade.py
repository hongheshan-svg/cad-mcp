"""齿轮图在本图幅放不下时换大一号，曾因漏导入 SHEETS 直接崩溃。"""
import cadmcp.gear_drawing as gear
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_gear import GEAR


def test_moves_to_next_sheet(monkeypatch):
    sheets, plan = [], gear.plan_gear_drawing

    def spy(spec, *args):
        sheets.append(spec.sheet)
        return plan(spec, *args)

    monkeypatch.setattr(gear, "plan_gear_drawing", spy)
    module, teeth = 3, 80
    part = resolve_part(PartSpec.model_validate(GEAR | {
        "base": GEAR["base"] | {"profile": {"shape": "circle", "diameter": module * (teeth + 2)}},
        "gear": {"module": module, "teeth": teeth}}))
    notes = [f"第 {i} 条技术要求" for i in range(1, 13)]
    result = spy(DrawingSpec(model=part.name, notes=notes), part, None)
    assert len(sheets) == 2 and result.sheet == sheets[1]
