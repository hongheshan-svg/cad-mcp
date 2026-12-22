"""设计规格的完整 schema。core 目录的工具只声明 object，按这里的条目取字段定义。"""
from __future__ import annotations

from typing import Any

from .model import Entry

_SPECS = {
    "data/part-spec": ("PartSpec", "零件规格 PartSpec", "零件建模规格的完整 JSON Schema，cad_build_part 的入参。"),
    "data/assembly-spec": ("AssemblySpec", "装配规格 AssemblySpec", "装配规格的完整 JSON Schema，cad_build_assembly 的入参。"),
    "data/drawing-spec": ("DrawingSpec", "工程图规格 DrawingSpec", "工程图规格的完整 JSON Schema，cad_build_drawing 的入参。"),
}


_DESIGN = {
    "data/design-requirements": ("Requirements", "设计需求 requirements", "设计项目需求对象的完整 JSON Schema。",
                                 "requirements"),
    "data/design-stations": ("Stations", "工位划分 stations", "设计项目工位对象的完整 JSON Schema。", "stations"),
    "data/design-concept": ("Concept", "机构方案 concept", "设计项目方案对象的完整 JSON Schema。", "concept"),
    "data/design-layout": ("Layout", "整机布置 layout", "设计项目布置对象（接地、接口配对、产品摆放、状态、禁区）的完整 JSON Schema。",
                           "layout"),
}


def entries() -> list[Entry]:
    designs = [Entry(id=key, title=title, summary=summary,
                     source=f"src/cadmcp/design/{'layout' if name == 'Layout' else 'model'}.py",
                     tags=["design", "schema", "设计项目", name], stages=[stage])
               for key, (name, title, summary, kind) in _DESIGN.items()
               for stage in ["concept" if kind == "layout" else kind]]
    return designs + [Entry(id=key, title=title, summary=summary, source="src/cadmcp/ir", functions=["model"],
                  tags=["spec", "schema", "规格", name], stages=["detail", "build"])
            for key, (name, title, summary) in _SPECS.items()]


def read(entry_id: str) -> dict[str, Any]:
    if entry_id in _DESIGN:
        from ..design.kinds import KINDS

        return {"schema": KINDS[_DESIGN[entry_id][3]].model_json_schema(mode="validation")}
    from .. import ir

    name = _SPECS[entry_id][0]
    return {"schema": getattr(ir, name).model_json_schema(mode="validation")}
