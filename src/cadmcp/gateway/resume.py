"""没提交的会话接着画：恢复记录、查找未完成会话、重启后从磁盘恢复。

每次改动模型后把恢复所需信息原子写入会话目录的 resume.json（规格、文件名、SHA-256、依赖、检查点标签、
目标标识、导入来源）。记录只说明“平台上次建出的是什么”，不存测量值：恢复时逐个核对摘要，实测值从 CAD 重读。
审核、签署、校验门状态一律不恢复。被手工改过、丢失或被占用的文件不覆盖、不删除，对应模型不登记。
"""
from __future__ import annotations

import functools
import json
import logging
import os
import time
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import output_areas, platform_files
from ..adapters.base import BuildResult
from ..adapters.mock import MockAdapter
from ..changeset import ChangeSession, _sha256
from ..errors import CHECKS_NOT_PASSED, POLICY_DENIED, SPEC_INVALID, CadError
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from ..ir.resolve import resolve_part
from .project_progress import _atomic_write

if TYPE_CHECKING:
    from .service import CadService, Model, Target

log = logging.getLogger("cadmcp")

RECORD = "resume.json"
VERSION = 1
_SPECS = {"part": PartSpec, "assembly": AssemblySpec, "drawing": DrawingSpec}
_STATUS_TEXT = {
    "changed": "文件在 CadMCP 之外被改过",
    "missing": "文件不见了",
    "in_use": "文件正被占用（旁边有 ~$ 占用文件或读不了）",
    "dependency": "它引用的模型没有恢复",
}


def records_state(fn):
    """改动模型的操作：进来先记下被外部改过的文件，出去（成败都算）把当前状态写入恢复记录。"""
    @functools.wraps(fn)
    def wrapper(service: CadService, *args, **kwargs):
        tracker = service.resume_tracker
        if tracker.depth == 0:
            tracker.before(service)
        tracker.depth += 1
        try:
            return fn(service, *args, **kwargs)
        finally:
            tracker.depth -= 1
            if tracker.depth == 0:
                tracker.save(service)
    return wrapper


def _rel(s: ChangeSession, path: Path) -> str:
    """工作区内用相对路径，外部文件用绝对路径。"""
    try:
        return Path(path).resolve().relative_to(s.work.resolve()).as_posix()
    except (ValueError, OSError):
        return str(path)


def _locate(s: ChangeSession, name: str) -> Path:
    path = Path(name)
    return path if path.is_absolute() else s.work / path


