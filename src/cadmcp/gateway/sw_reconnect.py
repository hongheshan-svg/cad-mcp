"""Restore a configured desktop worker after a transient initial handshake failure."""
import logging
from copy import deepcopy
from dataclasses import dataclass

from ..errors import CadError, TARGET_BUSY, TARGET_UNAVAILABLE
from . import cad_owner


@dataclass(frozen=True)
class _Pending:
    worker: dict
    node: str
    part_frame: float
    drawing_frame: float
    pid: int
    started: str
    stage: str

    def describe(self):
        return dict(version=str(self.worker["version"]), pid=self.pid, started=self.started,
                    initial_stage=self.stage, mode="existing_only")


def remember_failure(service, worker, error, node, part_frame, drawing_frame):
    d = error.details or {}
    if (worker.get("adapter") != "solidworks" or worker.get("visible", True) is not True
            or worker.get("memory_hard_limit_mb", 0) != 0 or error.code != TARGET_BUSY
            or d.get("stage") not in {"rot_lookup", "desktop_identity"}
            or type(d.get("pid")) is not int or d["pid"] <= 0
            or not isinstance(d.get("started"), str) or not d["started"]):
        return
    service._pending_sw[worker["id"]] = _Pending(deepcopy(worker), node, float(part_frame), float(drawing_frame),
                                                 d["pid"], d["started"], d["stage"])


def _check_process(pending):
    from ..adapters.solidworks.adapter import _desktop_started
    from ..adapters.solidworks.memory import cad_processes
    from ..adapters.solidworks.parallel import _desktop_lock_state

    if not cad_owner.held_here():
        raise CadError(TARGET_BUSY, "this gateway no longer owns the CAD lock")
    if (cad_processes() != {pending.pid: "sldworks.exe"}
            or _desktop_started(pending.pid) != pending.started):
        raise CadError(TARGET_BUSY, "original SolidWorks desktop process required",
                       details=dict(stage="process_changed", pid=pending.pid))
    lock = _desktop_lock_state(pending.pid)
    if lock != "unlocked":
        raise CadError(TARGET_BUSY, "cannot confirm an unlocked SolidWorks desktop",
                       details=dict(stage="desktop_lock", desktop_lock=lock, pid=pending.pid),
                       hint="保留原 SW 窗口，确认桌面解锁后再试。")


def reconnect(service, target):
    from ..adapters.solidworks.adapter import SolidWorksAdapter
    from ..adapters.solidworks.parallel import probe_existing
    from ..versioning import sw_version_from_revision
    from .service import Target, make_adapter

    if target in service.targets or target not in service._pending_sw:
        raise CadError(TARGET_UNAVAILABLE, "target is not awaiting a SolidWorks startup retry",
                       hint="用 cad_list_targets 查看 sw_reconnect 中可复查的目标。")
    if any(isinstance(t.adapter, SolidWorksAdapter) for t in service.targets.values()):
        raise CadError(TARGET_BUSY, "a SolidWorks worker is already bound")
    pending = service._pending_sw[target]
    _check_process(pending)
    version = str(pending.worker["version"])
    probe = probe_existing(version)
    if not probe["ok"]:
        raise CadError(TARGET_BUSY, "SolidWorks is still unavailable", details=probe,
                       hint=probe.get("error", {}).get("hint") or "保留原窗口，接口可用后重试。")
    if (probe["pid"] != pending.pid or probe["started"] != pending.started
            or sw_version_from_revision(probe["revision"]) != version or probe["desktop_lock"] != "unlocked"
            or probe["documents"] != 0 or probe["command_in_progress"]):
        raise CadError(TARGET_BUSY, "retry requires the original idle, empty SolidWorks desktop",
                       details=probe)
    host = {key: probe[key] for key in ("pid", "started", "revision")}
    _check_process(pending)
    # recovery_host selects the attach-only constructor. A disappearing desktop
    # must never turn an explicit reconnect into normal worker creation.
    adapter = make_adapter(pending.worker, recovery_host=host)
    if adapter.project_host_identity() != host:
        raise CadError(TARGET_BUSY, "SolidWorks identity changed during retry")
    _check_process(pending)
    bound = Target(target, adapter, pending.node, part_drawing_frame_left_mm=pending.part_frame,
                   drawing_frame_left_mm=pending.drawing_frame)
    info = bound.describe()
    service.targets[target] = bound
    service.target_errors.pop(target, None)
    del service._pending_sw[target]
    logging.getLogger("cadmcp").info("已连接 %s", target)
    if service.active_target is None:
        service.active_target = target
    return dict(ok=True, target=info, active=service.active_target, host=host, mode="existing_only")
