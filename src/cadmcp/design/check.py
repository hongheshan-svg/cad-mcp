"""项目检查。每条 finding：{level, code, path, message, fix, gate}，带 blocks 的 pending 拦住审批。

gate 表示从哪道门起计入：requirements 或 concept（布置对象并入 concept 门）。"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from pydantic import BaseModel

from ..calc import G
from ..errors import CadError
from ..registry import catalog as registry
from ..registry import modules
from ..registry.model import digest
from .custom_calc import unit_of
from .expand import expand_instance
from .inputs import changed_files
from . import machine, workbook
from .kinds import KINDS, UPSTREAM
from .layout import Datum
from .model import _Sourced
from .store import Project

EXCEPTIONS = {"assumed_value", "draft_entry", "custom_mechanism", "single_candidate", "unread_input", "pose_absolute",
              "calculation_unverified", "cell_unverified", "cell_bound", "cell_converted", "custom_calculation"}


class Findings(list):
    def add(self, level: str, code: str, path: str, message: str, fix: str, *, gate: str = "concept",
            blocks: list[str] | None = None) -> None:
        row = dict(level=level, code=code, path=path, message=message, fix=fix, gate=gate)
        if blocks:
            row["blocks"] = blocks
        self.append(row)


def stale(project: Project) -> dict[str, str]:
    """过期对象 → 原因。上游变了或上游本身过期，下游即过期。"""
    records = {kind: project.get(kind) for kind in UPSTREAM}
    out: dict[str, str] = {}
    if records["inputs"] and (files := changed_files(records["inputs"]["value"])):
        out["inputs"] = f"输入文件已变化或不存在：{files}"
    for kind, upstream in UPSTREAM.items():
        record = records[kind]
        for name in upstream:
            if record and (name in out or records[name] is None or record["upstream"].get(name) != records[name]["digest"]):
                out[kind] = f"上游 {name} 已变化或过期"
                break
    return out


def _cycle(after: dict[str, list[str]]) -> list[str] | None:
    state: dict[str, int] = {}
    trail: list[str] = []

    def walk(node: str) -> list[str] | None:
        state[node] = 1
        trail.append(node)
        for prior in after[node]:
            if prior not in after:
                continue
            if state.get(prior) == 1:
                return trail[trail.index(prior):] + [prior]
            if prior not in state and (found := walk(prior)):
                return found
        trail.pop()
        state[node] = 2
        return None

    for node in after:
        if node not in state and (found := walk(node)):
            return found
    return None


def _duplicates(out: Findings, rows: list, path: str, what: str, gate: str) -> None:
    for name, count in Counter(r.id.casefold() for r in rows).items():
        if count > 1:
            out.add("error", "duplicate_id", path, f"{what} id 重复：{name}", "改成唯一 id（不区分大小写）", gate=gate)


def _anchors(out: Findings, anchors: set[str], value: str | None, path: str, gate: str) -> None:
    if value is not None and value not in anchors:
        out.add("error", "anchor_missing", path, f"输入里没有锚点 {value}",
                "用 cad_project_get(project, part='inputs') 查可用锚点", gate=gate)


def _quantity(out: Findings, anchors: set[str], q: Any, path: str, gate: str) -> None:
    _anchors(out, anchors, q.anchor, path + ".anchor", gate)
    if q.origin == "assumed":
        out.add("warning", "assumed_value", path, f"假定值 {q.value}：{q.basis}", "工程师确认，或换成客户给定/计算值",
                gate=gate)


def _requirements(out: Findings, req: Any, anchors: set[str]) -> None:
    gate = "requirements"
    _duplicates(out, req.processes, "requirements.processes", "工序", gate)
    ids = {p.id for p in req.processes}
    for i, p in enumerate(req.processes):
        path = f"requirements.processes[{i}]"
        for prior in p.after:
            if prior not in ids:
                out.add("error", "prerequisite_missing", path + ".after", f"{p.id} 的前置工序 {prior} 不存在",
                        "补上该工序或删掉这条前置", gate=gate)
        for a in p.anchors:
            _anchors(out, anchors, a, path + ".anchors", gate)
        for name, q in p.quantities.items():
            _quantity(out, anchors, q, f"{path}.quantities.{name}", gate)
    if loop := _cycle({p.id: p.after for p in req.processes}):
        out.add("error", "process_cycle", "requirements.processes", "工序前置成环：" + " → ".join(loop),
                "删掉环上的一条前置", gate=gate)
    if req.takt is None:
        out.add("pending", "takt_missing", "requirements.takt", "未给节拍，工位时间无法校核", "给出节拍及来源", gate=gate)
    else:
        _quantity(out, anchors, req.takt, "requirements.takt", gate)
        if req.takt.unit != "s" or req.takt.value <= 0:
            out.add("error", "takt_unit", "requirements.takt", "节拍须为正数、单位 s", "换算成秒", gate=gate)
    for name, rows in (("datums", req.datums), ("keepouts", req.keepouts), ("acceptance", req.acceptance)):
        _duplicates(out, rows, f"requirements.{name}", name, gate)
        for i, row in enumerate(rows):
            _anchors(out, anchors, row.anchor, f"requirements.{name}[{i}].anchor", gate)
            for p in getattr(row, "processes", []):
                if p not in ids:
                    out.add("error", "unknown_process", f"requirements.{name}[{i}]", f"工序 {p} 不存在", "改正工序 id",
                            gate=gate)
    for i, row in enumerate(req.acceptance):
        if row.limit:
            _quantity(out, anchors, row.limit, f"requirements.acceptance[{i}].limit", gate)
    if not req.datums:
        out.add("pending", "datum_missing", "requirements.datums", "未给基准", "给出产品定位基准或列为未决项", gate=gate)
    if not req.acceptance:
        out.add("pending", "acceptance_missing", "requirements.acceptance", "未给验收项", "给出验收条件", gate=gate)
    for i, item in enumerate(req.open_items):
        path = f"requirements.open_items[{i}]"
        for p in item.affects:
            if p not in ids:
                out.add("error", "unknown_process", path, f"工序 {p} 不存在", "改正工序 id", gate=gate)
        out.add("pending", "open_item", path, f"未决项 {item.id}：{item.question}",
                "取得答复后从 open_items 移除并更新需求", gate=gate, blocks=list(item.affects))


def _workbooks(out: Findings, req: Any, files: list[dict]) -> None:
    """Excel 工艺表：候选工序行没有工序引用的列出来。"""
    gate = "requirements"
    sheets = {f["id"]: f for f in files if workbook.is_workbook(f)}
    if not sheets:
        return
    referenced: set[str] = set()
    for p in req.processes:
        referenced.update(p.anchors)
        referenced.update(q.anchor for q in p.quantities.values() if q.anchor)
    for ident, row in sheets.items():
        covered: dict[tuple[str, int], set[int]] = {}
        for anchor in referenced:
            owner, _, key = anchor.partition("#")
            if owner == ident and key in row["anchors"]:
                sheet, _, ref = key.rpartition("!")
                line, col = workbook._position(ref)
                covered.setdefault((sheet, line), set()).add(col)
        missed: dict[str, list[int]] = {}
        flags: dict[str, list[int]] = {}
        unsure: dict[str, list[int]] = {}
        for c in row["facts"]["candidates"]:
            cols = set().union(*(covered.get((c["sheet"], n), set())
                                 for n in (c["row"], c.get("continuation_of", c["row"]))))
            if "columns" in c:  # 并排表：引用要落在本块的列里
                cols = {x for x in cols if c["columns"][0] <= x <= c["columns"][1]}
            if not cols:
                missed.setdefault(c["sheet"], []).append(c["row"])
                if any(c.get(k) for k in ("hidden_row", "hidden_sheet", "struck")):
                    flags.setdefault(c["sheet"], []).append(c["row"])
                if c.get("suspect"):
                    unsure.setdefault(c["sheet"], []).append(c["row"])
        if missed:
            text = "；".join(f"{sheet} 第 {workbook._ranges(rows)} 行" +
                            (f"（其中 {workbook._ranges(flags[sheet])} 行隐藏或带删除线）" if sheet in flags else "") +
                            (f"（其中 {workbook._ranges(unsure[sheet])} 行为疑似工序行）" if sheet in unsure else "")
                            for sheet, rows in missed.items())
            out.add("warning", "process_row_unreferenced", "requirements.processes",
                    f"{ident} 的候选工序行没有任何工序引用：{text}",
                    "逐行确认：是工序就补进 processes 并引用该行单元格，不是就向工程师说明", gate=gate)


# ---------------- 带来源的数值 ----------------
_DIRECTIONS = {"direction", "normal", "x_dir"}  # 方向向量不是表里的数值
_PROVENANCE = {"id", "origin", "anchor", "basis", "unit"}
_NAME_UNIT = re.compile(r"_(mm|deg|kN|N|kg|MPa|ms|s)$")


def _sourced(node: Any, path: str):
    """任意对象里所有带来源的条目（含嵌套）。"""
    if isinstance(node, BaseModel):
        if isinstance(node, _Sourced):
            yield path, node
        for name in type(node).model_fields:
            yield from _sourced(getattr(node, name), f"{path}.{name}")
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _sourced(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _sourced(value, f"{path}[{i}]")


def _numbers(item: _Sourced, units: dict[str, str]):
    """条目自己字段里的全部数值 → (子路径, 数值, 单位；None=字段没有单位信息)。新增字段自动纳入。

    数组里的 0 是坐标原点、居中之类的约定，不核对；嵌套的带来源条目由 _sourced 单独给出。"""
    def walk(node: Any, sub: str, leaf: str, listed: bool):
        if isinstance(node, bool) or isinstance(node, (str, _Sourced)) or node is None:
            return
        if isinstance(node, (int, float)):
            if not (listed and node == 0):
                named = _NAME_UNIT.search(leaf)
                unit = units.get(leaf) or (named[1] if named else None)
                yield sub, float(node), "°" if unit == "deg" else unit
        elif isinstance(node, BaseModel):
            for name in type(node).model_fields:
                yield from walk(getattr(node, name), f"{sub}.{name}", name, listed)
        elif isinstance(node, dict):
            for key, value in node.items():
                yield from walk(value, f"{sub}.{key}", key, listed)
        else:
            for i, value in enumerate(node):
                yield from walk(value, f"{sub}[{i}]", leaf, True)

    for name in type(item).model_fields:
        if name in _PROVENANCE | _DIRECTIONS:
            continue
        value = getattr(item, name)
        if name == "value":
            sub = "" if isinstance(value, (int, float)) else ".value"
            for row in walk(value, sub, "", False):
                if "unit" in type(item).model_fields:  # Quantity：单位明写，空串就是无单位
                    yield row[0], row[1], item.unit
                else:
                    yield row
        else:
            yield from walk(value, f".{name}", name, False)


def _input_units(concept: Any) -> dict[str, dict[str, str]]:
    """concept 各方案输入条目路径 → {字段名: 模板声明的单位}。"""
    out: dict[str, dict[str, str]] = {}
    for i, item in enumerate(concept.instances):
        if item.template == "custom":
            continue
        try:
            schema = modules.read(item.template)["input_schema"]["properties"]
        except CadError:
            continue
        for name in item.inputs:
            spec = schema.get(name, {})
            units = {"": spec.get("x-unit")}
            units.update({k: v.get("x-unit") for k, v in spec.get("items", {}).get("properties", {}).items()})
            out[f"concept.instances[{i}].inputs.{name}"] = {k: v for k, v in units.items() if v}
    return out


def _formula(basis: str) -> bool:
    return bool(re.search(r"\d", basis) and re.search(r"[×÷*/+=·]|\d\s*[-−x]\s*\d|换算|之和|合计", basis))


def _values(out: Findings, models: dict[str, Any], files: list[dict]) -> None:
    """全部带来源数值的统一核对：client 对所引原文，calculated 要有锚点和算式。"""
    sources = {f["id"]: f for f in files}
    units = _input_units(models["concept"]) if models.get("concept") is not None else {}
    for kind, model in models.items():
        if model is None:
            continue
        gate = "requirements" if kind == "requirements" else "concept"
        for path, item in _sourced(model, kind):
            if item.origin == "calculated":
                if isinstance(item, Datum) and item.derived:
                    continue  # 数值由 surfaces.resolve 按产品的面、孔算出并核对
                missing = [text for text, ok in (("来源锚点", bool(item.anchor)), ("算式", _formula(item.basis))) if not ok]
                if missing:
                    out.add("warning", "calculation_unverified", path,
                            f"计算值缺{'和'.join(missing)}，无法复核：{item.basis}",
                            "anchor 指向算式用到的原文，basis 写出代入数值的算式；否则由工程师确认", gate=gate)
                if item.anchor and kind == "layout":
                    continue
            if item.origin != "client":
                continue
            ident, _, key = item.anchor.partition("#")
            row = sources.get(ident)
            if row is None or key not in row["anchors"]:
                continue  # anchor_missing 已另报
            for sub, value, unit in _numbers(item, units.get(path, {})):
                _client_value(out, path + sub, value, unit, item.basis, row, key, gate)


def _compare(found: dict, value: float) -> tuple[str, str] | None:
    """换算到原文单位后的值与一处原文数值的关系：(exact|bound|strict, 说明)。"""
    same = lambda k: k in found and math.isclose(found[k], value, rel_tol=1e-9, abs_tol=1e-9)
    op = found.get("op")
    if same("stored"):
        return "exact", ""
    if same("nominal"):
        return ("bound", "原文是约值") if op == "≈" else ("exact", "")
    if op in ("<", ">") and (same("min") or same("max")):
        return "strict", f"原文是 {op}{value:g}，不含该值"
    ends = {"≤": "上限", "≥": "下限"}
    if op in ends and (same("min") or same("max")):
        return "bound", f"原文是{ends[op]} {op}{value:g}，填的是{ends[op]}值而不是给定值"
    for k, side in (("min", "下限"), ("max", "上限")):
        if same(k):
            return "bound", (f"原文是范围 {found['min']:g}~{found['max']:g}，填的是{side}" if op == "范围" else
                             f"原文名义值 {found['nominal']:g}，填的是{side} {value:g}")
    return None


def _client_value(out: Findings, path: str, value: float, unit: str | None, basis: str, row: dict, key: str,
                  gate: str) -> None:
    where = f"{row['id']}#{key}"
    shown = row["anchors"][key]
    stated = f"{value:g} {unit or ''}".strip()

    def add(level: str, code: str, message: str, fix: str) -> None:
        out.add(level, code, path, message, fix, gate=gate)

    parsed, text = None, shown
    if workbook.is_workbook(row):
        facts = row["facts"]
        if problem := facts["cell_problems"].get(key):
            add("error", "cell_mismatch", f"{where} 是{problem}，取不到客户值",
                "改引有值的单元格，或请客户确认后改为 assumed/calculated")
            return
        parsed = facts["cell_values"].get(key)
        text = facts.get("cell_text", {}).get(key, shown)
    header = None
    if not parsed:  # 表格的单位在列表头里；其他原文看冒号前的小标题
        head, mark, _ = (shown if workbook.is_workbook(row) else text).partition("：")
        header = workbook.header_unit(head) if mark else None
    found = parsed or workbook.scan_values(text, header)
    if not parsed and (comma := workbook.ambiguous_comma(text)):
        add("warning", "cell_unverified", f"{where} 里的 {comma!r} 分不清是欧式小数还是两个数，未解析：{shown}",
            "向客户确认写法")
        return

    want = None if unit is None else workbook.unit_name(unit)
    matches, wrong_unit = [], []
    for v in found:
        have, number, note = v["unit"], value, ""
        if want is not None and have is not None and want != have:
            if have == "%" and want == "":
                number, note = value * 100, f"{value:g} = {value * 100:g}%"
            elif (number := workbook.convert(value, want, have) if want else None) is None:
                if _compare(v, value):
                    wrong_unit.append(have)
                continue
            elif not _compare(v, number) and _compare(v, value):  # 数字照抄、单位填错
                wrong_unit.append(have)
                continue
            else:
                note = f"{value:g} {want} = {number:.10g} {have}"
                if "kgf" in want + have:
                    note += f"（{workbook.KGF_NOTE}）"
        if relation := _compare(v, number):
            matches.append((relation[0], note, v, relation[1]))
    rank = {"exact": 0, "bound": 1, "strict": 2}
    matches.sort(key=lambda m: (rank[m[0]], bool(m[1]), "unit_conflict" in m[2], m[2]["unit"] is None))
    if not matches:
        if wrong_unit:
            add("error", "cell_mismatch", f"单位不符：填的是 {unit!r}，{where} 为 {'、'.join(sorted(set(wrong_unit)))}",
                "按原文单位填；不能精确换算的推算值标 origin=calculated 并写过程")
        else:
            add("error", "cell_mismatch", f"客户值 {stated} 与 {where} 不符：{shown}",
                "改成原文里的数值；换算或推算出的值标 origin=calculated 并写过程")
        return
    relation, converted, v, why = matches[0]
    if relation == "strict":
        add("error", "cell_mismatch", f"客户值 {stated} 与 {where} 不符（{why}）：{shown}",
            "改为 origin=calculated 或 assumed 并写明取值")
        return
    if relation == "bound":
        said = "" if re.search("上限|下限|最大|最小|约", basis) else "；basis 没有写明取的是哪一端"
        add("warning", "cell_bound", f"{why}（{where}：{shown}）{said}", "在 basis 写明取下限、上限还是约值，工程师确认")
    if converted:
        add("warning", "cell_converted", f"按换算核对一致：{converted}（{where}：{shown}）", "工程师确认单位换算")
    if "unit_conflict" in v:
        add("warning", "cell_unverified", f"{where} 写的是 {v['unit']}，但{v['unit_conflict']}，两处矛盾", "向客户确认单位")
    elif v["unit"] is None and want:
        add("warning", "cell_unverified", f"{where} 和表头都没写单位，单位 {unit!r} 未核对", "向客户确认单位")
    elif v["unit"] is not None and want is None:
        add("warning", "cell_unverified", f"字段没有声明单位，{where} 写的是 {v['unit']}，单位未核对", "工程师确认单位")
    elif workbook.is_workbook(row) and not parsed:
        add("warning", "cell_unverified", f"{where} 的内容解析不出数值结构，只确认数字出现在原文：{shown}",
            "工程师对照原表核对")
    elif parsed and len(parsed) > 1 and v.get("unit_source") != "单元格":
        add("warning", "cell_unverified", f"{where} 里有多个数值，{stated} 是否取对了项无法确认：{shown}",
            "工程师对照原表核对")


def _stations(out: Findings, req: Any, stations: Any, anchors: set[str]) -> None:
    _duplicates(out, stations.stations, "stations.stations", "工位", "concept")
    processes = {p.id: p for p in req.processes}
    where: dict[str, tuple[int, int]] = {}
    for i, station in enumerate(stations.stations):
        for j, row in enumerate(station.processes):
            path = f"stations.stations[{i}].processes[{j}]"
            if row.id not in processes:
                out.add("error", "unknown_process", path, f"工序 {row.id} 不存在", "改正工序 id")
            elif row.id in where:
                out.add("error", "process_repeated", path, f"工序 {row.id} 分到了多处", "每道工序只分一次")
            else:
                where[row.id] = (i, j)
            _quantity(out, anchors, row.time, path + ".time", "concept")
            if row.time.unit != "s" or row.time.value < 0:
                out.add("error", "time_unit", path + ".time", "工序时间须为非负数、单位 s", "换算成秒")
    for p in processes.values():
        if p.id not in where:
            out.add("error", "process_unassigned", "stations.stations", f"工序 {p.id} 没有分到工位", "分到某个工位")
            continue
        for prior in p.after:
            if prior in where and where[prior] > where[p.id]:
                out.add("error", "order_reversed", "stations.stations",
                        f"工序 {p.id} 排在其前置 {prior} 之前", "调整工位顺序或工位内顺序")


def _takt(out: Findings, req: Any, stations: Any, concept: Any, expansions: dict[str, Any],
          anchors: set[str]) -> set[frozenset[str]]:
    """节拍：工位内按关键路径（不声明并行就是串行），加转运和缓冲。返回可能同时动作的机构对。"""
    # 工序 → 它占用的机构：没有运动的模板机构（底板、支架）不算占用；custom 是否运动不知道，算占用
    serving: dict[str, set[str]] = {}
    busy: dict[str, set[str]] = {}
    for item in concept.instances if concept else []:
        moves = item.template == "custom" or bool((expansions.get(item.id) or {}).get("motions"))
        for s in item.serves:
            serving.setdefault(s.process, set()).add(item.id)
            if moves:
                busy.setdefault(s.process, set()).add(item.id)
    prior = {p.id: p.after for p in req.processes}

    def ancestors(ident: str) -> set[str]:
        seen: set[str] = set()
        todo = list(prior.get(ident, []))
        while todo:
            if (name := todo.pop()) not in seen:
                seen.add(name)
                todo += prior.get(name, [])
        return seen

    together: set[frozenset[str]] = set()
    extra = 0.0
    missing = []
    for name, label in (("transfer", "转运"), ("buffer", "缓冲")):
        q = getattr(stations, name)
        if q is None:
            missing.append(f"{label}时间（stations.{name}）")
            continue
        _quantity(out, anchors, q, f"stations.{name}", "concept")
        if q.unit != "s" or q.value < 0:
            out.add("error", "time_unit", f"stations.{name}", f"{label}时间须为非负数、单位 s", "换算成秒")
        extra += q.value
    shortened: list[str] = []
    for i, station in enumerate(stations.stations):
        ids = [row.id for row in station.processes]
        finish: list[float] = []
        waits: list[set[int]] = []  # 每道工序开始前必然已完成的工序
        for j, row in enumerate(station.processes):
            if row.parallel is None:
                before = set(range(j))
            else:
                if unknown := [x for x in row.parallel.after if x not in ids[:j]]:
                    out.add("error", "parallel_invalid", f"stations.stations[{i}].processes[{j}].parallel.after",
                            f"{unknown} 不是本工位排在 {row.id} 之前的工序", "只写本工位内排在前面的工序 id")
                need = ancestors(row.id)
                before = {k for k in range(j) if ids[k] in row.parallel.after or ids[k] in need
                          or row.id not in serving or ids[k] not in serving  # 不知道谁在做：按串行
                          or busy.get(row.id, set()) & busy.get(ids[k], set())}
            waits.append(before.union(*(waits[k] for k in before)))
            finish.append(row.time.value + max((finish[k] for k in before), default=0.0))
        serial, critical = sum(row.time.value for row in station.processes), max(finish)
        if critical < serial - 1e-9:
            why = "；".join(f"{row.id}：{row.parallel.basis}" for row in station.processes if row.parallel)
            shortened.append(f"{station.id} 串行 {serial:g} s → 并行关键路径 {critical:g} s（{why}）")
        if req.takt and critical + extra > req.takt.value + 1e-9:
            out.add("error", "takt_exceeded", f"stations.stations[{i}]",
                    f"工位 {station.id} 动作 {critical:g} s + 转运缓冲 {extra:g} s 超过节拍 {req.takt.value:g} s",
                    "拆分工位、缩短时间，或给出可并行的依据（processes[].parallel）")
        for j in range(len(ids)):
            for k in range(j):
                if k not in waits[j]:
                    together.update(frozenset((a, b)) for a in busy.get(ids[j], ()) for b in busy.get(ids[k], ()))
    if req.takt and missing:
        out.add("pending", "takt_time_missing", "stations", f"没有给{'、'.join(missing)}，节拍是否满足未决",
                "给出时间和依据；确实没有就填 0 并写依据")
    if shortened:
        out.add("pending", "takt_parallel", "stations", "节拍依赖声明的并行动作，依据未经验证：" + "；".join(shortened),
                "工程师按时序图确认这些动作可以同时进行")
    out.add("pending", "takt_assumption", "stations", "节拍按工位内关键路径加转运、缓冲估算；多工位重叠、等待和加减速未仿真",
            "工程师按时序图复核")
    # 流水线各工位同时节拍：不同工位的机构也可能同时动作
    at = {row.id: station.id for station in stations.stations for row in station.processes}
    together.update(frozenset((a, b)) for p, one in busy.items() for q, other in busy.items()
                    if p in at and q in at and at[p] != at[q] for a in one for b in other)
    return {pair for pair in together if len(pair) == 2}



def _capability(item: Any, expanded: dict[str, Any], ref: str) -> tuple[float, str] | str:
    """能力引用 → (数值, 单位)；取不到返回原因。"""
    kind, _, name = ref.partition(".")
    value, unit = None, ""
    if item.template == "custom":
        if "derived" not in expanded or not (expanded["derived"] or expanded["checks"]):
            return "自定义机构没有计算结果"
        rows = [r for r in expanded["checks"] if r["name"] == name]
        if kind == "check" and rows:
            if not all(r["passed"] for r in rows):
                return f"{ref} 校核不通过"
            value, unit = rows[0]["actual"], rows[0]["unit"]
        elif kind == "derived" and name in expanded["derived"]:
            calc_name = name.partition(".")[0] + "."
            if any(not r["passed"] for r in expanded["checks"] if r["name"].startswith(calc_name)):
                return f"{ref} 所在计算校核不通过"
            value, unit = expanded["derived"][name], unit_of(name.rpartition(".")[2])
        else:
            return f"自定义机构没有 {ref}（可用 derived.<计算名或运动名>.<结果>、check.<计算名>.<结果>）"
    elif kind == "input":
        spec = modules.read(item.template)["input_schema"]["properties"].get(name)
        if spec is None:
            return f"模板没有输入 {name}"
        value = item.inputs[name].value if name in item.inputs else spec.get("default")
        unit = spec.get("x-unit", "")
    elif kind == "derived":
        value = expanded["derived"].get(name)
        unit = next((d["unit"] for d in modules.read(item.template)["derived"] if d["name"] == name), "")
    elif kind == "selected":
        result, _, field = name.partition(".")
        value = expanded["selected"].get(result, {}).get(field)
        unit = found[1] if (found := _NAME_UNIT.search(field)) else ""
    elif row := next((r for r in expanded["checks"] if r["name"] == name), None):
        value, unit = row["actual"], row["unit"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return f"{ref} 没有数值结果"
    return float(value), unit


def _covers(out: Findings, req: Any, concept: Any, expansions: dict[str, Any]) -> None:
    """工艺量和数值验收项与声明承担它的机构能力对照。"""
    processes = {p.id: p for p in req.processes}
    acceptance = {a.id: a for a in req.acceptance}
    covered: set[tuple[str, str]] = set()
    accepted: set[str] = set()
    matched: list[str] = []
    open_quantity: list[str] = []
    open_acceptance: list[str] = []
    for i, item in enumerate(concept.instances):
        for j, serve in enumerate(item.serves):
            for k, cover in enumerate(serve.covers):
                path = f"concept.instances[{i}].serves[{j}].covers[{k}]"
                process = processes.get(serve.process)
                if process is None:
                    continue  # unknown_process 已报
                if cover.quantity is not None:
                    demand, op = process.quantities.get(cover.quantity), ">="
                    name, pending = f"{process.id}.{cover.quantity}", open_quantity
                    if demand is None:
                        out.add("error", "cover_invalid", path, f"工序 {process.id} 没有量 {cover.quantity}",
                                f"可用：{sorted(process.quantities)}")
                        continue
                    covered.add((process.id, cover.quantity))
                else:
                    row = acceptance.get(cover.acceptance)
                    if row is None or (row.processes and process.id not in row.processes):
                        out.add("error", "cover_invalid", path, f"验收项 {cover.acceptance} 不存在或不属于工序 {process.id}",
                                "改正验收项 id 或挂到对应工序的 serves 上")
                        continue
                    demand, op, name, pending = row.limit, row.op, f"验收项 {row.id}", open_acceptance
                    accepted.add(row.id)
                    if demand is None:
                        pending.append(f"{name} 由 {item.id} {cover.capability} 承担，但需求没有数值判据（limit、op）")
                        continue
                expanded = expansions.get(item.id)
                if expanded is None:
                    pending.append(f"{name}：{item.id} 不能展开，没有能力数据")
                    continue
                found = _capability(item, expanded, cover.capability)
                if isinstance(found, str):
                    pending.append(f"{name}：{item.id} 缺数据（{found}）")
                    continue
                value, unit = found
                have, want = workbook.unit_name(unit), workbook.unit_name(demand.unit)
                number = value if have == want else workbook.convert(value, have, want)
                if not have or not want or number is None:
                    pending.append(f"{name}：单位不符或未声明（需求 {demand.unit or '无'}，"
                                   f"{item.id} {cover.capability} 为 {unit or '无'}）")
                    continue
                said = f"{name} 要求 {op}{demand.value:g} {demand.unit}，{item.id} {cover.capability} = {number:.6g}"
                margin = number - demand.value if op == ">=" else demand.value - number
                if margin >= -1e-9 * max(1.0, abs(demand.value)):
                    matched.append(said)
                else:
                    code = "capability_insufficient" if cover.quantity is not None else "acceptance_not_met"
                    out.add("error", code, path, f"不满足：{said}", "换能力足够的机构或改模板输入")
    open_quantity += [f"{p.id}.{name} 没有机构声明承担" for p in req.processes for name in p.quantities
                      if (p.id, name) not in covered]
    open_acceptance += [f"验收项 {a.id} 有数值判据但没有机构声明承担" for a in req.acceptance
                        if a.limit and a.id not in accepted]
    if matched:
        out.add("warning", "capability_declared", "concept",
                "按声明的对应关系核对通过（对应是否恰当由工程师判断）：" + "；".join(matched), "工程师核对对应关系")
    if open_quantity:
        out.add("pending", "capability_unresolved", "concept", "未决：工艺量与机构能力没有对上：" + "；".join(open_quantity),
                "在 concept 的 serves[].covers 里声明承担的能力，或工程师人工核对")
    if bare := [p.id for p in req.processes if not p.quantities]:
        out.add("pending", "capability_unchecked", "concept",
                f"未检查：工序 {'、'.join(bare)} 没有给力、行程、重量等工艺量，机构能力未与工艺需求对照", "工程师人工复核")
    if open_acceptance:
        out.add("pending", "acceptance_unresolved", "concept", "未决：" + "；".join(open_acceptance),
                "补数值判据和 covers 声明，或工程师人工核对")
    if rest := [a.id for a in req.acceptance if a.id not in accepted and not a.limit]:
        out.add("pending", "acceptance_unchecked", "concept",
                f"未检查：验收项 {'、'.join(rest)} 与机构没有对应关系", "工程师人工复核")


# 按单位判断工艺量类别：力、扭矩、质量须有不小于它的计算载荷；长度、角度对照运动行程
_LOAD_UNITS = {"N": "N", "kN": "N", "kgf": "N", "N·m": "N·m", "kgf·cm": "N·m", "g": "kg", "kg": "kg"}
_DIMENSION = {"N": "force", "N·m": "torque", "kg": "mass"}
_TRAVEL_UNITS = {"mm", "cm", "m", "°", "deg"}
_STROKE_NAME = re.compile(r"stroke|travel|行程", re.I)  # 长度量只有这样命名才认定是行程


def _covering_load(loads: list, dimension: str) -> list[tuple[float, str]]:
    """能与该量纲比较的计算载荷 (折算值×分担数, 计算名)；力和质量按重力换算。"""
    factors = {"force": {"force": 1.0, "mass": G}, "mass": {"mass": 1.0, "force": 1 / G},
               "torque": {"torque": 1.0}}[dimension]
    return [(row["value"] * factors[row["dimension"]] * row["share"], row["calc"])
            for row in loads if row["dimension"] in factors]


def _custom_unchecked(out: Findings, processes: dict, item: Any, expanded: dict[str, Any], path: str) -> None:
    missing = []
    motions = expanded.get("motions", {}).values()
    travels = [row["travel_mm"] for row in motions if "travel_mm" in row]
    angles = [abs(row["angle_deg"]) for row in motions if "angle_deg" in row]
    for ident in dict.fromkeys(s.process for s in item.serves):
        for name, q in (processes[ident].quantities if ident in processes else {}).items():
            unit, label = workbook.unit_name(q.unit), f"{ident}.{name}（要求 {q.value:g} {q.unit}）"
            if base := _LOAD_UNITS.get(unit):
                demand = abs(workbook.convert(q.value, unit, base))
                found = _covering_load(expanded.get("loads", []), _DIMENSION[base])
                if not found:
                    missing.append(f"{label}没有同类载荷的计算")
                    continue
                largest, calc_name = max(found)
                if largest < demand * (1 - 1e-9):
                    out.add("error", "calc_load_too_small", f"{path}.custom.calcs",
                            f"{item.id} 的 {label}大于现有计算载荷，最大为 {calc_name} 的 {largest:.6g} {base}",
                            "把计算载荷改到不小于工艺值；确由几处相同结构分担时在该计算上写 share（分担数和依据）")
            elif unit in ("°", "deg"):
                if not angles:
                    missing.append(f"{label}没有回转运动")
                elif max(angles) < abs(q.value) * (1 - 1e-9):
                    missing.append(f"{label}大于回转运动最大转角 {max(angles):g}°，该量是否转角无法判定")
            elif unit in _TRAVEL_UNITS:
                demand = workbook.convert(q.value, unit, "mm")
                if not travels:
                    missing.append(f"{label}没有 motions")
                elif max(travels) < demand * (1 - 1e-9):
                    said = f"{label}大于运动最大行程 {max(travels):g} mm"
                    if _STROKE_NAME.search(name):
                        out.add("error", "motion_stroke_too_small", f"{path}.custom.motions", f"{item.id} 的 {said}",
                                "加大运动两端基准的距离到不小于工艺行程")
                    else:
                        missing.append(said + "，该量是否行程无法判定")
    if missing:
        out.add("pending", "custom_unchecked", path, f"{item.id} 承担的工艺量没有校核：" + "；".join(missing),
                "在 custom.calcs、custom.motions 补计算和运动，或工程师人工复核")
    if weak := expanded.get("weak"):
        out.add("pending", "calc_strength_missing", f"{path}.custom.calcs",
                f"{item.id} 计算了但没有强度判据：" + "；".join(weak), "在 criteria 补应力或安全系数判据")
    if shared := expanded.get("shared"):
        out.add("pending", "calc_load_shared", f"{path}.custom.calcs",
                f"{item.id} 的载荷按分担计：" + "；".join(shared), "工程师确认分担数和受力均匀的依据")


def _custom_results(out: Findings, item: Any, expanded: dict[str, Any], path: str) -> None:
    for row in expanded.get("checks", []):
        if not row["passed"]:
            calc_name = row["name"].partition(".")[0]
            out.add("error", "calc_failed", f"{path}.custom.calcs",
                    f"{item.id} 校核 {row['name']} 不通过：{row['actual']:g} 应 {row['op']} {row['limit']:g} {row['unit']}",
                    f"改计算 {calc_name} 绑定的几何（加大截面、缩短跨度）、降低载荷或换材料后重交 concept；"
                    "不要放宽许用值来消除")
    if unlinked := expanded.get("unlinked"):
        out.add("pending", "calc_geometry_unlinked", f"{path}.custom.calcs",
                f"{item.id} 的几何量未与模型关联：{'、'.join(unlinked)}",
                "用 {part, path} 或 {motion} 绑定到规格里的实际尺寸，或工程师核对手填值")
    if calculations := expanded.get("calculations"):
        out.add("warning", "custom_calculation", f"{path}.custom.calcs",
                f"{item.id} 的计算（基本式，仍须工程师复核工况和绑定是否对应）：" + " | ".join(calculations),
                "工程师核对载荷、约束条件、绑定尺寸和材料取值")
    for i, row in enumerate(item.custom.calcs):
        rows = [*row.inputs.items(), ("share", row.share), *((f"criteria[{k}]", c.limit or c.safety_factor)
                                       for k, c in enumerate(row.criteria))]
        for name, value in rows:
            if getattr(value, "origin", None) == "assumed":
                out.add("warning", "assumed_value", f"{path}.custom.calcs[{i}].{name}",
                        f"假定值 {value.value!r}：{value.basis}", "工程师确认")


def _concept(out: Findings, req: Any, concept: Any, anchors: set[str], expansions: dict[str, Any],
             names: dict[tuple[str, str], str], has_layout: bool) -> None:
    _duplicates(out, concept.instances, "concept.instances", "机构实例", "concept")
    processes = {p.id: p for p in req.processes}
    templates = {e.id: e for e in modules.entries()}
    served: set[tuple[str, str]] = set()
    ports: dict[str, str] = {}
    many: set[str] = set()
    for i, item in enumerate(concept.instances):
        path = f"concept.instances[{i}]"
        for s in item.serves:
            if s.process not in processes:
                out.add("error", "unknown_process", path + ".serves", f"工序 {s.process} 不存在", "改正工序 id")
            elif s.function not in processes[s.process].functions:
                out.add("error", "function_not_required", path + ".serves",
                        f"工序 {s.process} 没有声明功能 {s.function}", "改正功能名，或先在需求里补充")
            else:
                served.add((s.process, s.function))
        for name, value in item.inputs.items():
            _anchors(out, anchors, value.anchor, f"{path}.inputs.{name}.anchor", "concept")
            if value.origin == "assumed":
                out.add("warning", "assumed_value", f"{path}.inputs.{name}", f"假定值 {value.value!r}：{value.basis}",
                        "工程师确认")
        if item.custom:
            for where, value in _sourced(item.custom.calcs, f"{path}.custom.calcs"):
                _anchors(out, anchors, value.anchor, where + ".anchor", "concept")
        if not item.candidates:
            out.add("warning", "single_candidate", path + ".candidates", f"{item.id} 只有一个候选，没有比较记录",
                    "补充比较过的候选和淘汰原因")
        for ref in item.references:
            entry = registry.catalog().entries.get(ref)
            if entry is None or entry.status == "retired":
                out.add("error", "entry_unavailable", path + ".references", f"条目 {ref} 不存在或已停用",
                        "用 cad_find 查可用条目")
            elif entry.status == "draft":
                out.add("warning", "draft_entry", path + ".references", f"引用了未审条目 {ref}", "工程师复核内容")
        if item.template == "custom":
            out.add("warning", "custom_mechanism", path, f"{item.id} 是自定义机构，未经模板校核：{item.custom.note}",
                    "工程师逐项复核受力、干涉和装配")
        else:
            entry = templates.get(item.template)
            if entry is None or entry.status == "retired":
                out.add("error", "entry_unavailable", path + ".template", f"模板 {item.template} 不存在或已停用",
                        "用 cad_find(kind='module') 查可用模板")
                continue
            if entry.status == "draft":
                out.add("warning", "draft_entry", path + ".template", f"模板 {item.template} 尚为草稿，未经署名审批",
                        "工程师复核模板的公式和假设")
            facts = {k: v["default"] for k, v in modules.read(item.template)["input_schema"]["properties"].items()
                     if "default" in v} | {k: v.value for k, v in item.inputs.items()}
            try:
                verdict = modules.applicability(item.template, facts)
            except CadError as exc:
                out.add("error", "applicability_failed", path + ".inputs", exc.message, "改正输入类型和取值")
                continue
            for row in verdict["conditions"]:
                if row["result"] == "未知":
                    out.add("pending", "applicability_unknown", path + ".inputs",
                            f"适用条件 {row['expr']!r} 无法判定", "补齐条件里用到的输入")
                elif row["result"] == "不满足":
                    out.add("error", "not_applicable", path + ".template",
                            f"模板不适用：{row['kind']} {row['expr']!r}", "换模板或改方案")
        try:
            expanded = expand_instance(item)
        except CadError as exc:
            reasons = (exc.details or {}).get("reasons") or [exc.message]
            out.add("error", "expand_failed", path, "；".join(map(str, reasons)), "按原因改输入、规格或换模板")
            continue
        expansions[item.id] = expanded
        if item.template == "custom":
            _custom_results(out, item, expanded, path)
            _custom_unchecked(out, processes, item, expanded, path)
        ports.update({f"{item.id}.{p['name']}": p["kind"] for p in expanded["ports"]})
        many.update(f"{item.id}.{p['name']}" for p in expanded["ports"] if p.get("capacity") == "many")
        specs = expanded["parts"] + ([expanded["assembly"]] if expanded["assembly"] else [])
        for spec in specs:
            for key in ("name", "part_no"):
                if value := spec.get(key):
                    owner = names.setdefault((key, str(value).casefold()), f"{item.id}/{spec['name']}")
                    if owner != f"{item.id}/{spec['name']}":
                        out.add("error", "name_collision", path, f"{key} {value} 与 {owner} 重复", "改名或改图号")
        if not expanded["drawings"]:
            out.add("warning", "custom_mechanism", path + ".custom.drawings", f"{item.id} 没有图纸规格", "补充工程图")
        for text in expanded["assumptions"]:
            if item.template != "custom":
                out.add("warning", "assumed_value", path, f"模板假设：{text}", "工程师确认")
    for p in processes.values():
        for function in p.functions:
            if (p.id, function) not in served:
                out.add("error", "function_uncovered", "concept.instances",
                        f"工序 {p.id} 的功能 {function} 没有机构承担", "增加机构或在现有机构的 serves 里声明")
    used: set[str] = set()
    for i, pair in enumerate(concept.interfaces):
        path = f"concept.interfaces[{i}]"
        ends = (pair.a, pair.b)
        if missing := [e for e in ends if e not in ports]:
            out.add("error", "port_missing", path, f"接口不存在：{missing}", f"可用接口：{sorted(ports)}")
            continue
        if pair.a.split(".")[0] == pair.b.split(".")[0]:
            out.add("error", "port_self", path, "接口两端是同一实例", "配对到另一实例")
        if {ports[pair.a], ports[pair.b]} not in ({"mounting", "output"}, {"interface"}):
            out.add("error", "port_incompatible", path, f"接口类型不相容：{ports[pair.a]} 与 {ports[pair.b]}",
                    "output 配 mounting，interface 配 interface")
        for end in ends:
            if end in used and end not in many:
                out.add("error", "port_reused", path, f"接口 {end} 配对了多次",
                        "每个接口只配一次；只有声明 capacity=many 的接口可配多个机构")
            used.add(end)
    for name, kind in ports.items():
        if name not in used:
            out.add("error" if kind == "interface" else "pending", "port_unpaired", "concept.interfaces",
                    f"接口 {name}（{kind}）未配对", "配对，或由工程师确认它接机架/工件")
    _covers(out, req, concept, expansions)
    open_checks: tuple = ()
    if not has_layout:  # 有布置对象时位姿、包络和取放由 machine 检查，剩余未查项在那里列
        open_checks = (
            ("datum_pose_unchecked", "机构与产品基准的位姿关系未检查"),
            ("assembly_pose_unchecked", "机构间总装位姿和总装配未生成，也未检查机构间干涉与禁区"),
            ("motion_unchecked", "运动时序、可达性、上下料和人机安全未检查"))
    for code, message in open_checks:
        out.add("pending", code, "concept", "未检查：" + message, "工程师人工复核")
    if has_layout and req.keepouts:
        out.add("pending", "keepout_mapping_unchecked", "layout.keepouts",
                "未检查：需求里的禁区与布置禁区的对应关系", "工程师对照原文核对")


def run(project: Project) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """全部检查。返回 (findings, 派生结果)。

    派生结果：expansion 为展开结果摘要（方案不能完整展开时带错误标记）；有布置对象时另有
    assembly、report 两个摘要和 machine（总装包、建议、逐对报告，见 machine.evaluate）。"""
    out = Findings()
    records = {kind: project.get(kind) for kind in UPSTREAM}
    old = stale(project)
    for kind, reason in old.items():
        out.add("error", "stale", kind, reason,
                "用原文件重新调用 cad_project_begin" if kind == "inputs" else f"复核后用 cad_project_put 重新提交 {kind}",
                gate="requirements" if kind in ("inputs", "requirements") else "concept")
    inputs = records["inputs"]["value"]
    anchors = {f"{f['id']}#{key}" for f in inputs["files"] for key in f["anchors"]}
    for i, f in enumerate(inputs["files"]):
        if f["read_status"] != "read":
            out.add("warning", "unread_input", f"inputs.files[{i}]",
                    f"{f['id']} {f['read_status']}：{f['reason']}", "工程师阅读原文件核对", gate="requirements")
    for role, label in (("product", "产品"), ("process", "工艺")):
        if not any(f["role"] == role and f["anchors"] for f in inputs["files"]):
            out.add("pending", "input_missing", "inputs", f"没有读到内容的{label}文件", "补充可读取的文件",
                    gate="requirements")
    models = {kind: KINDS[kind].model_validate(records[kind]["value"]) if records[kind] else None for kind in KINDS}
    expansions: dict[str, Any] = {}
    concurrent: set[frozenset[str]] = set()
    names: dict[tuple[str, str], str] = {}
    if models["requirements"] is None:
        out.add("error", "missing_object", "requirements", "还没有需求", "cad_project_put(kind='requirements')",
                gate="requirements")
    else:
        _values(out, models, inputs["files"])
        _requirements(out, models["requirements"], anchors)
        _workbooks(out, models["requirements"], inputs["files"])
        if models["stations"] is None:
            out.add("error", "missing_object", "stations", "还没有工位划分", "cad_project_put(kind='stations')")
        else:
            _stations(out, models["requirements"], models["stations"], anchors)
        if models["concept"] is None:
            out.add("error", "missing_object", "concept", "还没有方案", "cad_project_put(kind='concept')")
        else:
            _concept(out, models["requirements"], models["concept"], anchors, expansions, names,
                     models["layout"] is not None)
        if models["stations"] is not None:
            concurrent = _takt(out, models["requirements"], models["stations"], models["concept"], expansions, anchors)
    derived: dict[str, Any] = {"expansion": None}
    if models["concept"] is not None:
        complete = len(expansions) == len(models["concept"].instances)
        derived["expansion"] = digest(expansions) if complete else "incomplete"
    if models["layout"] is not None:
        result = machine.evaluate(models["layout"], models["concept"], models["stations"], inputs, expansions, names,
                                  concurrent=concurrent)
        findings = list(result.pop("findings"))
        out.extend(findings)
        if old.keys() & {"concept", "layout"} and result["package"]:
            result.update(package=None, reason="方案或布置已过期")
        derived.update(assembly=digest(result["package"]) if result["package"] else "none",
                       report=digest(dict(findings=findings, rows=result["report"])), machine=result)
    return list(out), derived
