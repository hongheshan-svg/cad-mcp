"""设计项目的五个 MCP 工具。只读写项目目录，不占用 CAD，不能签署审批。
cad_project_get、cad_project_check 只读；begin、put、expand 写项目目录（expand 记录发出过的步骤 issued.json）。

函数在这里定义，由 server.py 套 @safe 后注册。"""
from __future__ import annotations

import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from ..design import approval, check, confirm, inputs, machine, surfaces, workbook
from ..design.expand import MAX_STEPS, TRIAL_NOTE, expand_instance, steps
from ..design.kinds import KINDS, UPSTREAM
from ..design.model import Concept
from ..design.store import Project, design_root, project_dir
from ..design.suggest import suggest
from ..errors import CHECKS_NOT_PASSED, DOC_NOT_FOUND, POLICY_DENIED, SPEC_INVALID, CadError
from ..ir.common import Strict
from ..program import cli_name
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from ..registry.model import digest

ProjectKind = Literal["requirements", "stations", "concept", "layout"]


Part = Annotated[str, Field(
    pattern=r"^(inputs|requirements|stations|concept|layout|inputs/F[0-9]{1,2}(/[0-9]{1,4})?|"
            r"inputs/F[0-9]{1,2}/(solids|planes|holes|bosses|arcs)(\?[a-z_]+=[^&=?]{1,64}(&[a-z_]+=[^&=?]{1,64}){0,7})?|"
            r"inputs/F[0-9]{1,2}/(SO|PL|HO|BO|AR)-[0-9a-f]{10}@[0-9a-f]{8}|findings/[a-z_]{1,48})$",
    description="inputs、requirements、stations、concept、layout；Excel 工艺表明细用 inputs/F2/1；"
                "产品 STEP 的面和孔用 inputs/F1（摘要）、inputs/F1/holes?d=8~9&page=1、inputs/F1/<编号>；"
                "某类检查结果的全部明细用 findings/<code>")]
_SPEC = {"part": PartSpec, "assembly": AssemblySpec, "drawing": DrawingSpec}
FOLD_OVER, FOLD_KEEP = 20, 10  # 同一代码超过 FOLD_OVER 条时只回前 FOLD_KEEP 条加计数


class InputRef(Strict):
    path: str
    role: Literal["product", "process", "other"] | None = None


def _service() -> Any:
    from . import server

    return server.svc()


def _root() -> Path:
    service = _service()
    return getattr(service, "design_root", None) or design_root({}, service.policy.workspace_root)


def cad_project_begin(project: str, files: list[InputRef]) -> dict[str, Any]:
    """建立设计项目并读取产品和工艺文件（绝对路径，须在允许读取的目录内）。读 STEP、PPTX、Excel（xlsx/xlsm/xls）、
    文本和 Markdown，其他格式记为未读取。Excel 工艺表只回结构摘要和候选工序行号。role 可省略，按扩展名推断。项目已存在时：同一组文件内容有变则重新读取（下游随之过期），
    否则报错，用 cad_project_get 续作。
    后续流程：cad_project_get → cad_project_put 需求、工位、方案、布置（layout）→ cad_project_check →
    cad_project_expand → cad_change_begin → cad_build_checked。"""
    policy = _service().policy
    if not files or len(files) > 32:
        raise CadError(SPEC_INVALID, "files 须为 1 到 32 个文件")
    root = _root()
    path = project_dir(root, project)
    exists = next((p for p in root.glob("*") if p.name.casefold() == project.casefold()), None)
    rows = [inputs.read_file(f.path, f.role, f"F{i}", policy.check_read) for i, f in enumerate(files, 1)]
    if len({r["path"] for r in rows}) != len(rows):
        raise CadError(SPEC_INVALID, "同一文件给了多次")
    value = {"files": rows}
    if exists is not None and exists.name != project:
        raise CadError(SPEC_INVALID, f"已有只差大小写的项目 {exists.name}", hint="换一个项目名")
    if exists is not None:
        current = Project.open(root, project)
        with current.lock():
            old = current.get("inputs")["value"]
            if [r["path"] for r in old["files"]] != [r["path"] for r in rows] or old == value:
                raise CadError(SPEC_INVALID, f"设计项目 {project} 已存在",
                               hint="用 cad_project_get 续作；只有原来那组文件内容变化时才能重新读取")
            current.save("inputs", value, {})
    else:
        root.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".new-", dir=root))
        try:
            Project(stage).save("inputs", value, {})
            stage.rename(path)
        except OSError as exc:
            raise CadError(SPEC_INVALID, f"无法建立项目 {project}：{exc}") from None
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    return {"ok": True, "project": project, "reread": exists is not None,
            "files": [{k: r[k] for k in ("id", "path", "role", "read_status", "reason")}
                      | {"facts": _facts(r), "anchors": len(r["anchors"])} for r in rows],
            "next": "cad_project_get(project, part='inputs') 读锚点和原文（Excel 工艺表按 part='inputs/F2/1' 分段读），"
                    "再依次 cad_project_put 需求、工位、方案、布置（layout）"}


