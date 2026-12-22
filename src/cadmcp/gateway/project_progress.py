"""Durable progress for a project batch. Never load a CAD document from journal input."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import weakref
from dataclasses import dataclass
from pathlib import Path

from ..changeset import _sha256
from ..errors import CadError, CHECKS_NOT_PASSED, SPEC_INVALID
from ..rules import summarize
from .project_calculations import project_calculations

_PAGE_SIZE = 64
_CHECKPOINT_LABEL = "before project drawings"


def _checkpoint_identity(session, number):
    """Rolling back a change can free a checkpoint number for another queue."""
    if (type(number) is not int or not 0 < number < len(session.checkpoints)
            or session.checkpoints[number] != _CHECKPOINT_LABEL):
        raise CadError(CHECKS_NOT_PASSED, "project checkpoint no longer exists")
    directory = session.root / "snapshots" / str(number)
    try:
        if not directory.is_dir() or directory.resolve() != directory:
            raise CadError(CHECKS_NOT_PASSED, "missing or redirected project checkpoint")
        stat = directory.stat()
    except OSError as exc:
        raise CadError(CHECKS_NOT_PASSED, "cannot verify project checkpoint") from exc
    # The snapshot is immutable. Use its filesystem identity, not the
    # timestamp copied from the working directory by shutil.copytree.
    return [stat.st_dev, stat.st_ino, getattr(stat, "st_birthtime_ns", stat.st_ctime_ns)]


def _atomic_write(path, payload):
    tmp = None
    try:
        binary = isinstance(payload, bytes)
        options = {} if binary else dict(mode="w", encoding="utf8", newline="")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, **options) as f:
            tmp = Path(f.name)
            if binary:
                f.write(payload)
            else:
                # Pausing a large queue must not allocate a second copy of its
                # full receipt list as both a JSON string and UTF-8 bytes.
                json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _matches_page(path, raw):
    # Standalone pause journals include all receipts but no page index.
    # Reuse a former page only after comparing its exact, bounded contents.
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_size == len(raw):
            with path.open("rb") as stream:
                return stream.read(len(raw) + 1) == raw
    except OSError:
        pass
    return False


def _saved_document(path):
    # Check type, redirection and size with one metadata lookup per file.
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def _model_signature(model):
    """Bind the actual effective spec (including learned defaults) and its on-disk copy."""
    sidecar = model.file.with_name(model.name + ".spec.json")
    try:
        info = sidecar.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise CadError(CHECKS_NOT_PASSED, f"redirected project spec: {model.name}")
    basis = [model.spec.model_dump_json(), sorted(model.deps), model.spec_basis_sha256,
             _sha256(sidecar) if info is not None else None]
    return hashlib.sha256(json.dumps(basis, ensure_ascii=False).encode()).hexdigest()


def _verified_model(name, models, expected=None):
    model = models.get(name)
    if (not model or model.name != name or model.needs_rebuild or model.edited_outside_spec
            or not _saved_document(model.file)
            or model.regen.get("status") not in ("ok", "warnings") or not summarize(model.findings)["passed"]):
        raise CadError(CHECKS_NOT_PASSED, f"saved model changed: {name}")
    current = dict(name=name, kind=model.kind, file=str(model.file), sha256=_sha256(model.file),
                   model_signature=_model_signature(model))
    if expected is None and model.spec_basis_sha256 not in (None, current["sha256"]):
        raise CadError(CHECKS_NOT_PASSED, f"saved model changed: {name}")
    if expected is not None and any(expected.get(k) != v for k, v in current.items()):
        raise CadError(CHECKS_NOT_PASSED, f"saved model changed: {name}")
    return current


@dataclass
class PendingBuild:
    """In-process receipt for a returned build whose document still needs unloading."""
    model: weakref.ReferenceType
    info: dict
    checks_passed: bool

    @classmethod
    def capture(cls, model, result, info):
        path = Path(info["file"])
        if (not model or model.name != info["name"] or model.kind != info["kind"]
                or model.file != path or not result.get("ok") or result["name"] != model.name
                or result["kind"] != model.kind or not _saved_document(path)):
            raise CadError(CHECKS_NOT_PASSED, f"missing or inconsistent registered build: {info['name']}")
        digest = model.spec_basis_sha256 or _sha256(path)
        return cls(weakref.ref(model), dict(info, sha256=digest, model_signature=_model_signature(model)),
                   result["regen"].get("status") in ("ok", "warnings") and result["rules"].get("passed") is True)

    def verify(self, models):
        name = self.info["name"]
        model = models.get(name)
        if (not self.checks_passed or not model or model is not self.model()
                or model.name != name or model.kind != self.info["kind"]
                or model.needs_rebuild or model.edited_outside_spec or model.file != Path(self.info["file"])
                or not _saved_document(model.file)
                or self.info["sha256"] != _sha256(model.file)
                or model.spec_basis_sha256 not in (None, self.info["sha256"])
                or self.info["model_signature"] != _model_signature(model)
                or model.regen.get("status") not in ("ok", "warnings")
                or not summarize(model.findings)["passed"]):
            raise CadError(CHECKS_NOT_PASSED, f"pending model changed or invalid: {name}")
        return model


class ProjectProgress:
    def __init__(self, session, specs, names, resume, models, pending=None, *, reused=(), schedule_sha256=None,
                 baseline_sha256=None):
        self.order = names
        self.session = session
        self.models = models
        self.work = session.work.resolve()
        self.reused = set()
        todo = list(reused)
        while todo:
            name = todo.pop()
            if name in self.reused:
                continue
            if name not in models:
                raise CadError(CHECKS_NOT_PASSED, f"saved model changed: {name}")
            self.reused.add(name)
            todo.extend(models[name].deps)
        assemblies = [s for s in specs if s.kind == "assembly"]
        assemblies.extend(models[n].spec for n in self.reused if models[n].kind == "assembly")
        self.sources = sorted({c.source[5:] for a in assemblies for c in a.components
                               if c.source.startswith("file:")})
        fingerprint = hashlib.sha256()
        for spec in specs:
            encoded = json.dumps(spec.model_dump(mode="json", exclude_unset=True),
                                 sort_keys=True, ensure_ascii=False).encode()
            fingerprint.update(encoded + b"\n")
        if schedule_sha256 is not None:
            fingerprint.update(b"mounting_schedule:" + schedule_sha256.encode("ascii"))
        if baseline_sha256 is not None:
            fingerprint.update(b"mounting_baseline:" + baseline_sha256.encode("ascii"))
        key = fingerprint.hexdigest()
        self.path = session.root / f"project-{key[:20]}.json"
        self._pages = []
        self.data = dict(change_id=session.id, project=session.project, target=session.target_id,
                         fingerprint=key, completed=[], remaining=names, stage="planning")
        if schedule_sha256 is not None:
            self.data["mounting_schedule_sha256"] = schedule_sha256
        if baseline_sha256 is not None:
            self.data["mounting_baseline_sha256"] = baseline_sha256
        if resume:
            if not self.path.is_file():
                raise CadError(SPEC_INVALID, "no matching saved batch in this session")
            saved = json.loads(self.path.read_text(encoding="utf8"))
            if saved.get("mounting_baseline_sha256") != baseline_sha256:
                raise CadError(CHECKS_NOT_PASSED, "saved project mounting baseline changed")
            if saved.get("mounting_schedule_sha256") != schedule_sha256:
                raise CadError(CHECKS_NOT_PASSED, "saved mounting schedule changed")
            if (saved["fingerprint"] != key or saved["change_id"] != session.id or saved["project"] != session.project
                    or saved["target"] != session.target_id or saved["stage"] == "complete"):
                raise CadError(SPEC_INVALID, "saved batch is complete or does not match this session")
            if "receipt_pages" in saved:
                self._restore_pages(saved)
            names_done = [item["name"] for item in saved["completed"]]
            if names_done != names[:len(names_done)] or saved["remaining"] != names[len(names_done):]:
                raise CadError(SPEC_INVALID, "inconsistent saved project order")
            receipt = (pending or {}).get(self.path)
            if receipt or "pending" in saved:
                if (not receipt or receipt.info != saved.get("pending")
                        or not saved["remaining"] or saved["remaining"][0] != receipt.info["name"]
                        or receipt.info["pid"] != saved.get("pid")):
                    raise CadError(CHECKS_NOT_PASSED, "missing or inconsistent pending build receipt")
                receipt.verify(models)
            self.data = saved
            self._verify_checkpoint()
            self._verify_records()
        else:
            self.data["reused"] = [_verified_model(name, models) for name in sorted(self.reused)]
            self.data["workspace_inputs"] = self._workspace_inputs()
        self.reports, self.bindings = self._calculations(resume)

    def _calculations(self, verify):
        reports, bindings = project_calculations(self.work, set(self.order) | self.reused)
        # Keep ordinary progress writes bounded even for one calculation per drawing.
        digest = hashlib.sha256(json.dumps(reports, sort_keys=True).encode()).hexdigest() if reports else None
        if verify and digest != self.data.get("calculation_sha256"):
            raise CadError(CHECKS_NOT_PASSED, "project calculation reports changed since checkpoint")
        if digest:
            self.data["calculation_sha256"] = digest
        return reports, bindings

    def _workspace_inputs(self):
        # Derive paths from current specifications, never from the saved journal.
        inputs = {}
        for source in self.sources:
            path = (self.work / source).resolve()
            if Path(source).anchor or self.work not in path.parents or not path.is_file():
                raise CadError(CHECKS_NOT_PASSED, f"missing or invalid workspace input: {source}")
            inputs[source] = dict(file=str(path), sha256=_sha256(path))
        return inputs

    @property
    def records(self):
        return self.data["completed"]

    def ensure_checkpoint(self, service):
        if "checkpoint" not in self.data:
            if self.records or "pending" in self.data or "checkpoint_identity" in self.data:
                raise CadError(CHECKS_NOT_PASSED, "missing original project checkpoint")
            self.data["checkpoint"] = service.checkpoint(_CHECKPOINT_LABEL)["checkpoint"]
        self._verify_checkpoint()
        return self.data["checkpoint"]

    def _verify_checkpoint(self):
        if "checkpoint" in self.data:
            current = _checkpoint_identity(self.session, self.data["checkpoint"])
            # Older journals can only provide their checkpoint number and label.
            if self.data.setdefault("checkpoint_identity", current) != current:
                raise CadError(CHECKS_NOT_PASSED, "project checkpoint was replaced")

    def verify_completed(self):
        """Files might have changed outside CAD while the writer was waiting."""
        self._verify_checkpoint()
        self._calculations(verify=True)
        self._verify_records()

    def _verify_records(self):
        reused = self.data.get("reused", [])
        if [record["name"] for record in reused] != sorted(self.reused):
            raise CadError(CHECKS_NOT_PASSED, "reused assembly dependencies changed")
        if self._workspace_inputs() != self.data.get("workspace_inputs", {}):
            raise CadError(CHECKS_NOT_PASSED, "workspace assembly input changed")
        for record in [*self.records, *reused]:
            _verified_model(record["name"], self.models, record)

    def _page_path(self, digest):
        return self.path.with_name(f"{self.path.stem}-{digest}.receipts")

    def _restore_pages(self, saved):
        pages = saved.pop("receipt_pages")
        if (saved["stage"] != "saved" or not isinstance(pages, list)
                or len(pages) > len(self.order) // _PAGE_SIZE):
            raise CadError(SPEC_INVALID, "invalid receipt page index")
        records = []
        try:
            for digest in pages:
                if (not isinstance(digest, str) or len(digest) != 64
                        or any(c not in "0123456789abcdef" for c in digest)):
                    raise ValueError
                path = self._page_path(digest)
                if path.is_symlink() or not path.is_file():
                    raise ValueError
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError
                page = json.loads(raw)
                if not isinstance(page, list) or len(page) != _PAGE_SIZE:
                    raise ValueError
                records.extend(page)
            tail = saved.pop("tail")
            if not isinstance(tail, list) or len(tail) >= _PAGE_SIZE:
                raise ValueError
            records.extend(tail)
            if (any(not isinstance(r, dict) or not isinstance(r.get("name"), str) for r in records)
                    or len(records) != saved.pop("completed_count")
                    or len(self.order) - len(records) != saved.pop("remaining_count")):
                raise ValueError
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, "missing or inconsistent project receipt page") from exc
        saved.update(completed=records, remaining=self.order[len(records):])
        self._pages = pages

    def save(self, stage):
        self.data["stage"] = stage
        count = len(self.records)
        if stage == "saved" and len(self.order) > _PAGE_SIZE:
            # Publish immutable pages before their index. An interrupted replace
            # leaves the previous index and all its receipts readable.
            start = len(self._pages) * _PAGE_SIZE
            while start + _PAGE_SIZE <= count:
                raw = json.dumps(self.records[start:start + _PAGE_SIZE], ensure_ascii=False).encode()
                digest = hashlib.sha256(raw).hexdigest()
                path = self._page_path(digest)
                if not _matches_page(path, raw):
                    _atomic_write(path, raw)
                self._pages.append(digest)
                start += _PAGE_SIZE
            snapshot = {k: v for k, v in self.data.items() if k not in ("completed", "remaining")}
            snapshot.update(receipt_pages=self._pages, tail=self.records[start:],
                            completed_count=count, remaining_count=len(self.order) - count)
            payload = json.dumps(snapshot, ensure_ascii=False).encode()
        else:
            self.data["remaining"] = self.order[count:]
            payload = self.data
        _atomic_write(self.path, payload)

    def apply_bom_edits(self, result):
        # The assembly drawing can populate BOM properties in previously saved parts.
        edits = result.get("workspace_bom_properties")
        if not edits:
            return
        self._pages.clear()  # BOM updates can alter hashes in earlier pages.
        by_path = {}
        for item in [*self.records, *self.data.get("reused", []), *self.data.get("workspace_inputs", {}).values()]:
            by_path.setdefault(Path(item["file"]), []).append(item)
        for edit in edits:
            path = (self.work / edit["file"]).resolve()
            if self.work not in path.parents or Path(edit["file"]).anchor:
                raise CadError(CHECKS_NOT_PASSED, f"unexpected BOM property edit: {edit['file']}")
            items = by_path.get(path)
            if not items:
                continue
            if (any(item["sha256"] != edit["before_sha256"] for item in items)
                    or _sha256(path) != edit["after_sha256"]):
                raise CadError(CHECKS_NOT_PASSED, f"unexpected BOM property edit: {edit['file']}")
            for item in items:
                item["sha256"] = edit["after_sha256"]

    def record(self, receipt):
        self.data.pop("pending", None)
        self.records.append(receipt.info)
        self.save("saved")
