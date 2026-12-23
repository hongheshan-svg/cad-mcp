"""Local node recovery of a cleanly paused, generated-only drawing queue."""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from .. import output_areas
from ..adapters.base import BuildResult
from ..changeset import ChangeSession, _sha256
from ..errors import CHECKS_NOT_PASSED, CadError
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from .project_progress import _verified_model


def _require(condition, message):
    if not condition:
        raise CadError(CHECKS_NOT_PASSED, "project recovery: " + message)


def _tree(root):
    # Do not follow links or load files selected by an untrusted journal.
    _require(root.is_dir() and root.resolve() == root, "missing or redirected workspace")
    digest = hashlib.sha256()

    def visit(path):
        for child in sorted(path.iterdir()):
            # The private, in-process review cache disappears at shutdown and is never restored.
            if child.parent == root and (child.name == "recovery.jsonl" or child.name.startswith(".review-cache-")):
                continue
            _require(not child.is_symlink() and not child.is_junction() and child.resolve() == child,
                     "redirected workspace entry")
            name = child.relative_to(root).as_posix()
            if child.is_dir():
                digest.update(json.dumps([name, None]).encode())
                visit(child)
            else:
                _require(child.is_file() and child.stat().st_nlink == 1, "unexpected linked file")
                digest.update(json.dumps([name, _sha256(child)]).encode())

    visit(root)
    return digest.hexdigest()


def _workspace(root):
    """会话目录的摘要；work、out 在指定输出目录里时一并计入。"""
    digests = [_tree(root), *(_tree(path) for path in output_areas.work_and_out(root) if not path.is_relative_to(root))]
    return digests[0] if len(digests) == 1 else hashlib.sha256("".join(digests).encode()).hexdigest()


def _identity(target, disconnected_host=None):
    return dict(target=target.describe(), part_frame=target.part_drawing_frame_left_mm,
                frame=target.drawing_frame_left_mm, host=disconnected_host or target.adapter.project_host_identity())


def save_recovery(session, target, progress, *, disconnected_host=None):
    """An externally retained SHA-256 authenticates the manifest. Do not store it beside the journal."""
    if (not hasattr(target.adapter, "project_host_identity")
            or session.checkpoints != ["begin", "before project drawings"]
            or session.source_paths or session.edits or session.base_revision or session.base_delivery
            or session.placeholders or session.committed or session.verified_native_edits
            or progress.sources or progress.reused or "pending" in progress.data
            or set(progress.models) != {row["name"] for row in progress.records}):
        return None
    for model in progress.models.values():
        if model.kind == "assembly" and any(c.source.startswith("file:") for c in model.spec.components):
            return None
    progress.verify_completed()
    # Only use an identity captured live on this run. Restore always needs
    # a fresh idle application and the same identity, even after a lost proxy.
    if disconnected_host:
        _require(progress.data["stage"] == "connection_lost" and progress.records, "not a saved boundary")
    identity = _identity(target, disconnected_host)
    if "host" in progress.data:
        _require(identity["host"] == progress.data["host"], "process identity changed")
    _require(identity["host"]["pid"] == progress.data["pid"], "process changed")
    root = session.root
    header = dict(version=1, change_id=session.id, project=session.project, identity=identity,
                  checkpoints=session.checkpoints, workspace=_workspace(root), progress=progress.path.name)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as handle:
            tmp = Path(handle.name)
            handle.write(json.dumps(header).encode() + b"\n")
            for row in progress.records:
                model = progress.models[row["name"]]
                record = dict(receipt=row, spec=model.spec.model_dump(mode="json", exclude_unset=True),
                              regen=model.regen, measured=model.measured, extra=model.extra)
                handle.write(json.dumps(record, allow_nan=False).encode() + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        digest = _sha256(tmp)
        os.replace(tmp, root / "recovery.jsonl")
        return dict(change_id=session.id, sha256=digest)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def read_header(policy, ticket):
    cid, digest = ticket.get("change_id", ""), ticket.get("sha256", "")
    _require(re.fullmatch(r"c-[0-9]{8}-[0-9]{6}-[a-f0-9]{4}", cid), "invalid change id")
    root = policy.workspace_root / cid
    path = root / "recovery.jsonl"
    _require(path.resolve() == path and path.is_file() and _sha256(path) == digest, "manifest mismatch")
    with path.open("rb") as source:
        header = json.loads(source.readline())
    _require(header["version"] == 1 and header["change_id"] == cid and header["workspace"] == _workspace(root),
             "workspace changed since pause")
    return header


def restore_project(service, ticket, header):
    """Called only at node startup, before publishing the service or accepting MCP requests."""
    target = service._target(header["identity"]["target"]["id"])
    _require(not service.sessions and _identity(target) == header["identity"], "target or process changed")
    cid = header["change_id"]
    root = service.policy.workspace_root / cid
    session = ChangeSession(cid, header["project"], target.id, root, service.policy, **output_areas.session_dirs(root))
    journal = json.loads((root / header["progress"]).read_bytes())
    models = {}
    specs = {"part": PartSpec, "assembly": AssemblySpec, "drawing": DrawingSpec}
    with (root / "recovery.jsonl").open("rb") as source:
        _require(json.loads(source.readline()) == header, "manifest changed")
        for line in source:
            data = json.loads(line)
            row = data["receipt"]
            name, kind = row["name"], row["kind"]
            spec = specs[kind].model_validate(data["spec"])
            path = session.work / (name + target.adapter.ext[kind])
            _require(path.parent == session.work and str(path) == row["file"] and service._name_of(spec) == name
                     and row == journal["completed"][len(models)], "unexpected document")
            saved = BuildResult(path, data["regen"], data["measured"], data["extra"])
            service._build_model(session, target, models, spec, restored=saved, recovering_queue=True)
            _verified_model(name, models, row)
    _require(len(models) == len(journal["completed"]) and read_header(service.policy, ticket) == header,
             "inconsistent restored project")
    for label in header["checkpoints"]:
        session.checkpoints.append(label)
        session.checkpoint_baselines.append({})
        session.checkpoint_sources.append(({}, {}))
        session.checkpoint_native_edits.append({})
    service.sessions[cid] = session
    service.models[cid] = models
    service.model_checkpoints[cid] = [{} for _ in session.checkpoints]
    service.drawing_pool.remember_pause(journal)
    service.current = target.generated_session = cid
