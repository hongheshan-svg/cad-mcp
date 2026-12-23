"""五个通用工具：检索、查看、执行能力库条目。专用能力登记到能力库，不再新增 MCP 工具。

函数在这里定义，由 server.py 套 @safe 后注册。"""
from __future__ import annotations

import json
import re
from typing import Annotated, Any

from pydantic import Field, StrictBool, StrictFloat, StrictInt, StrictStr, ValidationError

from .. import calc
from ..errors import POLICY_DENIED, SPEC_INVALID, CadError
from ..library import Library
from ..ir.common import Strict
from ..registry import catalog as registry
from ..registry.model import Entry, Kind, Method, Stage, Status, digest
from ..registry.search import applicability, score

_RANK = {"approved": 0, "draft": 1, "retired": 2}
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")


class FindFilters(Strict):
    stage: Stage | None = None
    function: str | None = None
    status: Status | None = None
    tag: str | None = None
    facts: dict[str, StrictBool | StrictInt | StrictFloat | StrictStr] = Field(
        default_factory=dict, description="当前工况变量，给定时附逐条适用判定")


def cad_find(query: str = "", kind: Kind | None = None, filters: FindFilters | None = None,
             limit: Annotated[int, Field(ge=1, le=50)] = 10) -> dict[str, Any]:
    """检索能力库：计算方法、机构模板、知识卡、标准数据、案例。query 可用中文或英文关键词。
    filters 可按 stage、function、status、tag 过滤，给 facts 时判定每条的适用条件，明确不适用的排后并注明原因。
    已审条目排在草稿前，停用条目默认不返回。用返回的 id 调 cad_describe。"""
    f = filters or FindFilters()
    found = []
    for entry in registry.catalog().entries.values():
        if (kind and entry.kind != kind
                or (entry.status != f.status if f.status else entry.status == "retired")
                or f.stage and f.stage not in entry.stages
                or f.function and f.function not in entry.functions
                or f.tag and f.tag not in entry.tags):
            continue
        points = score(query, entry) if query.strip() else 0
        if query.strip() and not points:
            continue
        row = dict(id=entry.id, kind=entry.kind, title=entry.title, summary=entry.summary,
                   status=entry.status, stability=entry.stability)
        if method := registry.catalog().methods.get(entry.id):
            row["effect"] = method.effect
        if f.facts:
            row |= applicability(entry, f.facts)
        found.append(((row.get("applicable") is False, _RANK[entry.status], -points, entry.id), row))
    found.sort(key=lambda item: item[0])
    out = {"ok": True, "total": len(found), "items": [row for _, row in found[:limit]]}
    # 库件不是能力库条目（不能 cad_describe），另列一栏；只在未限定类别和条目属性时附带。
    if query.strip() and not kind and not (f.stage or f.function or f.status or f.tag or f.facts):
        if parts := _library_rows(query):
            out |= {"library_total": len(parts), "library_items": parts[:limit],
                    "library_hint": "标准件/外购件库条目：用 cad_search_library 查参数和基准，装配组件写 source=ref"}
    return out


def _library_rows(query: str) -> list[dict[str, Any]]:
    """按空格分词，每个词都命中编码、标题、型号或厂家才算。"""
    from . import server

    library = server._svc.library if server._svc is not None else Library.default()
    terms = query.split()
    rows = library.search(terms[0])
    for term in terms[1:]:
        codes = {row["code"] for row in library.search(term)}
        rows = [row for row in rows if row["code"] in codes]
    out = []
    for row in rows:
        args = "&".join(f"{k}={v:g}" for k, v in row["parameters"].items())
        out.append({"kind": "library", "code": row["code"], "title": row["title"], "category": row["category"],
                    "status": row["status"], "ref": f"lib:{row['code']}" + (f"?{args}" if args else "")}
                   | ({"note": row["note"]} if "note" in row else {}))
    return out


def _metadata(entry: Entry) -> dict[str, Any]:
    return {"ok": True, "kind": entry.kind, **entry.model_dump(mode="json")}


def _text(data: dict[str, Any]) -> tuple[str, bool]:
    """卡片类返回 markdown 原文，其余按 JSON 展示。"""
    if isinstance(data.get("content"), str):
        return data["content"], True
    return json.dumps(data, ensure_ascii=False, indent=1), False


def _headings(text: str) -> list[tuple[int, int, str]]:
    """(起始字符位置, 级别, 标题)，跳过代码块。"""
    out, pos, fenced = [], 0, False
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and (m := _HEADING.match(line)):
            out.append((pos, len(m[1]), m[2]))
        pos += len(line)
    return out


def _unknown_part(what: str, name: str, known: list[str]) -> CadError:
    return CadError(SPEC_INVALID, f"没有{what} {name}", hint=f"可选：{known}" if known else "该条目没有可单独读取的部分")


