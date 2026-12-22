"""跨 CAD 统一的文档模型与底层原语（CAD 无关）。

所有适配器的 inspect() 必须返回符合 DocumentInfo 的结构（适配器契约，tests/conftest.py 在全部测试里校验）；
平台在其上提供统一原语：读文档、统一参数表、按名字改参数、读装配结构、导出——各 CAD 行为一致。
单位：长度 mm、角度 deg、质量 kg。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class _Open(BaseModel):
    """适配器可以多给字段（原生细节），但约定的字段名和类型必须对。"""
    model_config = ConfigDict(extra="allow")


class Feature(_Open):
    name: str
    type: str = ""
    suppressed: bool = False
    parents: list[str] = []


class Dimension(_Open):
    name: str = Field(description="CAD 原生全名（SW D1@凸台-拉伸1；Creo d12 或命名尺寸）")
    value: float
    unit: Literal["mm", "deg", ""] = "mm"
    driven: bool = False
    feature: str | None = None


class Variable(_Open):
    name: str
    value: float
    equation: str | None = None


class Equation(_Open):
    lhs: str
    rhs: str = ""


class Property(_Open):
    name: str
    value: str | None = None
    raw_value: str | None = None


class Component(_Open):
    instance: str
    file: str = ""
    code: str | None = None
    suppressed: bool = False


class DocumentInfo(_Open):
    kind: Literal["part", "assembly", "drawing"]
    features: list[Feature] = []
    dimensions: list[Dimension] = []
    equations: list[Equation] = []
    variables: list[Variable] = []
    properties: list[Property] = []
    references: list[str] = []
    material: str | None = None
    mass_kg: float | None = None
    bbox_mm: list[float] | None = None
    components: list[Component] = []
    configuration: str | None = None


class Parameter(BaseModel):
    """统一参数：尺寸、全局变量（Creo 参数）、属性合成一张表，改参时不必区分。"""
    name: str
    kind: Literal["dimension", "variable", "property"]
    value: float | str | None
    unit: str = ""
    editable: bool = True
    reason: str | None = Field(None, description="不可改的原因（从动尺寸、被方程式驱动）")
    feature: str | None = None


def contract_violations(info: Any) -> list[str]:
    """适配器 inspect() 输出与约定不符的地方；空列表 = 合规。"""
    if not isinstance(info, dict):
        return [f"inspect 应返回 dict，实际 {type(info).__name__}"]
    try:
        DocumentInfo.model_validate(info)
    except ValidationError as exc:
        return [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:20]]
    out = []
    for key in ("dimensions", "variables", "properties", "features", "components"):
        field = "instance" if key == "components" else "name"
        names = [str(row.get(field)).casefold() for row in info.get(key, []) if isinstance(row, dict)]
        if dup := sorted({n for n in names if names.count(n) > 1}):
            out.append(f"{key}: 名称重复 {dup[:5]}")
    if info.get("bbox_mm") is not None and len(info["bbox_mm"]) != 3:
        out.append("bbox_mm: 应为 [x, y, z]")
    return out


def document(info: dict[str, Any]) -> DocumentInfo:
    return DocumentInfo.model_validate(info)


def parameters(info: dict[str, Any] | DocumentInfo) -> list[Parameter]:
    doc = info if isinstance(info, DocumentInfo) else document(info)
    driven_by = {e.lhs.casefold(): e.rhs for e in doc.equations}
    out = [Parameter(name=v.name, kind="variable", value=v.value) for v in doc.variables]
    for d in doc.dimensions:
        reason = ("从动（参考）尺寸" if d.driven else
                  f"由方程式驱动：{d.name} = {driven_by[d.name.casefold()]}" if d.name.casefold() in driven_by else None)
        out.append(Parameter(name=d.name, kind="dimension", value=d.value, unit=d.unit, editable=reason is None,
                             reason=reason, feature=d.feature))
    for p in doc.properties:
        out.append(Parameter(name=p.name, kind="property", value=p.raw_value if p.raw_value is not None else p.value))
    return out


def edits_for(info: dict[str, Any], values: dict[str, float | str]) -> tuple[list[dict[str, Any]], list[str]]:
    """按名字改参数 → 平台修改指令（set_dimension / set_variable / set_property）；名字不区分大小写。
    同名时优先全局变量（驱动方程式），其次尺寸，最后属性。返回 (指令, 错误)。"""
    table: dict[str, Parameter] = {}
    for p in parameters(info):
        table.setdefault(p.name.casefold(), p)
    edits, errors = [], []
    for name, value in values.items():
        p = table.get(name.casefold())
        if p is None:
            errors.append(f"没有参数 {name}")
            continue
        if not p.editable:
            errors.append(f"{p.name} 不能直接改：{p.reason}")
            continue
        if p.kind == "property":
            edits.append({"op": "set_property", "name": p.name, "value": str(value)})
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            errors.append(f"{p.name} 是数值参数，给的值 {value!r} 不是数字")
            continue
        edits.append({"op": "set_variable" if p.kind == "variable" else "set_dimension", "name": p.name, "value": number})
    return edits, errors


def structure(info: dict[str, Any] | DocumentInfo) -> list[dict[str, Any]]:
    """装配的一级组件表（同一文件合并计数）。"""
    doc = info if isinstance(info, DocumentInfo) else document(info)
    rows: dict[str, dict[str, Any]] = {}
    for c in doc.components:
        key = (c.file or c.code or c.instance).casefold()
        row = rows.setdefault(key, {"file": c.file, "code": c.code, "instances": [], "count": 0, "suppressed": 0})
        row["instances"].append(c.instance)
        row["count"] += 0 if c.suppressed else 1
        row["suppressed"] += 1 if c.suppressed else 0
    return list(rows.values())
