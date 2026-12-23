"""三道审批门，以及设计项目步骤的标记核验。

drawings 门签的是签审包（gateway/release_gates.py 生成）：图纸 PDF、内容摘要、干涉豁免。
没有设计项目的发布也用同一道门确认干涉豁免。

签署绑定当时的对象摘要、展开结果摘要和逐条确认的未决项，任何一项变了签署即失效。
签署入口只有两个：交互终端里的 sign()（本模块自己检查终端并读取确认，没有参数可以跳过），
和桌面程序“设计审核”页（工程师在界面上逐条作答后经 submit() 提交）。MCP 和 HTTP 接口不提供签署。
两个入口走同一套规则：open_review() 给出审查内容，submit() 逐条取回答、校验并保存。
能操作同一账户终端和文件的人或程序仍可绕过，这不是安全边界。"""
from __future__ import annotations

import hashlib
import json
import sys
import webbrowser
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..errors import CHECKS_NOT_PASSED, POLICY_DENIED, CadError
from ..registry.model import digest
from . import confirm
from .check import EXCEPTIONS, run, stale
from .expand import MARK, TRIAL_NOTE, core_digest, mark_of, names_of
from .store import Project, design_root, project_dir, write_json

GATES = ("requirements", "concept", "drawings")
_BOUND = {"requirements": ("inputs", "requirements"), "concept": ("inputs", "requirements", "stations", "concept")}
# concept 门在项目有布置对象时另外绑定的项；没有布置对象时不出现，旧签署记录按原样判断
_LAYOUT_BOUND = ("layout", "assembly", "report")
PACKAGE = "drawing-package"
_NO_PACKAGE = "还没有图纸签审包，先用 cad_prepare_review 生成"
_ISSUED = "issued.json"  # 本项目发出过的步骤规格摘要，用来认出被删了标记的步骤


def bindings(project: Project, gate: str, derived: dict[str, Any]) -> dict[str, str | None]:
    out = {kind: (record or {}).get("digest") for kind in _BOUND[gate] for record in [project.get(kind)]}
    if gate == "concept":
        out["expansion"] = derived["expansion"]
        if record := project.get("layout"):
            out.update(layout=record["digest"], assembly=derived.get("assembly"), report=derived.get("report"))
    return out


def scoped(findings: list[dict[str, Any]], gate: str) -> list[dict[str, Any]]:
    return [f for f in findings if gate == "concept" or f["gate"] == "requirements"]