class Tracker:
    """维护各会话的恢复记录。写记录的任何失败只记 warning，不影响建模结果。"""

    def __init__(self):
        self.depth = 0
        self._hashes: dict[Path, tuple[tuple[int, int, int], str]] = {}
        self._entries: dict[str, dict[str, tuple[Any, dict]]] = {}  # change_id → 名称 → (Model 对象, 记录)
        self._outside: dict[str, dict[tuple[str, str], Any]] = {}  # change_id → (名称, 文件) → 被外部改动时的 Model 对象

    def sha(self, path: Path) -> str | None:
        try:
            info = path.stat()
            stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
            hit = self._hashes.get(path)
            if hit and hit[0] == stamp:
                return hit[1]
            digest = _sha256(path)
        except OSError:
            return None
        self._hashes[path] = (stamp, digest)
        return digest

    def before(self, service: CadService, session: ChangeSession | None = None) -> list[str]:
        """返回相对上次记录被外部改过（或不见了）的文件。"""
        changed: set[str] = set()
        try:
            s = session or service.sessions.get(service.current or "")
            if s is None:
                return []
            outside = self._outside.setdefault(s.id, {})
            for model, entry in self._entries.get(s.id, {}).values():
                for name, digest in (*entry["files"].items(), *entry["refs"].items()):
                    if digest is not None and self.sha(_locate(s, name)) != digest:
                        outside[model.name, name] = model
                        changed.add(str(_locate(s, name)))
        except Exception:  # noqa: BLE001  记录是附带功能
            log.warning("核对恢复记录失败", exc_info=True)
        return sorted(changed)

    def save(self, service: CadService, session: ChangeSession | None = None) -> None:
        try:
            s = session or service.sessions.get(service.current or "")
            if s is None or not s.root.is_dir():
                return
            self._write(service, s)
        except Exception:  # noqa: BLE001
            log.warning("写恢复记录失败，重启后可能接不上这次的改动：%s", service.current, exc_info=True)

    def _entry(self, service: CadService, s: ChangeSession, t: Target, model: Model) -> dict:
        previous = self._entries.get(s.id, {}).get(model.name)
        old = previous[1] if previous and previous[0] is model else None
        outside = self._outside.get(s.id, {})

        def digest(name: str, recorded: dict) -> str | None:
            # 外部改过的文件保留平台上次写出的摘要；这次操作重建出新模型对象时才换成新摘要
            key = model.name, name
            if key in outside and outside[key] is model and name in recorded:
                return recorded[name]
            outside.pop(key, None)
            return self.sha(_locate(s, name)) or recorded.get(name)

        recorded_files = old["files"] if old else {}
        files = {}
        rel = _rel(s, model.file)
        files[rel] = digest(rel, recorded_files)
        sidecar = model.file.with_name(model.name + ".spec.json")
        if sidecar.is_file() or _rel(s, sidecar) in recorded_files:
            files[_rel(s, sidecar)] = digest(_rel(s, sidecar), recorded_files)
        if old and files[rel] == old["files"].get(rel):
            names = list(old["refs"])
        else:
            names = self._references(service, s, t, model)
        refs = {name: digest(name, old["refs"] if old else {}) for name in names}
        spec = model.spec
        exclude = spec.implicit_layout_fields() if isinstance(spec, DrawingSpec) else set()
        entry = {
            "name": model.name, "kind": model.kind,
            "spec": json.loads(spec.model_dump_json(exclude=exclude)),
            "file": rel, "files": files, "refs": refs, "deps": sorted(model.deps),
            "regen": model.regen["status"], "needs_rebuild": model.needs_rebuild,
            "edited_outside_spec": model.edited_outside_spec, "spec_basis_sha256": model.spec_basis_sha256,
            # 出错结论要带过去：重启不能把没通过的模型变成通过
            "errors": [f for f in model.findings if f.get("severity") == "error"],
            "placeholder_instances": model.extra.get("placeholder_instances"),
        }
        self._entries.setdefault(s.id, {})[model.name] = (model, entry)
        return entry

    def _references(self, service: CadService, s: ChangeSession, t: Target, model: Model) -> list[str]:
        if model.kind == "part":
            return []
        found = None
        try:
            found = t.adapter.reference_paths(model.file)
        except Exception:  # noqa: BLE001  读不到时按登记的依赖算
            log.warning("读不到 %s 的引用清单", model.name, exc_info=True)
        if found is None:
            models = service.models[s.id]
            found = service._registered_native_references(s, models).get(model.file, set())
        return sorted(_rel(s, path) for path in found)

    def _write(self, service: CadService, s: ChangeSession) -> None:
        t = service.targets.get(s.target_id)
        if t is None:
            return
        info = t.describe()
        models = service.models.get(s.id, {})
        cached = self._entries.get(s.id, {})
        for name in [n for n in cached if n not in models]:
            del cached[name]
        entries = [self._entry(service, s, t, model) for model in models.values()]
        entries += [entry for name, entry in s.unresolved.items() if name not in models]
        record = {
            "version": VERSION, "change_id": s.id, "project": s.project, "target": s.target_id,
            "identity": {key: info.get(key) for key in ("id", "cad", "version", "adapter")},
            "output_dir": str(s.output_dir) if s.output_dir else None,
            "model_dir": str(s.work), "export_dir": str(s.out),
            "history_root": str(s.history_root) if s.history_root else None,
            "base_revision": s.base_revision, "base_delivery": s.base_delivery,
            "sources": s.source_paths,
            "native_edits": bool(s.edits or s.verified_native_edits or s.restored_native_models),
            "committed": s.committed, "supersedes": s.supersedes, "checkpoints": s.checkpoints,
            "updated": datetime.now().isoformat(timespec="seconds"),
            "placeholders": {**s.guarded_placeholders,
                             **{code: {"file": _rel(s, path), "sha256": self.sha(path)}
                                for code, path in s.placeholders.items()}},
            "platform_files": {_rel(s, path): self.sha(path) for path in s.work.rglob("*")
                               if path.is_file() and platform_files.known(path) and not platform_files.altered(path)},
            "models": entries,
        }
        _atomic_write(s.root / RECORD, record)


