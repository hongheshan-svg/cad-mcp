"""Run one native resize trial on an existing idle SolidWorks 2024 desktop."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import math
import ntpath
from pathlib import Path, PureWindowsPath

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter, _desktop_started
from cadmcp.adapters.solidworks.memory import cad_processes, require_headroom
from cadmcp.adapters.solidworks.parallel import _desktop_lock_state, probe_existing
from cadmcp.changeset import _sha256
from cadmcp.errors import CadError, TARGET_BUSY
from cadmcp.gateway import cad_owner
from cadmcp.gateway.drawing_pool import ProjectConfig
from cadmcp.gateway.native_resize import plan_resize, trial_resize, verify_resize_save
from cadmcp.gateway.service import CadService, Target
from cadmcp.gateway.station_input import _bytes, _check
from cadmcp.gateway.step_change import _compare, _load
from cadmcp.learn.step_shoulders import _LIMIT
from cadmcp.native_resize import NativeResize
from cadmcp.policy import Policy
from cadmcp.versioning import sw_version_from_revision

WORKSPACE = Path(__file__).resolve().parents[2] / ".cache" / "sw2024-resize"


def _guard(pid, started=None):
    if pid <= 0 or cad_processes() != {pid: "sldworks.exe"}:
        raise CadError(TARGET_BUSY, "expected only the specified SolidWorks PID")
    if _desktop_lock_state(pid) != "unlocked":
        raise CadError(TARGET_BUSY, "unlocked desktop required")
    budget = ProjectConfig()
    require_headroom(budget.reserve_mb + budget.native_step_mb)
    stamp = _desktop_started(pid)
    if not stamp or (started is not None and stamp != started):
        raise CadError(TARGET_BUSY, "desktop process changed")
    return stamp


def _identity(pid):
    started = _guard(pid)
    probe = probe_existing("2024")
    if not probe["ok"]:
        raise CadError(TARGET_BUSY, "existing desktop probe failed", details=probe)
    _check(probe["pid"] == probe["observed_pid"] == pid and probe["started"] == started
           and probe["desktop_lock"] == "unlocked" and probe["documents"] == 0
           and probe["command_in_progress"] is False
           and sw_version_from_revision(probe["revision"]) == "2024", "expected idle SolidWorks 2024")
    _guard(pid, started)
    return dict(pid=pid, started=started, revision=probe["revision"])


class TrialDesktop(SolidWorksAdapter):
    def __init__(self, host):
        self.host = host
        # The normal connection path may launch a new instance if a process disappears.
        super().__init__("2024", recovery_host=host)

    def require_idle_readback(self, operation="resize"):
        _guard(self.host["pid"], self.host["started"])
        _check(self.project_host_identity() == self.host, "desktop identity changed")
        super().require_idle_readback(operation)

    def capture_resize_part(self, path, configuration, out):
        # The gateway measures a cold export, then removes its temporary directory.
        # Retain those exact bytes, including the saved variant's first measured STEP.
        _check(self._project_pid == self.host["pid"], "unexpected capture host")
        _check(path in (self.work_source, self.output), "unexpected part for resize capture")
        _local_file(path)
        _check(out.resolve() == out and out.parent.parent == self.work_source.parent.parent
               and not out.exists() and not out.is_symlink(),
               "expected a fresh session export")
        info = super().capture_resize_part(path, configuration, out)
        if self.output is not None:
            stage = "after" if path == self.output else "before"
            review = self.output.parent.parent / "review"
            _check(review.resolve(strict=True) == review, "redirected STEP export")
            data = _bytes(_local_file(out), _LIMIT, _sha256(out))
            with (review / f"{stage}.step").open("xb") as stream:
                stream.write(data)
        return info

    def prepare_edit_save(self, path, dependents):
        # The general adapter can unload resident models. This trial must find none.
        self.require_idle_readback()
        _check(path == self.output and not dependents, "expected only the new trial part")
        super().prepare_edit_save(path, dependents)

    def apply_edits(self, path, edits, **kwargs):
        self.require_idle_readback()
        _check(path.resolve(strict=True) == self.output and path.stat().st_nlink == 1
               and _sha256(path) == self.source_digest and _sha256(self.source) == self.source_digest,
               "expected an independent, unchanged trial copy")
        return super().apply_edits(path, edits, **kwargs)


def _part_name(name):
    path = PureWindowsPath(name)
    reserved = ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else path.is_reserved()
    return (path.name == name and path.suffix.lower() == ".sldprt" and not reserved
            and not any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name))


def _local_file(path):
    _check(path.resolve(strict=True) == path and path.is_file() and path.stat().st_nlink == 1,
           "expected an independent session file")
    return path


def recorded_request(payload):
    """Only the two optional lists can be absent in pre-feature receipts."""
    return {"feature_drives": [], "material_edits": [], **payload}


def check_recorded_host(host):
    """Validate the recorded desktop only. Offline review never probes a running process."""
    _check(isinstance(host, dict) and type(host.get("pid")) is int and host["pid"] > 0
           and isinstance(host.get("started"), str) and host["started"].strip()
           and isinstance(host.get("revision"), str) and host["revision"].split(".")[0].isdigit()
           and sw_version_from_revision(host["revision"]) == "2024", "invalid recorded SolidWorks 2024 host")


def _check_delivery(root, req, result, *, replay=None):
    _check(result["ok"] is True and result["applied"] is True and result["dry_run"] is False
           and result["pending_native_revision"] is False
           and result["production_release"] is False and result["assembly_verified"] is False
           and result["change_id"] == root.name and result["save_as"] == req.save_as
           and recorded_request(result["request"]) == req.model_dump(mode="json", exclude={"change_id", "dry_run"})
           and result["before"]["native_sha256"] == req.source.sha256
           and result["before"]["material"] == result["after"]["material"], "inconsistent resize receipt")
    verify_resize_save(req, result["drives"], result.get("regen"), result.get("saved_edit_verification"),
                       result["after"]["native_sha256"])
    files = {}
    for stage, name in (("before", req.source.file), ("after", req.save_as)):
        row = result[stage]
        native = _local_file(root / "work" / name)
        step = _local_file(root / "review" / f"{stage}.step")
        _check(row["file"] == name and row["status"] == "matched" and not row["issues"]
               and row["configuration"] == req.configuration and row["original_sha256"] == req.original.sha256
               and _sha256(native) == row["native_sha256"], f"{stage} native part or receipt changed")
        shape = _bytes(step, _LIMIT, row["revised_sha256"])
        if replay is not None:
            report = _compare(req.change(baseline=stage == "before"), replay, shape)
            _check(report["matched"], f"{stage} STEP geometry differs from requested resize")
            if req.material_edits:
                for kind in ("added", "removed"):
                    measured = row.get(f"{kind}_mm3")
                    _check(type(measured) in (int, float) and math.isclose(
                        measured, report["change"][kind]["volume_mm3"], rel_tol=1e-8, abs_tol=1e-5),
                        f"{stage} material change differs from receipt")
        files[stage] = dict(native=f"work/{name}", native_sha256=row["native_sha256"],
                            step=f"review/{stage}.step", step_sha256=row["revised_sha256"])
    return files


def read_request(path):
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    return NativeResize.model_validate(raw["request"] if set(raw) == {"request"} else raw)


def _inputs(req, source):
    original = Path(req.original.file)
    _check(source.is_file() and source.name == req.source.file and _part_name(source.name),
           "source must match the requested SLDPRT basename")
    _check(_part_name(req.save_as) and req.save_as.casefold() != source.name.casefold(),
           "expected a distinct SLDPRT output basename")
    _check(WORKSPACE.resolve() == WORKSPACE, "workspace must not be redirected")
    policy = Policy(WORKSPACE, WORKSPACE / "unused", read_allow=[source, original.resolve()])
    _check(_sha256(source) == req.source.sha256, "native source digest changed")
    return policy, _load(policy, req.original)


def offline_plan(req, source):
    _, data = _inputs(req, source)
    return dict(ok=True, offline=True, applied=False, native_verified=False,
                production_release=False, **plan_resize(req, data))


def review_delivery(req, source, root, *, host=None):
    _, data = _inputs(req, source)
    _check(root.parent == WORKSPACE and root.resolve(strict=True) == root, "review requires a local resize session")
    result = json.loads(_local_file(root / "resize-result.json").read_text(encoding="utf-8"))
    _check(result["applied"] is True, "review requires a completed resize")
    check_recorded_host(result.get("host"))
    _check(result["idle_after"] is True and result["inputs_unchanged"] is True and result["workspace"] == str(root)
           and (host is None or result["host"] == host)
           and result["drives"] == plan_resize(req, data)["drives"], "inconsistent session or drives")
    files = _check_delivery(root, req, result, replay=data)
    _check(files == result["files"], "inconsistent delivery files")
    drives = [dict(drive, saved_mm=command["actual"]) for drive, command in zip(
        result["drives"], result["saved_edit_verification"]["commands"], strict=True)]
    return dict(ok=True, offline=True, applied=False, native_verified=False, geometry_verified=True,
                production_release=False, workspace=str(root), files=files, drives=drives,
                material_edits=[edit.name for edit in req.material_edits],
                **({"removed_mm3": result["after"]["removed_mm3"]} if req.material_edits else {}))


@contextmanager
def connected(pid):
    if cad_owner.held_here() or not cad_owner.acquire("stdio"):
        raise CadError(TARGET_BUSY, "CAD owner lock unavailable")
    try:
        host = _identity(pid)
        desktop = TrialDesktop(host)
        desktop.require_idle_readback()
        yield desktop
    finally:
        cad_owner.release()


def native_trial(req, source, desktop, *, apply, on_start=None):
    req = req.model_copy(update={"dry_run": not apply})
    policy, data = _inputs(req, source)
    del data
    desktop.require_idle_readback()
    svc = CadService(policy, [Target("sw2024", desktop)])
    req.change_id = svc.change_begin("ResizeTrial", [str(source)], existing="new")["change_id"]
    session = svc._session()
    desktop.output = session.work / req.save_as if apply else None
    desktop.work_source = session.work / req.source.file
    desktop.source, desktop.source_digest = source, req.source.sha256
    if apply:
        (session.root / "review").mkdir()
        if on_start is not None:
            on_start(session.id)
    try:
        result = trial_resize(svc, req)
        if apply:
            result["request"] = req.model_dump(mode="json", exclude={"change_id", "dry_run"})
            result["files"] = _check_delivery(session.root, req, result)
    finally:
        _check(_sha256(source) == req.source.sha256 and _sha256(Path(req.original.file)) == req.original.sha256,
               "external input changed during trial")
        desktop.require_idle_readback()
    result.update(host=desktop.host, idle_after=True, inputs_unchanged=True, workspace=str(session.root))
    with (session.root / "resize-result.json").open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    return result


def run(args):
    req = read_request(args.request)
    source = args.source.resolve(strict=True)
    if args.offline:
        return offline_plan(req, source)
    if args.review:
        return review_delivery(req, source, args.review.resolve(strict=True))
    _inputs(req, source)
    with connected(args.pid) as desktop:
        return native_trial(req, source, desktop, apply=args.apply)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--request", type=Path, required=True, help="NativeResize JSON or MCP arguments")
    parser.add_argument("--source", type=Path, required=True, help="original standalone SLDPRT")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--pid", type=int, help="PID of the only running SolidWorks desktop")
    mode.add_argument("--offline", action="store_true", help="check inputs and replay STEP only")
    mode.add_argument("--review", type=Path, help="verify a completed local resize session without CAD")
    parser.add_argument("--apply", action="store_true", help="save and verify a new workspace copy")
    args = parser.parse_args(argv)
    if args.pid is None and args.apply:
        parser.error("--apply requires --pid")
    try:
        report = run(args)
    except CadError as exc:
        report = exc.to_dict()
    except Exception as exc:
        report = dict(ok=False, error=dict(code=type(exc).__name__, message=str(exc)))
    print(json.dumps(report, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
