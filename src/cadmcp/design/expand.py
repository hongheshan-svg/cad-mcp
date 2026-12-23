"""把方案实例展开成规格包。模板实例走 modules.expand（含校核），custom 实例只做模型与几何校验。"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from pydantic import ValidationError

from ..errors import SPEC_INVALID, CadError
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from ..ir.resolve import resolve_part
from ..library import Library
from ..registry import modules
from ..registry.model import digest
from .custom_calc import evaluate_custom
from .model import Instance

TRIAL_NOTE = "试算，未经审批"
CUSTOM_NOTE = "本机构未经模板校核"
# 来源标记：零件、装配放在自定义属性，图纸放在 title_block。值为 TRIAL:<项目> 或 SIGNED:<项目>:<签署摘要>
MARK = "CADMCP_DESIGN"
MAX_STEPS = 64  # cad_build_checked 一次的上限


def _validate(model: type, raw: dict, where: str) -> Any:
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        errors = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:8]]
        raise CadError(SPEC_INVALID, f"{where}: " + "；".join(errors), details={"reasons": errors}) from None


def _reject_custom_examples(instance: Instance, library: Library) -> None:
    """custom 实例和模板一样不接受示例件；逐处指出组件和替换办法。"""
    spec = instance.custom
    refs = [(f"零件 {p.get('name')} 的 {f.get('name', 'mount')}", f.get("item"))
            for p in spec.parts for f in p.get("features", []) if f.get("feature") == "mount"]
    assembly = spec.assembly or {}
    refs += [(f"组件 {c.get('id')}", c.get("source")) for c in assembly.get("components", [])
             if str(c.get("source", "")).startswith("lib:")]
    refs += [(f"bom_extras[{i}]", e.get("source")) for i, e in enumerate(assembly.get("bom_extras", []))]
    reasons = []
    for where, ref in refs:
        ref = str(ref).removeprefix("lib:")
        try:
            modules.reject_examples(library, [ref])
        except CadError as exc:
            item = library.items[ref.partition("?")[0]]
            todo = "" if item.get("replaced_by") else "；库内没有指定替代件，请按供应商样本录入并核对后引用"
            reasons.append(f"{where}：{exc.message}{todo}")
    if reasons:
        raise CadError(SPEC_INVALID, f"实例 {instance.id}（custom）" + "；".join(reasons),
                       details={"reasons": reasons})


def _custom(instance: Instance, library: Library) -> dict[str, Any]:
    _reject_custom_examples(instance, library)
    spec = instance.custom
    names, parts, drawings = set(), [], []
    for i, raw in enumerate(spec.parts):
        part = _validate(PartSpec, raw, f"custom.parts[{i}]")
        resolve_part(part)
        names.add(part.name)
        parts.append(raw)
    assembly, ids = None, set()
    if spec.assembly is not None:
        model = _validate(AssemblySpec, spec.assembly, "custom.assembly")
        for component in model.components:
            kind, _, ref = component.source.partition(":")
            if kind == "part" and ref not in names:
                raise CadError(SPEC_INVALID, f"custom.assembly: {component.id} 引用了规格外的零件 {ref}")
            if kind == "lib":
                library.get(ref)
            ids.add(component.id)
        for extra in model.bom_extras:
            library.get(extra.source.removeprefix("lib:"))
        assembly, names = spec.assembly, names | {model.name}
    if missing := [p.name for p in spec.ports if p.ref.partition(".")[0] not in ids]:
        raise CadError(SPEC_INVALID, f"custom.ports {missing} 指向不存在的组件")
    for i, raw in enumerate(spec.drawings):
        drawing = _validate(DrawingSpec, raw, f"custom.drawings[{i}]")
        if drawing.model not in names:
            raise CadError(SPEC_INVALID, f"custom.drawings[{i}]: 图纸对象 {drawing.model} 不在本实例内")
        title = dict(drawing.for_ai().title_block)
        drawings.append({**raw, "title_block": title, "notes": [*drawing.notes, CUSTOM_NOTE]})
    out = dict(parts=parts, assembly=assembly, drawings=drawings, derived={}, selected={}, checks=[],
               assumptions=[f"{CUSTOM_NOTE}：{spec.note}"], acceptance=[],
               ports=[p.model_dump() for p in spec.ports])
    # 只有用到新字段的 custom 才增加输出，旧方案的展开摘要不变。
    motions: dict[str, Any] = {}
    if spec.motions or spec.action_points:
        geometry = modules.assembly_geometry(library, parts, assembly, spec.ports, spec.motions, spec.action_points)
        motions = geometry["motions"]
        out.update(geometry)
    if spec.calcs or motions:
        out.update(evaluate_custom(spec, parts, motions))
    return out


def expand_instance(instance: Instance, library: Library | None = None) -> dict[str, Any]:
    library = library or Library.default()
    if instance.template == "custom":
        out = _custom(instance, library)
    else:
        out = modules.expand(instance.template, {k: v.value for k, v in instance.inputs.items()},
                             prefix=instance.id, library=library)
        out.pop("digest")
    out["library"] = _library(out, library)
    return out


def _library(out: dict[str, Any], library: Library) -> dict[str, str]:
    """用到的库件数据摘要：库数据一变，展开摘要就变，签署随之失效。"""
    assembly = out["assembly"] or {}
    sources = [c["source"] for c in assembly.get("components", [])] + \
        [e["source"] for e in assembly.get("bom_extras", [])]
    return {code: digest(asdict(library.get(code)))
            for code in sorted({s.removeprefix("lib:") for s in sources if s.startswith("lib:")})}


def mark_of(spec: Any) -> str | None:
    return (spec.title_block if spec.kind == "drawing" else spec.properties).get(MARK)


def names_of(spec: Any) -> dict[str, Any]:
    name = (spec.name or spec.model) if spec.kind == "drawing" else spec.name
    return dict(kind=spec.kind, name=name.casefold(), part_no=(getattr(spec, "part_no", None) or "").casefold())


def core_digest(spec: Any) -> str:
    """去掉来源标记、试算说明和设计人之后的规格摘要。"""
    data = spec.model_dump(mode="json")
    if spec.kind == "drawing":
        title = {k: v for k, v in data["title_block"].items()
                 if k not in (MARK, "designer") and not (k == "revision" and v == "TRIAL")}
        data.update(title_block=title, notes=[n for n in data["notes"] if n != TRIAL_NOTE])
    else:
        data["properties"] = {k: v for k, v in data["properties"].items() if k != MARK}
    return digest(data)


def steps(out: dict[str, Any], *, trial: bool, mark: str) -> list[dict[str, Any]]:
    """按依赖顺序：零件、装配、图纸。每步带 kind 和来源标记 mark，可直接作为 cad_build_checked 的 steps。"""
    rows = [{**p, "kind": "part"} for p in out["parts"]]
    if out["assembly"] is not None:
        rows.append({**out["assembly"], "kind": "assembly"})
    for drawing in out["drawings"]:
        row = {**drawing, "kind": "drawing"}
        if trial:
            row["notes"] = [*row.get("notes", []), TRIAL_NOTE]
            row["title_block"] = {**row.get("title_block", {}), "revision": "TRIAL"}
        rows.append(row)
    for i, row in enumerate(rows):
        key = "title_block" if row["kind"] == "drawing" else "properties"
        rows[i] = {**row, key: {**row.get(key, {}), MARK: mark}}
    return [{"spec": row} for row in rows]