def statuses(project: Project, derived: dict[str, Any],
             findings: list[dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    old, out = stale(project), {}
    for gate in ("requirements", "concept"):
        record = project.get(f"approval-{gate}")
        if record is None:
            out[gate] = {"status": "unsigned"}
            continue
        signed, current = record["value"], bindings(project, gate, derived)
        keys = current.keys() | (signed["bound"].keys() & set(_LAYOUT_BOUND))
        changed = sorted({k for k in keys if signed["bound"].get(k) != current.get(k)} | (old.keys() & current.keys()))
        if findings is None:
            findings = run(project)[0]
        changed += confirm.differences(signed.get("confirmations", []), confirm.required(scoped(findings, gate)))
        if gate == "concept" and out["requirements"]["status"] != "valid":
            changed.append("requirements 门")
        out[gate] = {"status": "invalid" if changed else "valid", "by": signed["by"], "at": record["saved_at"],
                     **({"changed": changed} if changed else {})}
    out["drawings"] = drawing_status(project, out)
    return out


def open_project(root: Path, name: str, gate: str) -> Project:
    """打开设计项目；drawings 门也接受只有签审包的单件/改图发布目录。"""
    directory = project_dir(root, name)
    if gate == "drawings" and (directory / f"{PACKAGE}.json").is_file():
        return Project(directory)
    return Project.open(root, name)


def damaged(project: Project, package: dict[str, Any]) -> list[str]:
    """签审包里缺失或被换过的图纸副本。"""
    return [v["file"] for d in package["drawings"] for v in d["views"]
            if not (path := project.path / v["file"]).is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != v["sha256"]]


def _drawing_bindings(project: Project) -> dict[str, str | None]:
    package = project.get(PACKAGE)
    out = {"drawing-package": package["digest"]}
    if package["value"]["design"]:
        record = project.get("approval-concept")
        out["approval-concept"] = record and record["digest"]
    return out


def drawing_status(project: Project, gates: dict[str, Any] | None = None) -> dict[str, Any]:
    """drawings 门状态。工作区里的图纸是否仍与签审包一致，发布时另行核对。"""
    record = project.get("approval-drawings")
    if record is None:
        return {"status": "unsigned"}
    signed, package = record["value"], project.get(PACKAGE)
    if package is None:
        changed = ["签审包缺失"]
    else:
        current = _drawing_bindings(project)
        changed = sorted(k for k in current.keys() | signed["bound"].keys() if current.get(k) != signed["bound"].get(k))
        if damaged(project, package["value"]):
            changed.append("图纸文件")
        if package["value"]["design"]:
            if gates is None:
                findings, derived = run(project)
                gates = statuses(project, derived, findings)
            if gates["concept"]["status"] != "valid":
                changed.append("concept 门")
    return {"status": "invalid" if changed else "valid", "by": signed["by"], "at": record["saved_at"],
            **({"changed": changed} if changed else {})}


def _review_drawings(project: Project) -> tuple[dict, list, list]:
    record = project.get(PACKAGE)
    if record is None:
        raise CadError(CHECKS_NOT_PASSED, _NO_PACKAGE)
    package = record["value"]
    problems = list(package["problems"])
    if package["design"]:
        findings, derived = run(project)
        if statuses(project, derived, findings)["concept"]["status"] != "valid":
            raise CadError(CHECKS_NOT_PASSED, "requirements、concept 门未全部签署或已失效，先签前两道门")
    if broken := damaged(project, package):
        problems.append(f"图纸副本缺失或被改过：{broken}")
    if problems:
        raise CadError(CHECKS_NOT_PASSED, "签审包不完整，拒绝签署：" + "；".join(problems[:8]),
                       hint="按问题处理后重新运行 cad_prepare_review", details={"problems": problems})

    def row(kind: str, text: str, subject: str, basis: Any, *identity: Any) -> dict[str, Any]:
        # basis 是这一条所依据的文件和模型摘要：变了就要重新确认，并标出有变化
        basis = digest(basis)
        return dict(key=digest([kind, text, basis, *identity]), kind=kind, text=text, subject=subject, basis=basis)

    rows = []
    if note := package.get("change_note"):
        rows.append(row("confirm", f"更改说明（签署后印到图纸更改记录）：{note}", "note", package["content"]))
    if package.get("imported"):
        rows.append(row("confirm", f"发布内容含导入的原生件（不是本次按规格建的）：{'、'.join(package['imported'])}",
                        "imported", {name: package["digests"].get(name) for name in package["imported"]}))
    if package.get("external"):
        listed = "；".join(f"{path}（{value[:16]}）" for path, value in sorted(package["external"].items()))
        rows.append(row("confirm", f"引用了工作区以外的文件（不随发布复制）：{listed}", "external", package["external"]))
    if bought := package.get("purchased"):
        rows.append(row("confirm", f"外购件选型（AI 写的依据，请按厂家样本核对型号和余量）：{'；'.join(bought)}", "purchased", bought))
    strength = package.get("strength") or []
    for r in strength:  # 会伤人的和公式算不了的逐条确认，其余合成一条
        if r["injury"] or r["status"] == "engineer":
            detail = "公式不适用，须由工程师另行核算" if r["status"] == "engineer" else "；".join([*r["results"], *r["notes"]])
            rows.append(row("confirm", f"强度 {r['model']}{'（断了会伤人）' if r['injury'] else ''}：受力 {r['load']}。{detail}",
                            f"strength:{r['model']}", [package.get("models"), r]))
    if rest := [r for r in strength if not r["injury"] and r["status"] != "engineer"]:
        rows.append(row("confirm", "强度（手算公式，不是有限元；请核对载荷和许用值）：" + "；".join(
            f"{r['model']} {'不受力' if r['status'] == 'unloaded' else '已计算'}：{r['load']}" for r in rest),
            "strength", [package.get("models"), rest]))
    for assembly in package["interference"]:
        name = assembly["name"]
        geometry = [package.get("models"), package.get("external")]
        if error := assembly.get("error"):
            rows.append(row("confirm", f"干涉检查最近一次报错 {name}：{error}；" + (f"{assembly['reason']}；" if assembly["status"] == "unchecked" else "")
                            + "下列结果是模型未变时此前查出的",
                            f"error:{name}", [geometry, error]))
        rows += [row("confirm", f"干涉豁免 {name}：{' 与 '.join(h['components'])} 重叠 {h['volume_mm3']:g} mm³。"
                                f"AI 给出的原因：{h.get('reason', '无')}",
                     f"exempt:{name}:{'/'.join(h['components'])}", geometry) for h in assembly["hits"]]
        if assembly["status"] == "unchecked" and not package["simulated"]:
            rows.append(row("confirm", f"干涉未检查 {name}：{assembly['reason']}，发布前须由工程师另行确认",
                            f"unchecked:{name}", geometry, record["digest"]))
        if assembly["placeholders"]:
            rows.append(row("confirm", f"{name} 的干涉检查含包络占位件：{'、'.join(assembly['placeholders'])}",
                            f"placeholder:{name}", geometry))
    for drawing in package["drawings"]:
        files = "、".join(Path(v["file"]).name for v in drawing["views"])  # 完整路径在审查内容里
        rows.append(row("drawing", f"图纸 {drawing['name']}（模型 {drawing['model'] or '导入件'}）：{files}",
                        f"drawing:{drawing['name']}", drawing["digest"])
                    | {"key": digest(["drawing", drawing["name"], drawing["digest"]])})
    if (count := sum(r["kind"] == "confirm" for r in rows)) > confirm.MAX_CONFIRM:
        raise CadError(CHECKS_NOT_PASSED, f"须逐条确认的未决项有 {count} 条，超过 {confirm.MAX_CONFIRM} 条，拒绝签署",
                       hint="先改模型消除干涉，把豁免项减下来")
    return _drawing_bindings(project), [], rows


def blockers(findings: list[dict[str, Any]], gate: str) -> list[dict[str, Any]]:
    return [f for f in scoped(findings, gate) if f["level"] == "error" or f.get("blocks")]


def _review(project: Project, gate: str) -> tuple[dict, list, list]:
    """当前绑定、该门范围内的 findings 和须确认条目；不能签时抛错。"""
    if gate == "drawings":
        return _review_drawings(project)
    findings, derived = run(project)
    if gate == "concept" and statuses(project, derived, findings)["requirements"]["status"] != "valid":
        raise CadError(CHECKS_NOT_PASSED, "requirements 门未签署或已失效，先签 requirements")
    if found := blockers(findings, gate):
        raise CadError(CHECKS_NOT_PASSED, f"有 {len(found)} 项错误、过期或未决项，拒绝签署：" + "；".join(
            f"{f['path']} {f['message']}" for f in found[:8]), details={"findings": found})
    rows = confirm.required(scoped(findings, gate))
    if (count := sum(r["kind"] == "confirm" for r in rows)) > confirm.MAX_CONFIRM:
        raise CadError(CHECKS_NOT_PASSED, f"须逐条确认的未决项有 {count} 条，超过 {confirm.MAX_CONFIRM} 条，拒绝签署",
                       hint="先改方案或布置，把未决项减下来（cad_project_get 的 to_confirm 列出明细）")
    return bindings(project, gate, derived), scoped(findings, gate), rows


def _ask(prompt: str) -> str:
    return input(prompt).strip()


def _cancel(message: str) -> CadError:
    return CadError(POLICY_DENIED, message)


class Answers(Protocol):
    """签署过程中向工程师取回答的回调。show 只用于展示。"""

    def show(self, line: str) -> None: ...

    def decide(self, number: int, total: int, row: dict[str, Any]) -> str:
        """返回“接受”或“退回”。"""

    def reason(self, number: int, total: int, row: dict[str, Any]) -> str: ...

    def limits(self, rows: list[dict[str, Any]]) -> str:
        """能力限制说明合并确认，返回“接受”才算数。"""

    def token(self, token: str) -> str:
        """返回工程师输入的确认码。"""


class _Terminal:
    def show(self, line: str) -> None:
        print(line)

    def decide(self, number: int, total: int, row: dict[str, Any]) -> str:
        print(f"[{number}/{total}] {row['text']}")
        return _ask("输入“接受”或“退回”：")

    def reason(self, number: int, total: int, row: dict[str, Any]) -> str:
        return _ask("接受理由：")

    def limits(self, rows: list[dict[str, Any]]) -> str:
        return _ask("阅读以上全部说明后输入“接受”一次确认：")

    def token(self, token: str) -> str:
        return _ask(f"确认签署请输入 {token}，其他任何输入取消：")


@dataclass(frozen=True)
class Review:
    """一次审查看到的内容。提交时重新核对，对象变了就拒签。"""

    gate: str
    bound: dict[str, str | None]
    findings: list[dict[str, Any]]
    rows: list[dict[str, Any]]          # 须确认条目
    previous: dict[str, dict[str, Any]]  # 上次签署时确认过的条目

    @property
    def pending(self) -> list[dict[str, Any]]:
        """本次须工程师作答的条目（内容未变的沿用上次确认）。"""
        return [r for r in self.rows if r["key"] not in self.previous]

    @property
    def carried(self) -> list[dict[str, Any]]:
        return [self.previous[r["key"]] for r in self.rows if r["key"] in self.previous]


CHANGED = "【自上次签署后有变化】"


def open_review(project: Project, gate: str) -> Review:
    """算出该门当前的审查内容；不能签时抛错。只读，不签任何东西。"""
    bound, findings, rows = _review(project, gate)
    record = project.get(f"approval-{gate}")
    previous = {r["key"]: r for r in (record["value"].get("confirmations", []) if record else [])}
    signed = {r["subject"]: r["basis"] for r in previous.values() if "subject" in r}
    rows = [dict(r, text=CHANGED + r["text"], changed=True)
            if r.get("subject") in signed and signed[r["subject"]] != r["basis"] else r for r in rows]
    return Review(gate, bound, findings, rows, previous)


def report(project: Project, review: Review, *, details: bool = False,
           emit: Callable[[str], None] = print) -> None:
    """审查内容（绑定摘要、工艺量及来源、异常清单、假定值），命令行和界面显示同一份。"""
    for name, value in review.bound.items():
        emit(f"  {name}: {value}")
    if review.gate == "drawings":
        return _drawing_summary(project, emit)
    _summary(project, review.gate, emit)
    findings = review.findings
    exceptions = [f for f in findings if f["code"] in EXCEPTIONS and f["code"] != "assumed_value"
                  and confirm.classify(f) is None]
    others = [f for f in findings if f["code"] not in EXCEPTIONS and confirm.classify(f) is None]
    for title, listed in (("异常清单", exceptions), ("其他警告", others)):
        emit(f"{title}：{len(listed)} 项")
        for f in listed:
            emit(f"  [{f['level']}] {f['path']}：{f['message']}")
    _assumed(project, findings, details, emit)


def _confirm(review: Review, by: str, ui: Answers) -> list[dict[str, Any]]:
    """一次处理一条，接受并写理由，或退回。没有“全部接受”。能力限制说明合并成一屏。"""
    from datetime import datetime, timezone

    def record(row, reason):
        if row.get("changed"):
            row = dict(row, text=row["text"].removeprefix(CHANGED))
        return dict(row, decision="accept", reason=reason, by=by,
                    at=datetime.now(timezone.utc).isoformat(timespec="seconds"))

    rows, previous = review.rows, review.previous
    out, fresh = [], {"confirm": [], "drawing": [], "limit": []}
    if carried := review.carried:
        ui.show(f"沿用上次签署的确认（内容未变）：{len(carried)} 条")
        for row in carried:
            ui.show(f"  {row['text']}\n    理由：{row['reason']}（{row['by']} {row['at']}）")
    for row in rows:
        if row["key"] in previous:
            out.append(previous[row["key"]])
        else:
            fresh[row["kind"]].append(row)
    listed = fresh["confirm"] + fresh["drawing"]
    total = len(listed)
    if changed := sum(bool(r.get("changed")) for r in listed):
        ui.show(f"自上次签署后有变化、须重新确认：{changed} 条")
    ui.show(f"须逐条确认的未决项：{len(fresh['confirm'])} 条"
            + (f"；须逐张审查的图纸：{len(fresh['drawing'])} 张" if fresh["drawing"] else ""))
    for number, row in enumerate(listed, 1):
        answer = ui.decide(number, total, row).strip()
        if answer == "退回":
            raise _cancel(f"第 {number} 条被退回，未签署")
        if answer != "接受":
            raise _cancel("没有输入“接受”，未签署")
        if not (reason := ui.reason(number, total, row).strip()):
            raise _cancel("没有写理由，未签署")
        out.append(record(row, reason))
    if fresh["limit"]:
        ui.show(f"平台固定的能力限制说明：{len(fresh['limit'])} 条，需工程师自行复核")
        for row in fresh["limit"]:
            ui.show(f"  {row['text']}")
        if ui.limits(fresh["limit"]).strip() != "接受":
            raise _cancel("能力限制说明未确认，未签署")
        out += [record(row, "能力限制说明合并确认") for row in fresh["limit"]]
    return out


def signer(by: str) -> str:
    by = by.strip()
    if not by or by.casefold() == "ai":
        raise CadError(POLICY_DENIED, "--by 须为签署工程师的姓名")
    return by


def token_of(project: Project, review: Review) -> str:
    return digest(dict(project=project.name, gate=review.gate, bound=review.bound,
                       keys=sorted(r["key"] for r in review.rows)))[:8]


def submit(project: Project, by: str, review: Review, ui: Answers) -> dict[str, Any]:
    """按 review 逐条取回答并签署。只供终端 sign() 和桌面审核页调用。"""
    by, gate = signer(by), review.gate
    confirmations = _confirm(review, by, ui)
    token = token_of(project, review)
    if ui.token(token).strip() != token:
        raise CadError(POLICY_DENIED, "确认码不符，未签署")
    with project.lock():
        again = _review(project, gate)
        if again[0] != review.bound or {r["key"] for r in again[2]} != {r["key"] for r in review.rows}:
            raise CadError(CHECKS_NOT_PASSED, "等待确认期间对象发生变化，未签署，请重新审阅")
        record = project.save(f"approval-{gate}",
                              dict(gate=gate, by=by, bound=review.bound, confirmations=confirmations), {})
    return dict(ok=True, project=project.name, gate=gate, by=by, at=record["saved_at"])


def sign(project: Project, gate: str, by: str, *, details: bool = False,
         open_files: bool = False) -> dict[str, Any]:
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty()):
        raise CadError(POLICY_DENIED, "签署只能在交互终端进行", hint="请工程师本人在命令行运行 cadmcp design approve")
    by = signer(by)
    review = open_review(project, gate)
    print(f"项目 {project.name}，审批门 {gate}，签署人 {by}")
    report(project, review, details=details)
    if open_files and gate == "drawings":
        for path in drawing_files(project):
            webbrowser.open(path.as_uri())
    return submit(project, by, review, _Terminal())


def drawing_files(project: Project) -> list[Path]:
    record = project.get(PACKAGE)
    return [project.path / v["file"] for d in record["value"]["drawings"] for v in d["views"]] if record else []


def _drawing_summary(project: Project, emit: Callable[[str], None]) -> None:
    package = project.get(PACKAGE)["value"]
    if package["simulated"]:
        emit("  注意：模拟目标生成的预览图，不是真机图纸")
    for assembly in package["interference"]:
        text = {"clear": "无干涉", "exempted": f"{len(assembly['hits'])} 项豁免（见下）",
                "placeholders": f"无干涉，但含包络占位件（不是真实几何）：{'、'.join(assembly['placeholders'])}",
                "unchecked": f"未检查（{assembly.get('reason')}）"}.get(assembly["status"], assembly["status"])
        if ignored := assembly.get("ignored"):
            text += f"；另忽略 {ignored['count']} 项不超过 0.001 mm³ 的重叠（最大 {ignored['max_volume_mm3']:g} mm³）"
        if error := assembly.get("error"):
            text += f"；最近一次检查报错：{error}"
        emit(f"  装配 {assembly['name']} 干涉检查：{text}")
    if package.get("change_note"):
        emit(f"  更改说明（签署后印到图纸更改记录）：{package['change_note']}")
    emit(f"  随发布的文件（{len(package.get('files', ()))}）：{'、'.join(package.get('files', ()))}")
    for path, value in sorted(package.get("external", {}).items()):
        emit(f"  外部引用 {path}  {value}")
    for drawing in package["drawings"]:
        for view in drawing["views"]:
            emit(f"  图纸 {drawing['name']}：{project.path / view['file']}")


def _assumed(project: Project, findings: list[dict], details: bool, emit: Callable[[str], None]) -> None:
    """假定值按机构折叠计数，不和须确认项混排。"""
    concept = project.get("concept")
    instances = [i["id"] for i in concept["value"]["instances"]] if concept else []
    groups: dict[str, list] = {}
    for f in findings:
        if f["code"] != "assumed_value":
            continue
        head = f["path"].partition("concept.instances[")[2].partition("]")[0]
        group = instances[int(head)] if head.isdigit() and int(head) < len(instances) else f["path"].split(".")[0]
        groups.setdefault(group, []).append(f)
    emit(f"假定值：{sum(map(len, groups.values()))} 项" + ("" if details or not groups else "（加 --details 看明细）"))
    for group, listed in groups.items():
        emit(f"  {group}：{len(listed)} 项")
        if details:
            for f in listed:
                emit(f"    {f['path']}：{f['message']}")


def _summary(project: Project, gate: str, emit: Callable[[str], None]) -> None:
    for f in project.get("inputs")["value"]["files"]:
        emit(f"  输入 {f['id']} {f['role']} {f['read_status']} {f['path']}")
    req = project.get("requirements")["value"]
    takt = req.get("takt")
    emit(f"  节拍：{takt['value']} {takt['unit']}（{takt['origin']}）" if takt else "  节拍：未给")
    for p in req["processes"]:
        emit(f"  工序 {p['id']}：{p['action']}；前置 {p['after']}；功能 {p['functions']}")
        for name, q in p["quantities"].items():
            emit(f"    工艺量 {name} = {q['value']:g} {q['unit']}（{q['origin']}：{q['basis']}）")
        if not p["quantities"]:
            emit("    工艺量：未给")
    if gate == "concept":
        for s in project.get("stations")["value"]["stations"]:
            emit(f"  工位 {s['id']}：{[(p['id'], p['time']['value']) for p in s['processes']]}")
        for m in project.get("concept")["value"]["instances"]:
            emit(f"  机构 {m['id']}：{m['template']}；{m['reason']}")
            for name, v in m["inputs"].items():
                emit(f"    {name} = {v['value']!r}（{v['origin']}：{v['basis']}）")
        if record := project.get("layout"):
            _layout_summary(record["value"], emit)


def _layout_summary(layout: dict, emit: Callable[[str], None]) -> None:
    info, ground = layout["assembly"], layout["ground"]
    emit(f"  总装 {info['part_no']} {info['title']}；接地 {ground['port']} 于 {ground['origin_mm']}")
    for m in layout["mates"]:
        emit(f"  配对 {m['a']}~{m['b']}：偏移 {m['offset_mm']} 间隙 {m['gap_mm']} 转角 {m['clock_deg']}（{m['origin']}）")
    for row in layout["absolute"]:
        emit(f"  绝对位姿 {row['instance']}：{row['origin_mm']} {row['rotate_deg']}（{row['origin']}：{row['basis']}）")
    for p in layout["placements"]:
        emit(f"  产品 {p['product']}@{p['station']} 放在 {p['on']}")
    emit(f"  状态 {[s['id'] for s in layout['states']]}；目标 {len(layout['targets'])}，禁区 {len(layout['keepouts'])}，"
          f"取放 {len(layout['access'])}")


# ---------------- 设计项目步骤的标记 ----------------
def service_root(service: Any) -> Path | None:
    """服务配置的设计项目根目录；旧用法没有该目录时返回不存在的路径或 None。"""
    if root := getattr(service, "design_root", None):
        return Path(root)
    workspace = getattr(getattr(service, "policy", None), "workspace_root", None)
    return design_root({}, Path(workspace)) if workspace else None


def _ledger(path: Path) -> list[dict[str, Any]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))["entries"]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CadError(CHECKS_NOT_PASSED, f"{path} 损坏，无法核对步骤来源：{exc}",
                       hint="删掉该文件后用 cad_project_expand 重新展开") from None