def _stage(project: Project, gates: dict) -> str:
    if project.get("requirements") is None or gates["requirements"]["status"] != "valid":
        return "requirements"
    if project.get("stations") is None:
        return "stations"
    return "detail" if gates["concept"]["status"] == "valid" else "concept"


def _segment(record: dict, part: str) -> dict[str, Any]:
    ident, _, number = part.removeprefix("inputs/").partition("/")
    row = next((f for f in record["value"]["files"] if f["id"] == ident), None)
    if row is not None and row["format"] in ("step", "stp") and not number.isdigit():
        return surfaces.query(row, number)
    if row is None or not workbook.is_workbook(row) or not (number or "1").isdigit():
        raise CadError(DOC_NOT_FOUND, f"{ident} 没有这种明细：{part}",
                       hint="分段明细只用于 Excel 输入；面和孔只能查 STEP 产品文件")
    rows, index = workbook.segments(row), int(number or 1)
    if not 1 <= index <= len(rows):
        raise CadError(DOC_NOT_FOUND, f"{ident} 只有 {len(rows)} 段")
    return {"id": ident, "segment": index, "segments": len(rows), "note": workbook.ANCHOR_NOTE,
            "order_note": workbook.ORDER_NOTE, **rows[index - 1]}


def _facts(row: dict) -> dict[str, Any]:
    """返回给调用方的事实：Excel 工艺表和产品几何很大，只给摘要。"""
    if workbook.is_workbook(row):
        return workbook.summary(row)
    geometry = surfaces.geometry_of(row)
    return row["facts"] if geometry is None else row["facts"] | {"geometry": surfaces.summary(geometry, row["id"])}


def _brief(value: dict) -> dict[str, Any]:
    out = []
    for row in value["files"]:
        geometry = surfaces.geometry_of(row)
        if workbook.is_workbook(row) or geometry is not None:
            features = set() if geometry is None else surfaces.anchors(geometry).keys()
            shown = {} if geometry is None else {k: v for k, v in row["anchors"].items() if k not in features}
            row = row | {"facts": _facts(row), "anchors": shown, "anchor_count": len(row["anchors"])}
        out.append(row)
    return {"files": out}


def cad_project_get(project: str,
                    part: Part | None = None,
                    ) -> dict[str, Any]:
    """读项目状态：阶段、待办、过期对象、审批状态和按当前内容推荐的能力库条目。
    part 给对象名时返回该对象全文和 digest（inputs 含全部锚点原文；Excel 工艺表只给摘要，
    明细用 part='inputs/F2/1' 逐段读；产品 STEP 的面、孔编号用 part='inputs/F1/holes'、'inputs/F1/planes?dir=0,0,1' 查，
    供 layout 的基准和目标引用；part='findings/<code>' 取一类检查结果的全部明细）。
    推进顺序：需求、工位、方案、布置（layout）→ cad_project_check → cad_project_expand → cad_change_begin → cad_build_checked。
    to_confirm 是工程师签署时要逐条确认的未决项，只读，MCP 工具不能替工程师确认。"""
    current = Project.open(_root(), project)
    if part is not None and part.startswith("findings/"):
        rows = [f for f in check.run(current)[0] if f["code"] == part.partition("/")[2]]
        return {"ok": True, "project": project, "part": part, "count": len(rows), "value": rows[:200]}
    if part is not None:
        kind = part.partition("/")[0]
        record = current.get(kind)
        if record is None:
            raise CadError(DOC_NOT_FOUND, f"项目 {project} 还没有 {kind}")
        value = _segment(record, part) if "/" in part else (
            _brief(record["value"]) if kind == "inputs" else record["value"])
        return {"ok": True, "project": project, "part": part, "digest": record["digest"],
                "version": record["version"], "value": value}
    findings, derived = check.run(current)
    gates, old = approval.statuses(current, derived, findings), check.stale(current)
    records = {kind: current.get(kind) for kind in UPSTREAM}
    stage = _stage(current, gates)
    todo = [f"{f['path']}：{f['message']} → {f['fix']}" for f in findings if f["level"] == "error" or f.get("blocks")]
    for gate in ("requirements", "concept"):
        if gates[gate]["status"] != "valid" and records[gate] and not approval.blockers(findings, gate) \
                and (gate == "requirements" or gates["requirements"]["status"] == "valid"):
            todo.append(f"请工程师在桌面程序“设计审核”页签署（或命令行：{cli_name()} design approve {project} {gate} --by <姓名>）")
    to_confirm = _to_confirm(current, findings, "concept" if records["concept"] else "requirements")
    if to_confirm["count"] > confirm.MAX_CONFIRM:
        todo.insert(0, f"须逐条确认的未决项 {to_confirm['count']} 条，超过 {confirm.MAX_CONFIRM} 条会拒签，先改方案")
    if gates["concept"]["status"] == "valid":
        if current.get("layout") is None:
            todo.append("多个机构要出总装时，先 cad_project_put(kind='layout') 提交布置")
        todo.append("cad_project_expand 取规格包，cad_change_begin 后交 cad_build_checked")
    return {"ok": True, "project": project, "stage": stage,
            "objects": {kind: {"digest": r["digest"], "version": r["version"], "stale": old.get(kind)}
                        for kind, r in records.items() if r},
            "gates": gates, "findings": Counter(f["level"] for f in findings), "todo": todo[:12],
            "to_confirm": to_confirm,
            "suggested": suggest(stage, (records["requirements"] or {}).get("value"),
                                 (records["concept"] or {}).get("value"))}


