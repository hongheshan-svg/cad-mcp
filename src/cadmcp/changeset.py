"""变更会话：隔离工作区、快照、回滚、提交为新版本（绝不覆盖原文件）。

目录：<workspace_root>/<change_id>/{src,work,snapshots/<n>,out}，操作日志 changeset.jsonl
指定了 output_dir 时 work、out 换成输出目录里的 模型图纸、导出（见 output_areas）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from stat import S_IWUSR
from tempfile import TemporaryDirectory
from typing import Any

from . import output_areas
from .errors import CHECKS_NOT_PASSED, NATIVE_ERROR, POLICY_DENIED, SPEC_INVALID, CadError
from .ir.common import temporary_name
from .policy import Policy
from .release import (ExternalNativeReferences, calculation_file_digests, verify_bom_workbook, verify_calculation_files,
                      verify_flat_dxf_artifact, verify_step_artifact)


def _sha256(p: Path) -> str:
    with p.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _sha(p: Path) -> str:
    return _sha256(p)[:16]


def lock_file(path: Path) -> bool:
    """CAD 打开文档时在旁边生成的 ~$ 占用文件（原文件须在同一目录）。"""
    return path.name.startswith("~$") and path.with_name(path.name[2:]).is_file()


def _inside(path: Path, root: Path) -> bool:
    """按文件系统身份比较，符号链接、大小写和 .. 都绕不过。"""
    return root.exists() and any(os.path.samefile(parent, root) for parent in path.resolve().parents)


def refuse_foreign(path: Path, policy: Policy, own: Path | None = None) -> None:
    """本平台其他会话的工作文件、带设计项目标记的发布版本，不能作为别的发布的组成部分。"""
    if _session_file(path, policy) and not (own is not None and _inside(path, own)):
        raise CadError(POLICY_DENIED, f"引用了工作区里其他会话的文件：{path}",
                       hint="用本会话里的零件，或工作区以外的原件")
    if _marked_release(path, policy):
        raise CadError(POLICY_DENIED, f"引用了带设计项目标记（或不完整）的发布版本文件：{path}",
                       hint="用 cad_change_begin 的 base_revision 续版，保留签署和标记")


def _session_file(path: Path, policy: Policy) -> bool:
    """工作区，或指定输出目录里任一会话的模型图纸、导出目录。"""
    return any(_inside(path, area) for area in (policy.workspace_root, *policy.session_areas()))


def _marked_release(path: Path, policy: Policy) -> bool:
    return any(_inside(path, root) and _design_release(path, root) for root in policy.release_roots())


def _design_release(path: Path, root: Path) -> bool:
    """发布目录里的版本带设计项目标记（或不完整）：当作无来历的文件导入会洗掉标记。"""
    for folder in path.resolve().parents:  # <发布根>/<项目>/<版次>
        if len(folder.parents) > 1 and os.path.samefile(folder.parents[1], root):
            return not (folder / "change_report.json").is_file() or any(
                "CADMCP_DESIGN" in spec.read_text(encoding="utf-8", errors="ignore")
                for spec in folder.rglob("*.spec.json"))
    return True


@dataclass
class ChangeSession:
    id: str
    project: str
    target_id: str
    root: Path
    policy: Policy
    checkpoints: list[str] = field(default_factory=list)
    checkpoint_baselines: list[dict[str, str]] = field(default_factory=list)
    checkpoint_native_edits: list[dict[str, dict]] = field(default_factory=list)
    checkpoint_sources: list[tuple[dict[str, str], dict[str, str]]] = field(default_factory=list)
    source_hashes: dict[str, str] = field(default_factory=dict)
    source_paths: dict[str, str] = field(default_factory=dict)  # 相对名 → 原始绝对路径（回写用）
    work_baselines: dict[str, str] = field(default_factory=dict)  # 导入时重绑定后的字节内容
    verified_native_edits: dict[str, dict] = field(default_factory=dict)
    edits: list[dict] = field(default_factory=list)  # 对现有文件的修改记录
    committed: str | None = None
    release_references: dict[str, dict[str, Any]] = field(default_factory=dict)
    release_native_sha256: dict[str, str] = field(default_factory=dict)
    release_external_snapshot: ExternalNativeReferences | None = None
    restored_native_pdfs: dict[str, dict[str, Any]] = field(default_factory=dict)
    restored_native_models: dict[str, dict[str, str]] = field(default_factory=dict)
    placeholders: dict[str, Path] = field(default_factory=dict)
    base_revision: str | None = None
    base_delivery: dict[str, str] | None = None
    delivered: list[str] = field(default_factory=list)  # 从收到的交付包恢复的原生件（工作区相对路径）
    received_revision_history: list[dict[str, str]] = field(default_factory=list)
    reference_map: dict[str, str] = field(default_factory=dict)
    # Full before/after digests from the initial explicit import. Never updated by later edits.
    initial_rebindings: dict[str, tuple[str, str]] = field(default_factory=dict)
    # 指定输出目录时的实际目录；None = root 下的默认目录
    work_dir: Path | None = None
    out_dir: Path | None = None
    output_dir: Path | None = None
    history_root: Path | None = None  # 续版时上一版所在的发布根，版本记录从那里接续
    # 接着画（gateway/resume.py）：恢复时没能登记的模型记录、被改过的占位件、用户明确另起时顶替掉的旧会话
    unresolved: dict[str, dict] = field(default_factory=dict)
    guarded_placeholders: dict[str, dict] = field(default_factory=dict)
    supersedes: list[str] = field(default_factory=list)

    @property
    def src(self) -> Path:
        return self.root / "src"

    @property
    def work(self) -> Path:
        return self.work_dir or self.root / "work"

    @property
    def out(self) -> Path:
        return self.out_dir or self.root / "out"

    @property
    def release_root(self) -> Path:
        return self.output_dir / output_areas.RELEASE_DIR if self.output_dir else self.policy.release_root

    @property
    def private_roots(self) -> tuple[Path, ...]:
        """本会话自己的目录；外部引用不得指向这里。"""
        return tuple(dict.fromkeys((self.root, self.work, self.out)))

    # ---------- lifecycle ----------
    @classmethod
    def begin(cls, policy: Policy, project: str, target_id: str, sources: list[str] | None = None,
              prepare: Callable[["ChangeSession"], None] | None = None, *, base_revision: str | None = None,
              output_dir: str | None = None, history_root: Path | None = None) -> "ChangeSession":
        if not project or any(c in project for c in '\\/:*?"<>|'):
            raise CadError(SPEC_INVALID, f"bad project name {project!r}")
        cid = f"c-{datetime.now():%Y%m%d-%H%M%S}-{hashlib.sha1(str(time.time_ns()).encode()).hexdigest()[:4]}"
        root = policy.workspace_root / cid
        s = cls(cid, project, target_id, root, policy, base_revision=base_revision, history_root=history_root)
        output = folder = None
        if output_dir is not None:
            output_areas.check_project_name(project)
            output = output_areas.validate(policy, output_dir)
            output_areas.check_release_folder(policy, output, project)
            folder = output_areas.session_folder(policy, output, project)
            s.output_dir, s.work_dir, s.out_dir = output, folder / output_areas.MODEL_DIR, folder / output_areas.EXPORT_DIR
        created: list[Path] = []  # 本次新建的目录；失败时只清理这些
        root.mkdir(parents=True)
        try:
            if output is None:
                for d in (s.src, s.work, s.out):
                    d.mkdir()
            else:
                s.src.mkdir()
                for d in (output, folder):
                    if not d.exists():
                        d.mkdir()
                        created.append(d)
                for d in (s.work, s.out):
                    d.mkdir()
                    created.append(d)
                output_areas.register(policy.workspace_root, sessions=(s.work, s.out))
                (root / output_areas.LAYOUT).write_text(json.dumps(
                    {"output_dir": str(s.output_dir), "work_dir": str(s.work), "out_dir": str(s.out)},
                    ensure_ascii=False), encoding="utf-8")
            for src in sources or []:
                p = Path(src)
                policy.check_read(p)
                items = [p] if p.is_file() else [q for q in p.rglob("*") if q.is_file()]
                for q in sorted(items):
                    # 整目录导入时跳过占用文件和系统隐藏文件；其余临时文件名由 add_source 拒绝
                    if not p.is_file() and (q.name.startswith(".") or lock_file(q)):
                        continue
                    rel = q.name if p.is_file() else q.relative_to(p).as_posix()  # 统一用 / 分隔（Windows 一致）
                    s.add_source(q, rel)
            if prepare:
                prepare(s)
            s.checkpoint("begin")
            s.log("begin", {"project": project, "target": target_id, "sources": sources or [],
                            **({"reference_map": s.reference_map} if s.reference_map else {}),
                            **({"output_dir": str(s.output_dir), "model_dir": str(s.work), "export_dir": str(s.out)}
                               if s.output_dir else {}),
                            **({"base_revision": base_revision} if base_revision is not None else {})})
        except Exception:
            for relative in s.source_paths:
                try:
                    s._discard_source_copy(s.src / relative)
                except (CadError, OSError):
                    pass
            shutil.rmtree(root, ignore_errors=True)
            if output is not None:
                cls._discard_output(policy, s, created)
            raise
        return s

    @staticmethod
    def _discard_output(policy: Policy, s: "ChangeSession", created: list[Path]) -> None:
        for d in reversed(created):
            if d in (s.work, s.out):
                shutil.rmtree(d, ignore_errors=True)
            else:
                try:
                    d.rmdir()  # 只删空目录，期间别人放进去的文件保留
                except OSError:
                    pass
        try:
            output_areas.unregister(policy.workspace_root, [p for p in (s.work, s.out) if not p.exists()])
        except (CadError, OSError):
            pass  # 目录已删，残留条目不生效

    def add_source(self, q: Path, rel: str) -> Path:
        """会话中途纳入新的源文件（如自动找到的引用文件）：同 begin，复制到 src（只读）与 work。"""
        self.policy.check_read(q)
        if temporary_name(q.name):
            raise CadError(SPEC_INVALID, f"不能导入临时或占用文件 {q.name}", hint="关闭占用它的 CAD，导入原文件")
        if _session_file(q, self.policy):
            raise CadError(POLICY_DENIED, f"不能把工作区（其他会话的产物）里的文件当作已有文件导入：{q}",
                           hint="继续本平台的设计请在原会话里提交；客户原件请放在工作区以外")
        source = str(q.resolve())
        old_source = self.source_paths.get(rel)
        immutable, work = self.src / rel, self.work / rel
        if (old_source is not None and Path(old_source) != Path(source)) or (old_source is None and work.exists()):
            raise CadError(SPEC_INVALID, f"multiple files would use workspace path {rel}",
                           hint="导入包含这些文件的共同上级目录，以保留各自的相对路径")
        copy_work = not work.exists()
        try:
            if old_source is None:
                immutable.parent.mkdir(parents=True, exist_ok=True)
                before = q.stat()
                shutil.copy2(q, immutable)
                after = q.stat()
                if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                        != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                        or immutable.stat().st_size != before.st_size):
                    raise CadError(CHECKS_NOT_PASSED, f"source changed while copying {q}")
                immutable.chmod(0o444)
                digest = _sha(immutable)
            if copy_work:
                work.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(immutable, work)
                work.chmod(work.stat().st_mode | S_IWUSR)
        except Exception:
            try:
                if copy_work:
                    self._discard_source_copy(work)
            finally:
                if old_source is None:
                    self._discard_source_copy(immutable)
            raise
        if old_source is None:
            self.source_hashes[rel] = digest
            self.source_paths[rel] = source
        if copy_work:
            self.work_baselines.pop(rel, None)
        return work

    def _discard_source_copy(self, path: Path) -> None:
        if not path.resolve().is_relative_to(self.root.resolve()):
            raise CadError(NATIVE_ERROR, f"Source copy escapes the change session: {path}")
        if path.is_symlink():
            path.unlink()
        elif path.is_file():
            path.chmod(path.stat().st_mode | S_IWUSR)
            path.unlink()

    def log(self, op: str, args: dict[str, Any], result: dict[str, Any] | None = None) -> None:
        rec = {"t": datetime.now().isoformat(timespec="seconds"), "op": op, "args": args}
        if result is not None:
            rec["result"] = result
        with (self.root / "changeset.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def history(self) -> list[dict[str, Any]]:
        p = self.root / "changeset.jsonl"
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def checkpoint(self, label: str = "") -> int:
        n = len(self.checkpoints)
        dest = self.root / "snapshots" / str(n)
        dest.parent.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix=".cadmcp-checkpoint-", dir=dest.parent) as folder:
            staged = Path(folder) / "snapshot"
            shutil.copytree(self.work, staged)
            staged.replace(dest)
        self.checkpoints.append(label or f"#{n}")
        self.checkpoint_baselines.append(self.work_baselines.copy())
        self.checkpoint_native_edits.append(self.verified_native_edits.copy())
        self.checkpoint_sources.append((self.source_paths.copy(), self.source_hashes.copy()))
        return n

    def rollback(self, to: int = 0) -> None:
        if not 0 <= to < len(self.checkpoints):
            raise CadError(SPEC_INVALID, f"checkpoint {to} does not exist", hint=f"0..{len(self.checkpoints) - 1}")
        snapshots = self.root / "snapshots"
        kept = None
        if self.output_dir is not None:  # 用户看得见的目录，可能有用户自己放的文件：先留一份，留不下就不回滚
            kept = self.root / "rolled-back" / f"{datetime.now():%Y%m%d-%H%M%S-%f}"
            shutil.copytree(self.work, kept, ignore=lambda folder, names: [
                name for name in names if lock_file(Path(folder) / name)])
        # 在 work 的同级目录里暂存：输出目录可能在另一个盘，跨盘不能改名
        with TemporaryDirectory(prefix=".cadmcp-rollback-", dir=self.work.parent) as folder:
            staged = Path(folder) / "restored"
            # Preserve the previous workspace if restoring its name is interrupted too.
            original = Path(f"{folder}-previous")
            shutil.copytree(snapshots / str(to), staged)
            self.work.replace(original)
            try:
                staged.replace(self.work)
            except BaseException:
                original.replace(self.work)
                raise
            shutil.rmtree(original, ignore_errors=True)
        for n in range(to + 1, len(self.checkpoints)):
            shutil.rmtree(snapshots / str(n))
        self.checkpoints = self.checkpoints[: to + 1]
        self.work_baselines = self.checkpoint_baselines[to].copy()
        self.checkpoint_baselines = self.checkpoint_baselines[: to + 1]
        self.verified_native_edits = self.checkpoint_native_edits[to].copy()
        self.checkpoint_native_edits = self.checkpoint_native_edits[: to + 1]
        source_paths, source_hashes = self.checkpoint_sources[to]
        removed = self.source_paths.keys() - source_paths.keys()
        self.source_paths = source_paths.copy()
        self.source_hashes = source_hashes.copy()
        self.checkpoint_sources = self.checkpoint_sources[: to + 1]
        for relative in sorted(removed):
            self._discard_source_copy(self.src / relative)
        self.edits = [edit for edit in self.edits if edit["checkpoint"] < to]
        self.log("rollback", {"to": to, **({"kept_copy": str(kept)} if kept else {})})

    def commit(self, revision: str, gates: dict[str, bool], report: dict[str, Any],
               prepare: Callable[[Path, Path], dict[str, dict[str, Any]]] | None = None,
               native_documents: Callable[[Path], list[Path]] | None = None,
               verify_installed: Callable[[Path, dict[str, dict[str, Any]], dict[str, str]], None] | None = None,
               verify_copy: Callable[[Path], None] | None = None,
               verify_external: Callable[[dict[Path, str]], None] | None = None) -> Path:
        if self.committed:
            raise CadError(POLICY_DENIED, f"session already committed to {self.committed}")
        # Only the session owns identity and check results in the archive.
        reserved = {"change_id", "project", "revision", "target", "gates", "source_hashes", "history",
                    "release_references", "native_sha256", "spec_sha256", "base_revision"}
        if conflicts := reserved.intersection(report):
            raise CadError(SPEC_INVALID, f"reserved release fields: {sorted(conflicts)}")
        gates = gates.copy()
        failed = [g for g in self.policy.commit_requires if gates.get(g) is not True]
        if failed:
            raise CadError(CHECKS_NOT_PASSED, f"commit gates not passed: {failed}",
                           hint="运行 cad_validate / 修复错误后再提交；gates=" + json.dumps(gates))
        if not revision or any(c in revision for c in '\\/:*?"<>|'):
            raise CadError(SPEC_INVALID, f"bad revision {revision!r}")
        dest = self.release_root / self.project / revision
        if self.output_dir is not None:
            folder = output_areas.check_release_folder(self.policy, self.output_dir, self.project)
            folder.mkdir(parents=True, exist_ok=True)
            output_areas.register(self.policy.workspace_root, releases=(folder,))
        self.policy.check_write(dest)
        if dest.resolve().is_relative_to(self.work.resolve()):
            raise CadError(POLICY_DENIED, f"release {dest} is inside the working files")
        for source in map(Path, self.source_paths.values()):
            if source.exists() and _marked_release(source, self.policy):
                raise CadError(POLICY_DENIED, f"本会话导入了带设计项目标记（或不完整）的发布版本文件，只能查看，不能再发布：{source}",
                               hint="用 cad_change_begin 的 base_revision 续版，保留签署和标记")
        if dest.exists():
            raise CadError(POLICY_DENIED, f"release {dest} already exists — revisions are immutable",
                           hint="使用新的修订号")
        try:
            calculation_files = calculation_file_digests(self.work)
        except (ValueError, OSError) as exc:
            raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
        dest.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".cadmcp-release-", dir=dest.parent) as folder:
            staged = Path(folder) / "payload"
            shutil.copytree(self.work, staged, ignore=lambda folder, names: [
                name for name in names if lock_file(Path(folder) / name)])
            if verify_copy is not None:
                verify_copy(staged)
            references = prepare(staged, dest) if prepare is not None else {}
            hashes = {path.relative_to(staged).as_posix(): _sha256(path) for path in native_documents(staged)} \
                if native_documents is not None else {}
            spec_hashes = {f"{name}.spec.json": _sha256(staged / f"{name}.spec.json")
                           for name in report.get("published_files", {})}

            def write_manifest(path):
                if reserved.intersection(report):
                    raise CadError(SPEC_INVALID, "reserved release fields changed during verification")
                path.write_text(json.dumps(
                    {"change_id": self.id, "project": self.project, "revision": revision, "target": self.target_id,
                     "gates": gates, "source_hashes": self.source_hashes, "history": self.history(), **report,
                     "release_references": references, "native_sha256": hashes, "spec_sha256": spec_hashes,
                     **({"base_revision": self.base_revision} if self.base_revision is not None else {})},
                    ensure_ascii=False, indent=1, default=str), encoding="utf-8")

            for rel, h in self.source_hashes.items():
                if _sha(self.src / rel) != h:
                    raise CadError(POLICY_DENIED, f"source copy {rel} changed unexpectedly")
            try:
                verify_calculation_files(staged, calculation_files)
                external = ExternalNativeReferences.read(report, dest, {Path(ref).resolve() for row in references.values()
                                                                     for ref in row.get("external", ())})
                if external is not None:
                    external.verify(self.policy)
                    if verify_external is not None:
                        verify_external(external.digests)
            except (OSError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
            report["calculation_files"] = calculation_files
            manifest_name = "change_report.json"
            if verify_installed is None:
                write_manifest(staged / manifest_name)
            else:
                # CAD must open the intended release path. The manifest makes the verified package visible to the gateway.
                (staged / manifest_name).unlink(missing_ok=True)
            try:
                if dest.exists():
                    raise FileExistsError(dest)
                staged.rename(dest)
            except OSError:
                if dest.exists():
                    raise CadError(POLICY_DENIED, f"release {dest} already exists — revisions are immutable",
                                   hint="使用新的修订号") from None
                raise
            if verify_installed is not None:
                try:
                    pdf_hashes = {pdf["file"]: pdf["sha256"] for row in references.values() if (pdf := row.get("drawing_pdf"))}
                    verify_installed(dest, references, hashes)
                    if native_documents is not None and {path.relative_to(dest).as_posix() for path in native_documents(dest)} != hashes.keys():
                        raise CadError(CHECKS_NOT_PASSED, "current native release documents changed during verification")
                    for relative, digest in (hashes | spec_hashes | pdf_hashes).items():
                        path = dest / relative
                        if not path.is_file() or _sha256(path) != digest:
                            raise CadError(CHECKS_NOT_PASSED, f"released file {relative} changed during verification")
                    for drawing, proof in report.get("assembly_bom_verifications", {}).items():
                        try:
                            verify_bom_workbook(dest, drawing, proof)
                        except (OSError, ValueError) as exc:
                            raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
                    for source, proof in report.get("verified_step_exports", {}).items():
                        try:
                            verify_step_artifact(dest, source, proof)
                        except (OSError, ValueError) as exc:
                            raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
                    for source, proof in report.get("verified_flat_dxfs", {}).items():
                        try:
                            verify_flat_dxf_artifact(dest, source, proof, hashes[source])
                        except (OSError, ValueError, KeyError) as exc:
                            raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
                    try:
                        verify_calculation_files(dest, calculation_files)
                    except (OSError, ValueError) as exc:
                        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
                    if external is not None:
                        try:
                            external.verify(self.policy)
                        except (OSError, ValueError) as exc:
                            raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
                    manifest = Path(folder) / manifest_name
                    write_manifest(manifest)
                    manifest.replace(dest / manifest_name)
                except BaseException:
                    try:
                        dest.rename(staged)
                    except OSError as exc:
                        raise CadError(NATIVE_ERROR, f"could not remove unverified release files at {dest}: {exc}") from exc
                    raise
        self.release_references = references
        self.release_native_sha256 = hashes
        self.release_external_snapshot = external
        self.committed = str(dest)
        self.log("commit", {"revision": revision, "dest": str(dest)})
        return dest