# ---------------- 查找未完成会话 ----------------
def _same_dir(a: str | Path | None, b: str | Path | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        if os.path.samefile(a, b):
            return True
    except OSError:
        pass
    return str(a).casefold() == str(b).casefold()


def _row(change_id, project, target, output_dir, model_dir, names, updated, **extra) -> dict[str, Any]:
    return {"change_id": change_id, "project": project, "target": target,
            **({"output_dir": str(output_dir)} if output_dir else {}), "model_dir": str(model_dir),
            "models": len(names), "model_names": sorted(names)[:20], "updated": updated, **extra}


def _memory_row(service: CadService, s: ChangeSession) -> dict[str, Any]:
    models = service.models[s.id]
    names = [*models, *(n for n in s.unresolved if n not in models),
             *(n for n in s.restored_native_models if n not in models)]
    try:
        updated = datetime.fromtimestamp((s.root / "changeset.jsonl").stat().st_mtime).isoformat(timespec="seconds")
    except OSError:
        updated = ""
    return _row(s.id, s.project, s.target_id, s.output_dir, s.work, names, updated, resumable=True, in_memory=True,
                empty=not (names or s.source_paths or s.edits or s.base_revision or s.base_delivery),
                supersedes=list(s.supersedes))


def refusal(record: dict[str, Any]) -> str | None:
    """这个会话重启后不能安全恢复的原因。"""
    if record.get("version") != VERSION:
        return "恢复记录的格式版本不认识"
    if record.get("base_revision") is not None:
        return (f"它是从已发布版本 {record['base_revision']} 续版的会话，签署、来源记录不能从记录里重建；"
                f"请用 base_revision=\"{record['base_revision']}\" 和 existing=\"new\" 重新续版")
    if record.get("base_delivery") is not None:
        return "它是从交付包续改的会话；请用 base_delivery 和 existing=\"new\" 重新续改"
    if record.get("sources"):
        return "它导入过已有文件（" + "、".join(sorted(record["sources"].values())[:3]) + \
            "），来源保护记录不能重建；请用原来的 sources 和 existing=\"new\" 重新开始"
    if record.get("native_edits"):
        return "它直接修改过原生文件（cad_edit_existing 一类），修改的核对记录不能重建"
    return None


def _disk_row(root: Path) -> dict[str, Any] | None:
    """磁盘上一个没提交会话的摘要；已提交、目录没了、读不出来历的返回 None。"""
    path = root / RECORD
    try:
        if path.is_file():
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["committed"] or record["change_id"] != root.name:
                return None
            names = [m["name"] for m in record["models"]]
            work = Path(record["model_dir"])
            if not work.is_dir():
                return None
            why = refusal(record)
            return _row(record["change_id"], record["project"], record["target"], record["output_dir"], work, names,
                        record["updated"], resumable=why is None, **({"reason": why} if why else {}),
                        in_memory=False, supersedes=record.get("supersedes", []),
                        empty=not (names or record["sources"] or record["native_edits"]
                                   or record["base_revision"] is not None or record["base_delivery"] is not None))
        # 0.0.1 之前的会话没有恢复记录
        journal = root / "changeset.jsonl"
        if not journal.is_file():
            return None
        begin, names, updated = None, set(), ""
        with journal.open(encoding="utf-8") as lines:
            for line in lines:
                row = json.loads(line)
                updated = row["t"]
                if row["op"] == "begin":
                    begin = row["args"]
                elif row["op"] == "commit":
                    return None
                elif row["op"].startswith(("build_", "restore_part")) and "name" in row["args"]:
                    names.add(row["args"]["name"])
        if begin is None or not (names or begin.get("sources")):
            return None
        work = output_areas.work_and_out(root)[0]
        if not work.is_dir():
            return None
        return _row(root.name, begin["project"], begin["target"], begin.get("output_dir"), work, list(names), updated,
                    resumable=False, in_memory=False, supersedes=[], empty=False,
                    reason="它是旧版本建的会话，没有恢复记录，接不上；文件还在上面的目录里")
    except (OSError, ValueError, KeyError, TypeError, CadError):
        log.warning("读不出会话 %s 的记录", root.name, exc_info=True)
        return None


def unfinished(service: CadService) -> list[dict[str, Any]]:
    """全部没提交的会话（内存和磁盘），最近的在前。"""
    rows = [_memory_row(service, s) for s in service.sessions.values() if not s.committed and s.work.is_dir()]
    workspace = service.policy.workspace_root
    if workspace.is_dir():
        rows += [row for root in workspace.glob("c-*")
                 if root.name not in service.sessions and root.is_dir() and (row := _disk_row(root))]
    return sorted(rows, key=lambda r: (r["updated"], r["change_id"]), reverse=True)


def same_project(rows: list[dict], project: str, output_dir: Path | None, target: str) -> list[dict]:
    return [r for r in rows if r["project"] == project
            and (_same_dir(r.get("output_dir"), output_dir) if output_dir is not None
                 else r.get("output_dir") is None and r["target"] == target)]


def superseded(service: CadService) -> set[str]:
    """用户已经明确另起一份的旧会话，不再拦新建。顶替它的会话提交以后照样算数。"""
    found = {cid for s in service.sessions.values() for cid in s.supersedes}
    workspace = service.policy.workspace_root
    for path in workspace.glob(f"c-*/{RECORD}") if workspace.is_dir() else ():
        try:
            found.update(json.loads(path.read_text(encoding="utf-8")).get("supersedes", []))
        except (OSError, ValueError, AttributeError, TypeError):
            log.warning("读不出恢复记录 %s", path, exc_info=True)
    return found


def public(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in ("supersedes", "empty", "in_memory")}


def blocked(project: str, rows: list[dict]) -> CadError:
    latest = next((r for r in rows if r["resumable"]), rows[0])
    more = f"（另有 {len(rows) - 1} 个，见 details.unfinished）" if len(rows) > 1 else ""
    message = (f"项目 {project} 还有没提交的会话 {latest['change_id']}{more}：{latest['models']} 个模型，"
               f"文件夹 {latest['model_dir']}，最后改动 {latest['updated']}")
    if latest["resumable"]:
        hint = ('接着画：原样再调一次 cad_change_begin，加 existing="continue"（指定某个就传它的 change_id）。'
                '确实要另起一份（会另建 项目名-2 一类文件夹）：加 existing="new"，先确认用户要这样')
    else:
        hint = (f"这个会话接不上：{latest['reason']}。把这个情况和文件夹告诉用户；"
                '要重新开始就加 existing="new"（原文件不会被改动）')
    return CadError(SPEC_INVALID, message, hint=hint, details={"unfinished": [public(r) for r in rows]})


# ---------------- 从磁盘恢复 ----------------
def _refuse(message: str, hint: str) -> CadError:
    return CadError(CHECKS_NOT_PASSED, message, hint=hint)


def _file_status(tracker: Tracker, s: ChangeSession, name: str, expected: str | None) -> str | None:
    path = _locate(s, name)
    if not path.exists():
        return "missing"
    if path.with_name("~$" + path.name).exists() or tracker.sha(path) is None:
        return "in_use"
    return None if tracker.sha(path) == expected else "changed"


def _changed_row(entry: dict, status: str, files: list[str], s: ChangeSession) -> dict[str, Any]:
    action = {
        "changed": "问用户：要保留手改版本，先请用户把文件改名或移走，再用原规格 cad_build_* 重建；平台不会覆盖它",
        "missing": "用户能找回原文件就放回原处后重启 CadMCP 再接着画；否则用原规格 cad_build_* 重建",
        "in_use": "请用户在 CAD 里保存并关闭它（残留的 ~$ 文件由用户确认后删除），再重启 CadMCP 接着画",
        "dependency": "先处理它引用的模型，再用原规格 cad_build_* 重建它",
    }[status]
    return {"model": entry["name"], "kind": entry["kind"], "status": status, "reason": _STATUS_TEXT[status],
            "files": [str(_locate(s, name)) for name in files], "spec": entry["spec"], "action": action}


def evaluate(tracker: Tracker, s: ChangeSession, entries: list[dict]) -> tuple[list[dict], dict[str, tuple[str, list]]]:
    """按依赖顺序返回 (可恢复记录, {名称: (状态, 问题文件)})。"""
    by_name = {e["name"]: e for e in entries}
    graph = {e["name"]: [d for d in e["deps"] if d in by_name] for e in entries}
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError:
        raise _refuse("恢复记录里的依赖成环", '用 existing="new" 重新开始') from None
    ok, bad = [], {}
    for name in order:
        entry = by_name[name]
        found: dict[str, list] = {}
        for file, expected in (*entry["files"].items(), *entry["refs"].items()):
            if status := _file_status(tracker, s, file, expected):
                found.setdefault(status, []).append(file)
        own = {status: [f for f in files if f in entry["files"]] for status, files in found.items()}
        status = next((k for k in ("in_use", "changed", "missing") if own.get(k)), None)
        if status:
            bad[name] = status, own[status]
        elif found or any(d in bad or d not in by_name for d in entry["deps"]):
            files = [f for rows in found.values() for f in rows]
            files += [by_name[d]["file"] for d in entry["deps"] if d in bad]
            bad[name] = "dependency", sorted(set(files))
        else:
            ok.append(entry)
    return ok, bad


def _readback(t: Target, s: ChangeSession, entry: dict, spec) -> BuildResult:
    """实测值从 CAD 重读，不用记录里的旧值。"""
    adapter = t.adapter
    path = s.work / entry["file"]
    regen = {"status": entry["regen"], "errors": [], "warnings": []}
    extra = {"placeholder_instances": entry["placeholder_instances"]} if entry.get("placeholder_instances") else {}
    if isinstance(adapter, MockAdapter):  # 模拟目标没有回读能力，模拟文件本身就是它的“CAD”
        summary = adapter._read(path).get("summary") or {}
        measured = {"mass_kg": summary.get("mass_kg"), "bbox_mm": summary.get("bbox_mm"), "source": "estimate"}
        return BuildResult(path, regen, {} if entry["kind"] == "drawing" else measured, extra)
    expected = {_locate(s, name).resolve() for name in entry["refs"]}
    if entry["kind"] == "part" and entry["regen"] == "ok":
        native = adapter.read_recovery_part(path, spec, resolve_part(spec))
    else:
        native = adapter.read_cold_native(path, expected)
    actual = {Path(item).resolve() for item in native.get("references", ())}
    if (native.get("source") != "cad" or Path(native.get("file", "")).resolve() != path.resolve()
            or native.get("kind") != entry["kind"] or native.get("unresolved_references") or native.get("dangling")
            or entry["kind"] != "part" and "references" in native and actual != expected):
        raise _refuse(f"{entry['name']} 的 CAD 回读和记录对不上", "在 CAD 里检查这个文件的引用；问题解决后重试")
    return BuildResult(path, regen, native, extra)


def restore(service: CadService, change_id: str) -> tuple[ChangeSession, list[dict]]:
    """把磁盘上的会话装回内存。全部成功才登记；失败时不留半途状态，不动用户文件。"""
    tracker = service.resume_tracker
    root = service.policy.workspace_root / change_id
    try:
        record = json.loads((root / RECORD).read_text(encoding="utf-8"))
        if record.get("change_id") != change_id or record.get("committed"):
            raise _refuse(f"会话 {change_id} 已提交或记录不匹配", "用 base_revision 续版")
        if why := refusal(record):
            raise _refuse(f"会话 {change_id} 不能接着画：{why}", f"文件在 {record.get('model_dir')}")
        t = service._target(record["target"])
        info = t.describe()
        then = record["identity"]
        differs = [f"{k}：原来 {then.get(k)}，现在 {info.get(k)}" for k in ("id", "cad", "version", "adapter")
                   if info.get(k) != then.get(k)]
        if differs:
            raise _refuse(f"会话 {change_id} 是用另一个 CAD 目标画的（{'；'.join(differs)}）",
                          '换回原来的目标再接着画；要换 CAD 版本就用 existing="new" 重新开始')
        if not isinstance(t.adapter, MockAdapter) and t.adapter.capabilities().get("native_readback", "none") == "none":
            raise _refuse(f"{t.adapter.cad} 不能回读原生文件，接不上", '用 existing="new" 重新开始')
        dirs = output_areas.session_dirs(root)
        s = ChangeSession(change_id, record["project"], t.id, root, service.policy, **dirs,
                          history_root=Path(record["history_root"]) if record["history_root"] else None)
        if not _same_dir(s.work, record["model_dir"]) or not s.work.is_dir():
            raise CadError(POLICY_DENIED, f"会话目录和记录对不上：{record['model_dir']}",
                           hint="文件夹被移动过就请用户移回原处")
        s.supersedes = list(record.get("supersedes", []))
        ok, bad = evaluate(tracker, s, record["models"])
        by_name = {e["name"]: e for e in record["models"]}
        with t.lock:
            # 另一个会话的同名文档开着时 CAD 打不开这边的文件
            service._release_generated(t)
            if s.output_dir is not None:
                output_areas.register(service.policy.workspace_root, sessions=(s.work, s.out))
            for code, row in record["placeholders"].items():
                if _file_status(tracker, s, row["file"], row["sha256"]) is None:
                    s.placeholders[code] = s.work / row["file"]
                else:
                    s.guarded_placeholders[code] = row
            for name, digest in record["platform_files"].items():
                if _file_status(tracker, s, name, digest) is None:
                    platform_files.record(s.work / name)
            models: dict[str, Model] = {}
            service.models[s.id] = models  # _build_model 内部按会话读取，失败时下面撤掉
            opened: list[Path] = []
            try:
                for entry in ok:
                    if any(d not in models for d in entry["deps"]):
                        bad[entry["name"]] = "dependency", [by_name[d]["file"] for d in entry["deps"] if d not in models]
                        continue
                    spec = _SPECS[entry["kind"]].model_validate(entry["spec"])
                    if service._name_of(spec) != entry["name"]:
                        raise _refuse(f"恢复记录里的名称对不上：{entry['name']}", '用 existing="new" 重新开始')
                    opened.append(s.work / entry["file"])
                    service.drawing_pool.require_document_headroom(t.adapter, operation="readback")
                    service._build_model(s, t, models, spec, restored=_readback(t, s, entry, spec))
                    model = models[entry["name"]]
                    model.needs_rebuild = entry["needs_rebuild"]
                    model.edited_outside_spec = entry["edited_outside_spec"]
                    model.spec_basis_sha256 = entry["spec_basis_sha256"]
                    model.findings += [f for f in entry["errors"] if f not in model.findings]
                if any(_file_status(tracker, s, n, d) for e in record["models"] if e["name"] in models
                       for n, d in e["files"].items()):
                    raise _refuse("恢复过程中文件发生变化", "关掉正在改这些文件的程序后重试")
                s.unresolved = {name: by_name[name] for name in bad}
                _new_checkpoint(s, models)
            except BaseException:
                service.models.pop(s.id, None)
                raise
            finally:
                try:
                    t.adapter.unload_generated(list(reversed(opened)))
                except Exception:  # noqa: BLE001
                    log.warning("恢复后关闭文档失败", exc_info=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _refuse(f"会话 {change_id} 恢复失败：{type(exc).__name__}: {exc}",
                      f"原文件没有改动，仍在 {root}") from exc
    return s, [_changed_row(by_name[name], status, files, s) for name, (status, files) in bad.items()]


def _new_checkpoint(s: ChangeSession, models: dict) -> None:
    """旧检查点没有对应的模型状态，改名留存；以恢复时的状态作为新的检查点 0。"""
    snapshots = s.root / "snapshots"
    kept = s.root / f"snapshots-before-resume-{time.time_ns()}"
    if snapshots.exists():
        snapshots.replace(kept)
    try:
        s.checkpoint("resume")
        # 干涉检查结果不沿用，要重新跑
        record = s.out / "interference.json"
        if record.is_file():
            record.replace(s.out / "interference.before-resume.json")
    except BaseException:
        if kept.exists() and not snapshots.exists():
            kept.replace(snapshots)
        raise


def refuse_overwrite(service: CadService, s: ChangeSession, name: str, kind: str) -> None:
    """恢复时发现被手改的文件，重建不能把它盖掉。"""
    files: dict[str, str] = {}
    if name in s.unresolved and name not in service.models[s.id]:
        files.update(s.unresolved[name]["files"])
    if kind == "assembly":  # 装配会重写占位件
        files.update({row["file"]: row["sha256"] for code, row in s.guarded_placeholders.items()
                      if code not in s.placeholders})
    for file, expected in files.items():
        path = _locate(s, file)
        if path.exists() and service.resume_tracker.sha(path) != expected:
            raise CadError(POLICY_DENIED, f"{path} 在 CadMCP 之外被改过，重建会把它盖掉",
                           hint="告诉用户：要保留就先把这个文件改名或移走，再重建；不想保留也由用户自己删除")