def cad_describe(id: str, part: str | None = None) -> dict[str, Any]:
    """读取能力库条目。method 返回完整输入 JSON Schema、schema_sha256、示例和 effect，
    data/part-spec 等返回规格的完整 schema，其他类返回元数据和章节列表，正文用 cad_read。
    part 填 schema 里 $defs 的定义名时只返回该定义。"""
    store = registry.catalog()
    entry = store.get(id)
    out = _metadata(entry)
    method = store.methods.get(id)
    data = None if method else store.read(id)
    schema = method.schema() if method else data.get("schema") or data.get("input_schema")
    if part is not None:
        defs = (schema or {}).get("$defs", {})
        if part not in defs:
            raise _unknown_part("定义", part, sorted(defs))
        return out | {"part": part, "definition": defs[part], "schema_sha256": digest(schema)}
    if schema is not None:
        out |= {"input_schema": schema, "schema_sha256": digest(schema)}
    if method:
        out |= {"effect": method.effect, "example": method.example,
                "call": "cad_run" if method.effect == "read" else "cad_apply"}
    elif schema is None:
        text, markdown = _text(data)
        out |= {"content_chars": len(text),
                "sections": [title for _, _, title in _headings(text)] if markdown else list(data),
                "hint": f"正文用 cad_read('{id}') 读取"}
    return out


def _method(entry_id: str) -> Method:
    store = registry.catalog()
    entry = store.get(entry_id)
    method = store.methods.get(entry_id)
    if method is None:
        raise CadError(SPEC_INVALID, f"{entry_id} 是 {entry.kind} 条目，不能执行", hint="用 cad_describe 或 cad_read 读取")
    if entry.status == "retired":
        raise CadError(POLICY_DENIED, f"{entry_id} 已停用", hint="用 cad_find 查替代条目")
    return method


def _validate(method: Method, value: dict[str, Any]) -> Any:
    try:
        return method.input_model.model_validate(value)
    except ValidationError as exc:
        errors = [{"loc": ".".join(map(str, e["loc"])), "msg": e["msg"], "type": e["type"]}
                  for e in exc.errors()[:20]]
        raise CadError(SPEC_INVALID, f"{method.entry.id} 输入不合法：{exc.error_count()} 处",
                       hint=f"用 cad_describe('{method.entry.id}') 查看输入 schema 和示例",
                       details={"errors": errors}) from exc


def _execute(method: Method, request: Any) -> dict[str, Any]:
    try:
        result = method.run(request)
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc), hint=f"用 cad_describe('{method.entry.id}') 核对输入含义和单位") from exc
    return {"ok": True, "id": method.entry.id, "result": result}


def cad_run(id: str, input: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
    """执行只读计算方法（effect=read）。input 按 cad_describe 返回的 schema 填写，结果在 result 字段。
    dry_run=true 只校验输入。写工作区或驱动 CAD 的方法用 cad_apply。"""
    method = _method(id)
    if method.effect != "read":
        raise CadError(POLICY_DENIED, f"{id} 的 effect={method.effect}，cad_run 只执行只读方法", hint="改用 cad_apply")
    request = _validate(method, input)
    if dry_run:
        return {"ok": True, "id": id, "dry_run": True}
    out = _execute(method, request)
    if "model_hint" in (out["result"].get("selection") or {}):
        from . import server

        if server._svc is not None:
            calc.add_library_matches(out["result"], server.svc().library)
    return out


def cad_apply(id: str, input: dict[str, Any]) -> dict[str, Any]:
    """执行会写工作区或驱动 CAD 的方法（effect=workspace/cad）。输入按 cad_describe 返回的 schema 填写。
    只读方法用 cad_run。"""
    method = _method(id)
    if method.effect == "read":
        raise CadError(POLICY_DENIED, f"{id} 是只读方法", hint="改用 cad_run")
    return _execute(method, _validate(method, input))


def cad_read(ref: str, section: str | None = None, offset: Annotated[int, Field(ge=0)] = 0,
             limit: Annotated[int, Field(ge=1, le=40_000)] = 8_000) -> dict[str, Any]:
    """分页读能力库条目正文或完整定义。ref 为条目 id。section 取 markdown 标题或定义的顶层字段名。
    返回 total（字符数）和 next_offset，next_offset 非空时继续读。"""
    text, markdown = _text(registry.catalog().read(ref))
    if section is not None:
        if markdown:
            heads = _headings(text)
            at = next((i for i, h in enumerate(heads) if h[2] == section), None)
            if at is None:
                raise _unknown_part("章节", section, [h[2] for h in heads])
            start, level, _ = heads[at]
            text = text[start:next((pos for pos, lv, _ in heads[at + 1:] if lv <= level), len(text))]
        else:
            data = json.loads(text)
            if section not in data:
                raise _unknown_part("字段", section, list(data))
            text = json.dumps(data[section], ensure_ascii=False, indent=1)
    end = offset + limit
    return {"ok": True, "ref": ref, "section": section, "total": len(text), "offset": offset,
            "next_offset": end if end < len(text) else None, "content": text[offset:end]}
