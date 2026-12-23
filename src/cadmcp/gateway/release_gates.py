"""发布前的两道硬门：装配实体干涉检查、图纸签署。

干涉检查结果绑定当时全部零件和装配文件的摘要，模型一改就失效。非零干涉逐项写原因只是提出豁免，
连同含包络占位件的结果，须由工程师在图纸签署里确认后才能发布；真实 CAD 目标带图纸的发布一律要签署
（只有策略文件能关）。AI 接口不能签署。不能做精确检查的目标（含模拟目标）记为“未检查”，
不冒充通过：设计项目发布时由工程师在签署里看到并确认。
签审包写在设计项目目录（非设计项目写在 release-<项目名>/），签署入口见 design/approval.py。"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..changeset import lock_file, refuse_foreign
from ..design import approval
from ..design.expand import expand_instance, mark_of
from ..design.store import Project, project_dir
from .. import platform_files
from . import breakdown, strength
from ..errors import CHECKS_NOT_PASSED, SPEC_INVALID, CadError
from ..program import cli_name
from ..registry.model import digest

GATE = "interference_clear"
_RECORDS = "interference.json"
_STAMPED = ("revision",)  # 发布时平台写入标题栏的项；更改记录另行忽略


def _sha(path: Path, content=None) -> str:
    try:
        return hashlib.sha256(content(path) if content else path.read_bytes()).hexdigest()
    except OSError as exc:
        raise CadError(CHECKS_NOT_PASSED, f"无法读取 {path.name}，不能确认内容没有变化：{exc}",
                       hint="关闭占用该文件的程序、确认访问权限后重试") from None


def _native(s, adapter, kinds) -> list[Path]:
    """工作区的原生文件，不含 ~$ 占用文件。"""
    return [p for p in adapter.native_documents(s.work, kinds) if not lock_file(p)]


def _files(root: Path) -> list[Path]:
    return sorted((p for p in root.rglob("*") if p.is_file() and not lock_file(p)), key=lambda p: p.as_posix())


def _previews(svc, s, adapter) -> set[str]:
    """模拟目标的预览图：平台按规格生成，盖版本号时重画，内容按规格绑定。"""
    if not getattr(adapter, "simulated", False):
        return set()
    out = set()
    for m in svc.models[s.id].values():
        if m.kind == "drawing":
            for path in (m.extra.get("preview_svg"), *(m.extra.get("preview_pages") or ())):
                if path and Path(path).is_relative_to(s.work):
                    out.add(Path(path).relative_to(s.work).as_posix())
    return out


def _unique_keys(pairs):
    if len(data := dict(pairs)) != len(pairs):
        raise CadError(CHECKS_NOT_PASSED, "图纸规格文件里有重复的键，不能确认内容",
                       hint="重新构建该工程图，由平台重写规格文件")
    return data


def _drawing_spec_file(path: Path) -> bytes:
    """图纸规格内容，去掉发布时平台写入的版本栏和更改记录。其他规格按原始字节取摘要。"""
    raw = path.read_bytes()
    try:
        data = json.loads(raw, object_pairs_hook=_unique_keys)
        data["title_block"] = {k: v for k, v in data.get("title_block", {}).items() if k not in _STAMPED}
        data.pop("revisions", None)
        return json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
    except (ValueError, TypeError, AttributeError):
        return raw


def shipped(svc, s, adapter, root: Path | None = None) -> dict[str, str]:
    """会随发布带出的全部文件 {相对路径: 摘要}。登记工程图的 spec.json 按去掉版本栏后的内容取摘要。"""
    root = root or s.work
    specs = {f"{name}.spec.json" for name, m in svc.models[s.id].items() if m.kind == "drawing"}
    normalize = getattr(adapter, "signature_bytes", None)  # 会在发布时重写图纸的适配器：去掉版本栏后再取摘要
    drawing = adapter.ext["drawing"].casefold()
    previews = _previews(svc, s, adapter)
    return {rel: "preview" if rel in previews else
            _sha(p, _drawing_spec_file if rel in specs else
                 normalize if Path(adapter.document_version(p.name)[0]).suffix.casefold() == drawing else None)
            for p in _files(root) for rel in (p.relative_to(root).as_posix(),)}


def after_rebuild(svc, s, adapter, listed: dict[str, str], rebuilt: list[str]) -> dict[str, str]:
    """发布时平台重建了工程图的目标：只许这些图纸自己的文件与签署时不同。返回新的待发布清单。"""
    current = shipped(svc, s, adapter)
    prefixes = tuple(name.casefold() for name in rebuilt)
    if other := sorted(k for k in listed.keys() | current.keys() if listed.get(k) != current.get(k)
                       and not (prefixes and Path(k).name.casefold().startswith(prefixes))):
        raise CadError(CHECKS_NOT_PASSED, f"发布准备期间工作区文件发生变化：{'、'.join(other[:8])}",
                       hint="重新生成签审包后发布")
    return current


def verify_shipped(svc, s, adapter, listed: dict[str, str], staged: Path) -> None:
    copied = shipped(svc, s, adapter, staged)
    if changed := sorted(k for k in listed.keys() | copied.keys() if listed.get(k) != copied.get(k)):
        raise CadError(CHECKS_NOT_PASSED, f"待发布文件与核对时不一致：{'、'.join(changed[:8])}",
                       hint="不要在发布过程中改动工作区；重新生成签审包后发布")


def _documents(s, adapter, kinds) -> dict[str, str]:
    content = getattr(adapter, "signature_bytes", None)  # 会在发布时重写图纸的适配器：去掉版本栏后再取摘要
    return {p.relative_to(s.work).as_posix(): _sha(p, content) for p in _native(s, adapter, kinds)}


def _exact(adapter) -> bool:
    return adapter.capabilities().get("interference.exact", "none") != "none"


def assemblies(svc, s, adapter) -> dict[str, str]:
    """发布里要做干涉检查的装配：{工作区相对路径: 名称}。登记装配只要顶层（子装配随总装一起检查）。"""
    models = {m.name: m for m in svc.models[s.id].values() if m.kind == "assembly"}
    out = {}
    for name in sorted(svc._top_level_assemblies(models)):
        path = adapter.current_document(models[name].file) or models[name].file
        out[path.relative_to(s.work).as_posix()] = name
    for name, row in svc._continued_native_models(s, adapter).items():
        if row["kind"] == "assembly":
            out.setdefault(row["file"], name)
    known = {adapter.document_key(m.file) for m in models.values()}
    for path, name in svc._edited_assembly_paths(s, adapter).items():
        if adapter.document_key(path) not in known:
            out.setdefault(path.relative_to(s.work).as_posix(), name)
    # 导入的装配没改过也要查
    for path in _native(s, adapter, ("assembly",)):
        if adapter.document_key(path) not in known:
            rel = path.relative_to(s.work).as_posix()
            out.setdefault(rel, rel)
    return out


def _records(s) -> dict[str, Any]:
    try:
        return json.loads((s.out / _RECORDS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def imported(svc, s, adapter) -> list[str]:
    """发布内容里不是本会话按规格建出来的原生件（导入、复制、另存、续用的文件），改没改过都算。"""
    registered = {adapter.document_key(m.file) for m in svc.models[s.id].values()}
    # 从收到的交付包恢复的件同样是外来件，改没改过都算
    registered -= {adapter.document_key(s.work / rel) for rel in s.delivered}
    registered |= {adapter.document_key(path) for path in s.placeholders.values()}
    out = {p.relative_to(s.work).as_posix() for p in _native(s, adapter, ("part", "assembly", "drawing"))
           if adapter.document_key(p) not in registered}
    # 外来的旧版次文件（如 Creo 的 .prt.1）：平台生成了新版次，它仍随发布带出
    native = _native_suffixes(adapter)
    out |= {rel for rel in _foreign(s) if (p := s.work / rel).is_file()
            and Path(adapter.document_version(p.name)[0]).suffix.casefold() in native
            and (adapter.current_document(p) or p) != p}
    return sorted(out)


def _foreign(s) -> set[str]:
    """来自外面的文件（导入的、从交付包恢复的），按工作区相对路径。"""
    return set(s.source_paths) | set(s.delivered)


def _native_suffixes(adapter) -> set[str]:
    return {adapter.ext[kind].casefold() for kind in ("part", "assembly", "drawing")}


def logical_name(adapter, rel: str) -> str:
    """去掉 CAD 版次的相对路径，用来跨版次认同一个件。"""
    return (Path(rel).parent / adapter.document_version(Path(rel).name)[0]).as_posix().casefold()


def require_platform_files(s) -> None:
    """平台写的规格、操作记录不许被直接改写（免签的纯零件发布也一样）。
    改过的操作记录和精简结果移出工作区，重试即可；规格文件须重新构建由平台重写。"""
    changed = [p for p in _files(s.work) if platform_files.altered(p)]
    if not changed:
        return
    names = [p.relative_to(s.work).as_posix() for p in changed]
    for path, name in zip(changed, names):
        if not name.endswith(".spec.json"):
            kept = s.out / "altered-files" / name
            kept.parent.mkdir(parents=True, exist_ok=True)
            path.replace(kept)
    raise CadError(CHECKS_NOT_PASSED, f"平台写出的文件被改过：{'、'.join(names[:8])}",
                   hint="spec.json 用 cad_build 重新构建对应模型由平台重写；其他记录已移到会话 out/altered-files，"
                        "不随发布带出，重新生成签审包后发布")


def external_files(s, adapter) -> dict[str, str]:
    """原生装配、图纸引用到的工作区以外文件 {路径: 摘要}，不会复制进发布目录。"""
    if not adapter.tracks_external_references:
        return {}
    work, out = s.work.resolve(), {}
    assembly = adapter.ext["assembly"].casefold()
    pending = _native(s, adapter, ("assembly", "drawing"))
    while pending:
        path = pending.pop()
        try:
            refs = adapter.reference_paths(path) or set()
        except Exception:  # 读不出引用：如实列出，由签署人判断；发布时另行核对实际引用
            out[str(path)] = "引用无法读取"
            continue
        for ref in refs:
            if str(ref) in out or ref.is_relative_to(work):
                continue
            refuse_foreign(ref, s.policy, s.work)
            out[str(ref)] = _sha(ref) if ref.is_file() else "文件不存在"
            if ref.is_file() and Path(adapter.document_version(ref.name)[0]).suffix.casefold() == assembly:
                pending.append(ref)
    return out


def verify_external(listed: dict[str, str], digests: dict[Path, str]) -> None:
    if changed := sorted(str(p) for p, h in digests.items() if listed.get(str(p)) != h):
        raise CadError(CHECKS_NOT_PASSED, f"外部引用文件与签审清单不一致：{'、'.join(changed[:8])}",
                       hint="重新运行 cad_prepare_review 生成签审包后再签署发布")


def record_failure(s, adapter, path: Path, error: str) -> None:
    """导入装配的检查报错：记“未检查”和原因，发布须由工程师签署确认。
    模型没变时保留此前查出的结果（含干涉项），只补记本次报错；其间引用的外部文件变了，降为“未检查”。"""
    models = _documents(s, adapter, ("part", "assembly"))
    old = _records(s).get(path.relative_to(s.work).as_posix()) or {}
    record = old if old.get("method") and old.get("models") == models else dict(
        status="unchecked", hits=[], unresolved=False, placeholders=[], models=models, external={})
    if changed := _changed(record["external"]):
        record = record | dict(external={p: _current(p) for p in record["external"]},
                               external_changed=sorted({*record.get("external_changed", ()), *changed}))
    _save(s, path, record | dict(error=error, at=datetime.now(timezone.utc).isoformat(timespec="seconds")))


def _current(path: str) -> str | None:
    return _sha(Path(path)) if Path(path).is_file() else None


def _changed(external: dict[str, str | None]) -> list[str]:
    return [p for p, h in external.items() if _current(p) != h]


def _save(s, path: Path, record: dict[str, Any]) -> None:
    records = _records(s)
    records[path.relative_to(s.work).as_posix()] = record
    s.out.mkdir(parents=True, exist_ok=True)
    (s.out / _RECORDS).write_text(json.dumps(records, ensure_ascii=False, default=str), encoding="utf-8")


def record_check(s, adapter, path: Path, result: dict[str, Any], before: dict[str, str],
                 exemptions: list[dict[str, Any]] | None) -> dict[str, Any]:
    """保存一次检查结果。before 是测量前的模型摘要，测量期间模型变了就不记。"""
    exact = str(result.get("method", "")).startswith("exact")
    hits = [dict(components=sorted(row["components"]), volume_mm3=round(row.get("volume_mm3") or 0.0, 3))
            for row in result.get("interferences", ()) if exact and (row.get("volume_mm3") is None
                                                                   or row["volume_mm3"] > 0.001)]
    small = [row["volume_mm3"] for row in result.get("interferences", ())
             if exact and row.get("volume_mm3") is not None and row["volume_mm3"] <= 0.001]
    given = {}
    for row in exemptions or ():
        pair, reason = tuple(sorted(row.get("components") or ())), str(row.get("reason") or "").strip()
        if not reason or not any(tuple(h["components"]) == pair for h in hits):
            raise CadError(SPEC_INVALID, f"豁免项 {list(pair)} 没有对应的精确干涉结果或没写原因",
                           hint="components 原样取本次检查返回的相交组件，reason 写清螺纹旋合、过盈配合等依据；"
                                f"本次相交组件：{[h['components'] for h in hits]}")
        given[pair] = reason
    for hit in hits:
        if reason := given.get(tuple(hit["components"])):
            hit["reason"] = reason
    if before != _documents(s, adapter, ("part", "assembly")):
        raise CadError(CHECKS_NOT_PASSED, "干涉检查期间模型发生变化，结果未记录", hint="重新运行 cad_check_interference")
    external = {str(p): _sha(Path(p)) for p in result.get("references", ())
                if Path(p).is_file() and not Path(p).resolve().is_relative_to(s.work.resolve())}
    record = dict(status="checked" if exact else "unchecked", method=result.get("method"), hits=hits,
                  **({"ignored": dict(count=len(small), max_volume_mm3=max(small))} if small else {}),
                  unresolved=bool(result.get("unconfirmed_interferences") or result.get("partial_occurrence_paths")),
                  placeholders=sorted(map(str, result.get("placeholder_instances") or ())),
                  at=datetime.now(timezone.utc).isoformat(timespec="seconds"), models=before, external=external)
    _save(s, path, record)
    return record


def interference_state(svc, s, adapter) -> dict[str, dict[str, Any]]:
    """每个装配：clear / exempted（有原因，待工程师确认）/ unchecked（目标不能精确检查）通过；其余不通过。"""
    required = assemblies(svc, s, adapter)
    if not required:
        return {}
    records, models, out = _records(s), _documents(s, adapter, ("part", "assembly")), {}
    for file, name in required.items():
        record = records.get(file)
        outside = _changed(record["external"]) if record else []
        row = dict(name=name, passed=False, hits=[], placeholders=[], imported=name not in svc.models[s.id])
        if not _exact(adapter) or (name not in svc.models[s.id] and not adapter.verifies_native_edit_interference):
            row.update(status="unchecked", passed=True, reason="模拟目标不支持精确干涉检查" if getattr(
                adapter, "simulated", False) else f"{adapter.cad} 当前不支持精确干涉检查")
        elif record is None:
            row.update(status="missing", reason="没有做过实体干涉检查")
        elif record["models"] != models:
            row.update(status="stale", reason="检查后模型有改动，结果失效")
        elif outside:
            row.update(status="stale", reason=f"检查后引用的外部文件有变化：{'、'.join(outside[:8])}，结果失效")
        elif record.get("error") and not record.get("method"):
            row.update(status="unchecked", passed=True, reason=f"干涉检查报错：{record['error']}")
        elif record["status"] != "checked" or record["unresolved"]:
            row.update(status="unresolved", reason="检查结果不是完整的精确干涉结果")
        else:
            open_hits = [h for h in record["hits"] if "reason" not in h]
            status = "unexplained" if open_hits else "exempted" if record["hits"] else "clear"
            row.update(status=status, passed=not open_hits, hits=record["hits"], method=record["method"],
                       placeholders=record["placeholders"], at=record["at"],
                       **({"ignored": record["ignored"]} if "ignored" in record else {}))
            if status == "clear" and record["placeholders"]:
                row["status"] = "placeholders"  # 占位件不是真实几何，零干涉须工程师确认
            if open_hits:
                row["reason"] = f"{len(open_hits)} 项干涉没有处理：" + "；".join(
                    f"{' 与 '.join(h['components'])}" + (f" 重叠 {h['volume_mm3']:g} mm³" if h["volume_mm3"] else "")
                    for h in open_hits[:8])
            if changed := record.get("external_changed"):
                row.update(status="unchecked")
                if not open_hits:
                    row["reason"] = (f"引用的外部文件在检查后变了：{'、'.join(changed[:8])}；"
                                     f"最近一次检查报错：{record['error']}")
            if error := record.get("error"):
                row["error"] = error
                if open_hits:
                    row["reason"] += f"；最近一次检查报错：{error}"
        out[file] = row
    return out


def passed(state: dict[str, dict[str, Any]]) -> bool:
    return all(row["passed"] for row in state.values())


def require_interference(state) -> None:
    if failed := {f: r for f, r in state.items() if not r["passed"]}:
        raise CadError(CHECKS_NOT_PASSED, "装配实体干涉门未通过：" + "；".join(
            f"{r['name']} {r['reason']}" for r in failed.values()),
            hint="对每个装配运行 cad_check_interference。有干涉就改模型后重查；螺纹旋合、过盈配合等设计意图内的重叠，"
                 "用 cad_check_interference 的 exemptions 逐项写原因，再 cad_prepare_review，请工程师签署图纸门确认",
            details={"interference": failed})


# ---------------- 签审包 ----------------
def _spec_digest(spec) -> str:
    data = spec.model_dump(mode="json")
    if spec.kind == "drawing":
        data["title_block"] = {k: v for k, v in data["title_block"].items() if k not in _STAMPED}
        data.pop("revisions", None)
    return digest(data)


def content(svc, s, adapter, state=None) -> str:
    """签署绑定的内容：全部原生文件、登记规格、外部组件文件和干涉结论。发布盖版本号不改变它。"""
    state = interference_state(svc, s, adapter) if state is None else state
    files = shipped(svc, s, adapter)
    models = svc.models[s.id]
    rows = strength.load(s.root)
    return digest(dict(**({"strength": {n: r.model_dump(mode="json") for n, r in rows.items()}} if rows else {}),
                       files=files, specs={name: _spec_digest(m.spec) for name, m in models.items()
                                           if m.spec is not None},
                       external=external_files(s, adapter),
                       interference={f: {k: r.get(k) for k in ("status", "hits", "placeholders", "ignored", "error")}
                                     for f, r in state.items()}))


def purchased(s) -> list[str]:
    """拆解表里外购件的选型依据，签审时确认。"""
    plan = breakdown.load(s.root)
    return [f"{i.name} {i.size}：{i.selection or '没写依据'}" for i in plan.items if i.kind == "purchased"] if plan else []


def design_names(svc, s) -> list[str]:
    marks = (mark_of(m.spec) for m in svc.models[s.id].values() if m.spec is not None)
    return sorted({mark.split(":")[1] for mark in marks if mark and mark.startswith("SIGNED:")})


def package_name(s) -> str:
    name = f"release-{s.project}"
    try:
        project_dir(Path("."), name)
    except CadError:
        name = "release-" + digest(s.project)[:12]
    return name


def expected_drawings(project: Project) -> list[str]:
    """当前方案展开出的全部图纸对象（零件、总成名，含总装图）。"""
    from ..design import check
    from ..design.model import Concept

    _, derived = check.run(project)
    drawings = []
    for item in Concept.model_validate(project.get("concept")["value"]).instances:
        drawings += expand_instance(item)["drawings"]
    if (machine := derived.get("machine")) and machine["package"]:
        drawings += machine["package"]["drawings"]
    return sorted({d["model"].casefold() for d in drawings})


def _other_files(svc, s, adapter) -> list[Path]:
    """随发布带出、又不是原生模型和图纸、平台自己写出的文件或模拟预览图的文件：一律要签署人看过。
    外来的文件即使名字被平台重写过也不豁免。"""
    native, previews, foreign = _native_suffixes(adapter), _previews(svc, s, adapter), _foreign(s)
    return [p for p in _files(s.work)
            if Path(adapter.document_version(p.name)[0]).suffix.casefold() not in native
            and (rel := p.relative_to(s.work).as_posix()) not in previews
            and (rel in foreign or not platform_files.known(p))]


def _needs_signature(svc, s, adapter, state) -> bool:
    """豁免、占位件结果一律要工程师签署。其余按策略开关（默认真实 CAD 目标要求、模拟目标不要求）：
    发布内容里有原生图纸、导入的原生件、模型和平台清单以外的文件，或有查不了干涉的导入装配，就要签。"""
    if any(r["hits"] or r["placeholders"] for r in state.values()):
        return True
    wanted = s.policy.require_drawing_signature
    if wanted is None:
        wanted = not getattr(adapter, "simulated", False)
    return wanted and bool(imported(svc, s, adapter) or _native(s, adapter, ("drawing",))
                           or _other_files(svc, s, adapter)
                           or any(r["status"] == "unchecked" and r["imported"] for r in state.values()))


def _drawings(svc, s, adapter, views) -> list[dict[str, Any]]:
    registered = {adapter.document_key(m.file): m for m in svc.models[s.id].values() if m.kind == "drawing"}
    rows, documents = [], _documents(s, adapter, ("part", "assembly"))
    for path in _native(s, adapter, ("drawing",)):
        model = registered.get(adapter.document_key(path))
        name = model.name if model else path.relative_to(s.work).as_posix()
        files = views.get(path)
        if not files and model and getattr(adapter, "simulated", False) and model.extra.get("preview_svg"):
            files = model.extra.get("preview_pages")
            files = [model.extra["preview_svg"], *(files or ())]
        # 所画的是零件时绑定该零件文件；装配图和导入图纸绑定全部模型文件
        target = model and svc.models[s.id].get(model.spec.model)
        drawn = target and target.kind == "part" and adapter.current_document(target.file)
        rows.append(dict(name=name, model=model.spec.model if model else "",
                         digest=digest([_sha(path, getattr(adapter, "signature_bytes", None)),
                                        _spec_digest(model.spec) if model else None,
                                        documents.get(drawn.relative_to(s.work).as_posix()) if drawn else documents]),
                         sources=[Path(f) for f in files or () if Path(f).is_file()]))
    # 随发布带出的 PDF、DXF 等：原样放进签审包给签署人看
    rows += [dict(name=p.relative_to(s.work).as_posix(), model="", digest=digest([_sha(p), documents]), sources=[p])
             for p in _other_files(svc, s, adapter)]
    return rows


def prepare(svc, s, adapter, views: dict[Path, list[Path]], change_note: str | None = None) -> list[dict[str, Any]]:
    """生成或沿用签审包。内容没变且图纸副本完好时沿用旧包，已有签署保持有效。"""
    require_platform_files(s)
    state = interference_state(svc, s, adapter)
    drawings = _drawings(svc, s, adapter, views)
    required = _needs_signature(svc, s, adapter, state)
    if not drawings and not required:
        return []
    root = approval.service_root(svc)
    current = content(svc, s, adapter, state)
    projects = design_names(svc, s)
    out = []
    for name in projects or [package_name(s)]:
        project = Project(project_dir(root, name))
        project.path.mkdir(parents=True, exist_ok=True)
        design = bool(projects)
        with project.lock():
            record = project.get(approval.PACKAGE)
            # 更改说明只属于写它的那次修改：新会话没给说明就用默认文字，不沿用旧的
            last = record["value"].get("change_note", "") if record else ""
            kept = last if record and record["value"].get("session") == s.id else ""
            note = kept if change_note is None else change_note.strip()
            if (record is None or record["value"]["content"] != current or note != last
                    or note and record["value"].get("session") != s.id  # 别的修改签过的同一说明不能顶用
                    or approval.damaged(project, record["value"])):
                folder = project.path / "drawing-files" / current[:16]
                shutil.rmtree(folder, ignore_errors=True)
                folder.mkdir(parents=True)
                rows, problems = [], []
                for number, drawing in enumerate(drawings, 1):
                    files = []
                    for k, source in enumerate(drawing["sources"], 1):
                        copy = folder / f"{number:03}-{k}{source.suffix}"
                        shutil.copyfile(source, copy)
                        files.append(dict(file=copy.relative_to(project.path).as_posix(), sha256=_sha(copy)))
                    if not files:
                        problems.append(f"图纸 {drawing['name']} 没有可打开查看的 PDF")
                    rows.append({k: drawing[k] for k in ("name", "model", "digest")} | {"views": files})
                if design:
                    built = {d["model"].casefold() for d in drawings}
                    if missing := [n for n in expected_drawings(project) if n not in built]:
                        problems.append(f"方案展开出的图纸还没建：{'、'.join(missing)}")
                # 发布时也查这一条：先签后补图的话，签署会作废，工程师得再签一次
                if svc.require_breakdown and (undrawn := svc._undrawn_parts()[0]):
                    problems.append(f"还有自制零件没有零件图：{'、'.join(undrawn)}")
                if svc.require_breakdown:
                    problems += svc._strength_problems()
                if GATE in s.policy.commit_requires:
                    problems += [f"装配 {r['name']}：{r['reason']}" for r in state.values() if not r["passed"]]
                record = project.save(approval.PACKAGE, dict(
                    design=design, content=current, drawings=rows, problems=problems, change_note=note,
                    session=s.id, digests=shipped(svc, s, adapter),
                    **({"purchased": bought} if (bought := purchased(s)) else {}),
                    **({"strength": svc._strength()[0]} if strength.load(s.root) else {}),
                    models=_documents(s, adapter, ("part", "assembly")),
                    files=sorted(shipped(svc, s, adapter)), imported=imported(svc, s, adapter),
                    external=external_files(s, adapter),
                    interference=list(state.values()), required=design or required,
                    simulated=bool(getattr(adapter, "simulated", False))), {})
        value = record["value"]
        out.append(dict(
            project=name, directory=str(project.path), required=value["required"], problems=value["problems"],
            files=[str(project.path / v["file"]) for d in value["drawings"] for v in d["views"]],
            sign=f"请工程师本人在桌面程序“设计审核”页，或命令行运行 {cli_name()} design approve {name} drawings --by 姓名"))
    return out


def signoff(svc, s, adapter, state) -> dict[str, Any]:
    """发布时核对图纸签署。设计项目件和 _needs_signature 的发布必须有效，否则记“图纸未经签署”。"""
    root = approval.service_root(svc)
    projects = design_names(svc, s)
    required = bool(projects) or _needs_signature(svc, s, adapter, state)
    current, signatures, why = None, [], []
    for name in projects or [package_name(s)]:
        directory = project_dir(root, name)
        project = Project(directory)
        package = project.get(approval.PACKAGE) if directory.is_dir() else None
        if package is None:
            why.append(f"{name} 还没有签审包")
            continue
        current = current or content(svc, s, adapter, state)
        signed = approval.drawing_status(project)
        if package["value"]["content"] != current:
            why.append(f"{name} 的图纸、模型或干涉结果在生成签审包后变了")
        elif signed["status"] != "valid":
            why.append(f"{name} 的 drawings 门" + ("未签署" if signed["status"] == "unsigned" else
                                                  "已失效：" + "、".join(signed["changed"])))
        else:
            value = project.get("approval-drawings")["value"]
            signatures.append(dict(project=name, by=value["by"], at=signed["at"], bound=value["bound"],
                                   confirmations=value["confirmations"],
                                   change_note=package["value"].get("change_note", "")
                                   if package["value"].get("session") == s.id else ""))
    if required and why:
        raise CadError(CHECKS_NOT_PASSED, "图纸签署门未通过：" + "；".join(why),
                       hint="运行 cad_prepare_review 生成签审包，请工程师本人在桌面程序“设计审核”页或命令行 "
                            "cadmcp design approve <项目> drawings 打开图纸并签署；签署后不要再改模型和图纸，直接发布。"
                            "AI 不能代签")
    if why:
        return dict(status="unsigned", note="图纸未经签署", reasons=why, signatures=signatures)
    return dict(status="signed", signatures=signatures)
