"""Resume a generated standalone part in another local change, with a fresh native read."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import shutil

from .. import output_areas
from .. import platform_files
from ..adapters.base import BuildResult
from ..changeset import _sha256
from ..errors import CadError, CHECKS_NOT_PASSED
from .resume import records_state
from ..ir import PartSpec
from ..ir.resolve import resolve_part
from .project_progress import _atomic_write, _verified_model


def _require(ok, reason):
    if not ok:
        raise CadError(CHECKS_NOT_PASSED, f"part recovery: {reason}")


def _identity(target):
    info = target.describe()
    return {k: info.get(k) for k in ("id", "node", "cad", "version", "revision", "adapter")}


def _file(path):
    _require(path.resolve() == path and path.is_file() and not path.is_symlink()
             and path.stat().st_nlink == 1, f"missing or redirected file {path.name}")
    return path


def _numbers(read):
    _require(read.get("source") == "cad" and len(read.get("bbox_mm") or []) == 3, "missing CAD measurements")
    values = [read.get("volume_mm3"), read.get("mass_kg"), *read["bbox_mm"]]
    _require(all(type(x) in (float, int) and math.isfinite(x) and x > 0 for x in values),
             "invalid CAD measurements")
    return values


def save_part(session, target, model):
    """The client keeps the digest. No path or prior regeneration verdict is accepted from a client."""
    receipt = _verified_model(model.name, {model.name: model})
    _require(model.kind == "part" and not model.deps and model.regen["status"] == "ok"
             and model.measured.get("override_mass") is False
             and not model.regen.get("errors") and model.spec_basis_sha256 == receipt["sha256"],
             "expected a clean generated part")
    native = _file(model.file)
    spec = _file(session.work / (model.name + ".spec.json"))
    _require(native == session.work / (model.name + target.adapter.ext["part"])
             and PartSpec.model_validate_json(spec.read_bytes()) == model.spec, "spec or native name mismatch")
    row = dict(version=1, change_id=session.id, project=session.project, identity=_identity(target),
               name=model.name, native_sha256=receipt["sha256"], spec_sha256=_sha256(spec),
               measurements=_numbers(model.measured), material=model.measured.get("material"))
    payload = json.dumps(row, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    digest = hashlib.sha256(payload).hexdigest()
    _atomic_write(session.root / ("part-"+digest+".json"), payload)
    return dict(change_id=session.id, sha256=digest)


def _read(session, target, change_id, digest):
    _require(re.fullmatch(r"c-[0-9]{8}-[0-9]{6}-[a-f0-9]{4}", change_id)
             and change_id != session.id and re.fullmatch(r"[0-9a-f]{64}", digest), "invalid receipt")
    root = session.policy.workspace_root / change_id
    manifest = _file(root / ("part-"+digest+".json"))
    _require(manifest.stat().st_size <= 65536, "oversize receipt")
    payload = manifest.read_bytes()
    _require(hashlib.sha256(payload).hexdigest() == digest, "receipt changed")
    row = json.loads(payload)
    _require(row["version"] == 1 and row["change_id"] == change_id and row["project"] == session.project
             and row["identity"] == _identity(target), "project or CAD target changed")
    name = row["name"]
    _require(name and not re.search(r'[\\/:*?"<>|\x00]', name) and name not in (".", ".."), "invalid part name")
    work = output_areas.work_and_out(root)[0]
    native = _file(work / (name + target.adapter.ext["part"]))
    sidecar = _file(work / (name + ".spec.json"))
    for path in (native, sidecar):
        session.policy.check_read(path)
    _require(_sha256(native) == row["native_sha256"] and _sha256(sidecar) == row["spec_sha256"],
             "saved native part or spec changed")
    return row, native, sidecar


@records_state
def restore_part(service, change_id, sha256):
    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    models = service.models[session.id]
    with target.lock:
        _require(adapter.cad == "solidworks" and adapter.tracks_native_specs and not session.committed
                 and not session.base_revision and not session.base_delivery, "expected a new SolidWorks change")
        created = []
        try:
            row, native, sidecar = _read(session, target, change_id, sha256)
            name = row["name"]
            _require(not any(n.casefold() == name.casefold() for n in (*models, *session.restored_native_models))
                     and not any(path.stem.casefold() == name.casefold() for path in session.work.iterdir()),
                     "name already in use")
            service.drawing_pool.require_document_headroom(adapter, operation="readback")
            for src, key in ((sidecar, "spec_sha256"), (native, "native_sha256")):
                dest = session.work / src.name
                _require(dest.resolve() == dest, "redirected destination")
                with src.open("rb") as source, dest.open("xb") as out:
                    created.append(dest)
                    shutil.copyfileobj(source, out)
                _require(_sha256(_file(dest)) == row[key], "copy mismatch")
            spec_path, part = created
            spec = PartSpec.model_validate_json(spec_path.read_bytes())
            _require(service._name_of(spec) == name and not spec.casting, "expected the recorded standalone part")
            service._project_links(models, {}, replacement=spec)
            measured = adapter.read_recovery_part(part, spec, resolve_part(spec))
            _require(measured.get("kind") == "part" and Path(measured["file"]).resolve() == part
                     and measured.get("override_mass") is False
                     and measured.get("material") == row["material"]
                     and all(math.isclose(x, y, rel_tol=1e-8, abs_tol=1e-8)
                             for x, y in zip(_numbers(measured), row["measurements"], strict=True)),
                     "native readback differs from original build")
            restored = BuildResult(part, dict(status="ok", errors=[], warnings=[]), measured)
            pending = {}
            result = service._build_model(session, target, pending, spec, restored=restored)
            service._check_rebuild(result)
            _require(service._session() is session and _sha256(_file(part)) == row["native_sha256"]
                     and _sha256(_file(spec_path)) == row["spec_sha256"], "session or copy changed during restore")
            result["restored_from"] = dict(change_id=change_id, sha256=sha256, native_sha256=row["native_sha256"],
                                           spec_sha256=row["spec_sha256"], rebuilt=False)
            platform_files.record(spec_path)  # 原会话由平台写出，摘要已核对
            session.log("restore_part", result["restored_from"], {"name": name, "rules": result["rules"]})
            models.update(pending)
            created.clear()
            return result
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"part recovery failed: {exc}") from exc
        finally:
            for path in reversed(created):
                path.unlink(missing_ok=True)