def _to_confirm(project: Project, findings: list, gate: str) -> dict[str, Any]:
    record = project.get(f"approval-{gate}")
    done = {r["key"] for r in record["value"].get("confirmations", [])} if record else set()
    rows = confirm.required(approval.scoped(findings, gate))
    items = [r for r in rows if r["kind"] == "confirm"]
    return {"gate": gate, "count": len(items), "max": confirm.MAX_CONFIRM,
            "items": [{"key": r["key"], "code": r["code"], "text": r["text"], "confirmed": r["key"] in done}
                      for r in items[:confirm.MAX_CONFIRM]],
            "limitations": len(rows) - len(items)}


def cad_project_put(project: str, kind: ProjectKind, value: dict[str, Any],
                    base_digest: str | None = None) -> dict[str, Any]:
    """提交需求、工位划分、方案或整机布置（按此顺序；layout：各机构怎么装到一起，有它才检查和展开总装）。value 字段定义用 cad_describe('data/design-<kind>') 读取。
    更新已有对象必须带它当前的 base_digest。上游对象过期时先更新上游。本工具不能写审批。"""
    current = Project.open(_root(), project)
    try:
        model = KINDS[kind].model_validate(value)
    except ValidationError as exc:
        errors = [{"loc": ".".join(map(str, e["loc"])), "msg": e["msg"], "type": e["type"]}
                  for e in exc.errors()[:20]]
        raise CadError(SPEC_INVALID, f"{kind} 不合法：{exc.error_count()} 处",
                       hint=f"用 cad_describe('data/design-{kind}') 查看字段定义", details={"errors": errors}) from exc
    with current.lock():
        record = current.get(kind)
        have = record["digest"] if record else None
        if base_digest != have:
            raise CadError(SPEC_INVALID, f"base_digest 不符，{kind} 当前为 {have}",
                           hint="重新读取当前内容，合并后带它的 digest 提交", details={"current_digest": have})
        old, upstream = check.stale(current), {}
        for name in UPSTREAM[kind]:
            above = current.get(name)
            if above is None or name in old:
                raise CadError(CHECKS_NOT_PASSED, f"上游 {name} {'过期' if above else '还没有'}，先处理它")
            upstream[name] = above["digest"]
        record = current.save(kind, model.model_dump(mode="json"), upstream)
    findings, _ = check.run(current)
    return {"ok": True, "project": project, "kind": kind, "digest": record["digest"], "version": record["version"],
            "findings": Counter(f["level"] for f in findings), "next": "cad_project_check 查看详情"}


def cad_project_check(project: str) -> dict[str, Any]:
    """跑全部检查（提交方案和布置 layout 之后、展开之前调用）。findings 分 error、warning、pending，各带对象路径和改法；exceptions 是须工程师确认的异常清单。
    同一代码超过 20 条时折叠为前 10 条加计数，明细用 cad_project_get(project, part='findings/<code>')。
    有 layout 时另给 suggestions（如底板应开的孔组，不自动改方案）和整机包络汇总 machine。
    ready_to_sign 只表示没有拦截项，签署仍须工程师在命令行完成。"""
    current = Project.open(_root(), project)
    findings, derived = check.run(current)
    order = {"error": 0, "pending": 1, "warning": 2}
    findings.sort(key=lambda f: order[f["level"]])
    return {"ok": True, "project": project, "passed": not any(f["level"] == "error" for f in findings),
            "ready_to_sign": {g: not approval.blockers(findings, g) for g in ("requirements", "concept")},
            "gates": approval.statuses(current, derived, findings), "findings": _fold(findings),
            "exceptions": _fold([f for f in findings if f["code"] in check.EXCEPTIONS]), **_machine(derived)}