def record_issue(project: Project, specs: Iterable[Any]) -> None:
    """记下本次展开发出的每个步骤（规格对象）。"""
    with project.lock():
        rows = {(r["digest"], r["mark"]): r for r in _ledger(project.path / _ISSUED)}
        for spec in specs:
            row = dict(digest=core_digest(spec), mark=mark_of(spec), **names_of(spec))
            rows[row["digest"], row["mark"]] = row
        write_json(project.path / _ISSUED, {"entries": list(rows.values())})


def verify_specs(root: Path | None, specs: Iterable[Any], *, release: bool = False) -> None:
    """来自设计项目的步骤：标记须与发出时一致、规格未改、正式件的签署仍有效；release=True 时拒绝试算件。

    没有标记、也和任何发出过的步骤对不上号的规格不受影响。图纸在发布时已并入学习默认值和版本信息，
    release=True 时只核对标记和签署，不比规格摘要。"""
    specs = list(specs)
    ledgers = {p.parent.name: _ledger(p) for p in root.glob(f"*/{_ISSUED}")} if root and root.is_dir() else {}
    if not ledgers and not any(mark_of(s) for s in specs):
        return
    signatures: dict[str, str | None] = {}

    def refuse(name: str, why: str, hint: str = "用 cad_project_expand 重新取步骤，原样提交") -> None:
        raise CadError(CHECKS_NOT_PASSED, f"{name}：{why}", hint=hint)

    for spec in specs:
        mark, core, names = mark_of(spec), core_digest(spec), names_of(spec)
        label = names["name"]
        loose = release and spec.kind == "drawing"
        if mark is None:
            for project, rows in ledgers.items():
                for row in rows:
                    if row["digest"] == core or (row["kind"] == spec.kind and (
                            row["name"] == names["name"] or (names["part_no"] and row["part_no"] == names["part_no"]))):
                        refuse(label, f"与设计项目 {project} 发出的步骤同名或同内容，但没有 {MARK} 标记",
                               "设计项目的步骤用 cad_project_expand 取出后原样提交；正式件须先请工程师签 concept 门。"
                               "与该项目无关的件，停下请工程师确认")
            continue
        state, _, rest = mark.partition(":")
        project_name, _, signature = rest.partition(":")
        rows = ledgers.get(project_name, [])
        if state not in ("TRIAL", "SIGNED") or not any(
                r["mark"] == mark and (r["digest"] == core or (loose and r["name"] == names["name"])) for r in rows):
            refuse(label, f"规格与设计项目 {project_name} 发出的不一致（被改动，或标记不属于它）")
        if state == "TRIAL":
            if spec.kind == "drawing" and not release and (
                    TRIAL_NOTE not in spec.notes or spec.title_block.get("revision") != "TRIAL"):
                refuse(label, "试算图纸的技术要求或版本栏标记被删改")
            if release:
                refuse(label, "是试算件（TRIAL），不能提交或发布", "concept 门签署后用正式展开重新构建")
            continue
        if project_name not in signatures:
            current = Project.open(root, project_name)
            findings, derived = run(current)
            valid = statuses(current, derived, findings)["concept"]["status"] == "valid"
            signatures[project_name] = current.get("approval-concept")["digest"][:16] if valid else None
        if signature != signatures[project_name]:
            refuse(label, f"设计项目 {project_name} 的 concept 签署已失效或已重签", "重新签署后正式展开")