def _fold(findings: list[dict]) -> list[dict]:
    counts = Counter((f["level"], f["code"]) for f in findings)
    seen: Counter = Counter()
    out = []
    for f in findings:
        key = (f["level"], f["code"])
        seen[key] += 1
        if counts[key] <= FOLD_OVER or seen[key] <= FOLD_KEEP:
            out.append(f)
        elif seen[key] == counts[key]:
            out.append(dict(level=f["level"], code=f["code"], path="(folded)", gate=f["gate"], count=counts[key],
                            message=f"{f['code']} 共 {counts[key]} 条，只列出前 {FOLD_KEEP} 条",
                            fix=f"cad_project_get(project, part='findings/{f['code']}') 取全部"))
    return out


def _machine(derived: dict) -> dict[str, Any]:
    result = derived.get("machine")
    if result is None:
        return {}
    summary = result["report"][0]["method"] if result["report"] else None
    return {"suggestions": result["suggestions"],
            "machine": {"summary": summary, "assembly_ready": result["package"] is not None, "datums": result["datums"],
                        **({"reason": result["reason"]} if result["reason"] else {}),
                        "rows": [r for r in result["report"][1:] if r["grade"] not in ("E0", "not_checked")][:40]}}


def cad_project_expand(project: str, instance: str | None = None, trial: bool = False) -> dict[str, Any]:
    """把方案展开成规格包。需要总装时先提交布置（layout）。调用 cad_build_checked 前先 cad_change_begin 开变更会话，
    requests 里每一项加上得到的 change_id 即可交给 cad_build_checked（默认只预检，真正建模设 dry_run=false），按顺序执行。
    本工具会在项目目录记录发出过的步骤（issued.json），供建模和发布时核对来源。concept 门未签署或已失效时拒绝；trial=true 出试算，
    图纸技术要求和版本栏标明未经审批。项目有 layout 且不指定 instance 时，末尾追加总装配和总装图（machine 字段说明
    是否包含及原因）；产品不进总装和明细。
    每个步骤带来源标记（CADMCP_DESIGN：TRIAL 或签署摘要），须原样提交，改动后 cad_build_checked 会拒绝；
    试算件不能提交和发布。instances 带各机构接口坐标系和作用点，machine.poses 是各状态解出的位姿，供调整布置。"""
    current = Project.open(_root(), project)
    findings, derived = check.run(current)
    gate = approval.statuses(current, derived, findings)["concept"]
    if not trial:
        if gate["status"] != "valid":
            raise CadError(POLICY_DENIED, "concept 门未签署或已失效，不能展开正式规格",
                           hint="请工程师在桌面程序“设计审核”页签署；仅试算传 trial=true", details={"gate": gate})
        if found := approval.blockers(findings, "concept"):
            raise CadError(CHECKS_NOT_PASSED, "项目检查未通过", details={"findings": found})
    record = current.get("concept")
    if record is None:
        raise CadError(DOC_NOT_FOUND, f"项目 {project} 还没有方案")
    chosen = [m for m in Concept.model_validate(record["value"]).instances if instance in (None, m.id)]
    if not chosen:
        raise CadError(DOC_NOT_FOUND, f"方案里没有实例 {instance}")
    mark = f"TRIAL:{project}" if trial else f"SIGNED:{project}:{current.get('approval-concept')['digest'][:16]}"
    rows, all_steps, expansions = [], [], {}
    for item in chosen:
        out = expansions[item.id] = expand_instance(item)
        made = steps(out, trial=trial, mark=mark)
        all_steps += made
        rows.append(dict(id=item.id, template=item.template, steps=len(made), digest=digest(out),
                         **{k: out[k] for k in ("selected", "derived", "checks", "assumptions", "acceptance",
                                                "ports")}))
    frames = machine.interface_summary(Concept.model_validate(record["value"]), expansions)
    for row in rows:
        row.update(frames[row["id"]])
    extra = {}
    if (result := derived.get("machine")) is not None:
        package = result["package"] if instance is None else None
        info = dict(included=package is not None, products_excluded=result["products"])
        if package:
            made = steps(package, trial=trial, mark=mark)
            all_steps += made
            info.update(assembly=package["assembly"]["name"], state=result["state"], steps=len(made),
                        digest=derived["assembly"])
        else:
            info["reason"] = result["reason"] if instance is None else "只展开单个机构时不出总装"
        info["poses"] = result["poses"]
        extra = {"machine": info}
    approval.record_issue(current, [_SPEC[s["spec"]["kind"]].model_validate(s["spec"]) for s in all_steps])
    return {"ok": True, "project": project, "trial": trial, **({"notice": TRIAL_NOTE} if trial else {}),
            "concept_digest": record["digest"], "instances": rows, **extra,
            "requests": [{"steps": all_steps[i:i + MAX_STEPS]} for i in range(0, len(all_steps), MAX_STEPS)]}
