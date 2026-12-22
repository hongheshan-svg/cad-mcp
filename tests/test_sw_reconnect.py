"""A gateway that missed registration must not create a replacement desktop."""
import sys
import threading
from types import SimpleNamespace as Obj

import pytest
import yaml

from cadmcp.adapters.solidworks import adapter, executor, memory, parallel
from cadmcp.errors import CadError, TARGET_BUSY
from cadmcp.gateway import cad_owner, server, service


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    state = Obj(pid=42, started="first", lock="unlocked", revision="32.5.0", processes={42: "sldworks.exe"},
                documents=0, busy=False, available=False, owner=True, calls=[], on_attach=None)
    cfg = tmp_path/"node.yaml"
    worker = dict(id="sw", adapter="solidworks", version="2024", visible=True, drawing_frame_left_mm=20,
                  part_drawing_frame_left_mm=25, templates={"part": "custom.prtdot"})

    def create(*, mock=False, **changes):
        workers = [dict(worker, **changes)]
        if mock:
            workers.append(dict(id="preview", adapter="mock", cad="solidworks", version="2024"))
        cfg.write_text(yaml.safe_dump(dict(node_id="station", workers=workers)), encoding="utf8")
        return service.CadService.from_config(str(cfg), workspace_root=str(tmp_path/"work"))

    class App:
        def GetProcessID(self):
            return state.pid

        def GetDocumentCount(self):
            return state.documents

        def RevisionNumber(self):
            return state.revision

        @property
        def CommandInProgress(self):
            return state.busy

        def __setattr__(self, name, value):
            pytest.fail(f"unexpected write to SW: {name}")

    def lookup(pid, progid):
        state.calls.append((pid, progid, threading.get_ident()))
        if not state.available:
            raise CadError(TARGET_BUSY, "waiting for registration", details=dict(stage="rot_lookup", pid=pid))
        if state.on_attach and len(state.calls) == 3:
            state.on_attach()
        return App(), "pid_rot"

    monkeypatch.setattr(cad_owner, "held_here", lambda: state.owner)
    monkeypatch.setattr(cad_owner, "acquire", lambda *a: state.owner)
    monkeypatch.setattr(adapter, "sys", Obj(platform="win32"))
    monkeypatch.setattr(executor, "load_constants", lambda: Obj(swDocPART=1, swDocASSEMBLY=2, swDocDRAWING=3))
    for module in (adapter, parallel):
        monkeypatch.setattr(module, "_api_library", lambda version: None)
        monkeypatch.setattr(module, "_bind_interface", lambda lib, name, raw: raw)
    monkeypatch.setattr(adapter, "_desktop_started", lambda pid: state.started)
    monkeypatch.setattr(adapter, "_connect_application", lambda *a: pytest.fail("COM activation"))
    monkeypatch.setattr(parallel, "_new_server", lambda *a, **kw: pytest.fail("launch"))
    monkeypatch.setattr(parallel, "_existing_desktop", lookup)
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda pid: state.lock)
    for module in [memory, parallel]:
        monkeypatch.setattr(module, "cad_processes", lambda: state.processes)
    monkeypatch.setattr(server, "_svc", None)
    return create, state


def test_offline_preflight_during_unavailable_desktop_is_independent(desktop):
    from project_queue_stress import project_drawings
    from cadmcp.gateway.drawing_pool import DrawingJob

    create, state = desktop
    pairs, _, _ = project_drawings()
    jobs = [DrawingJob(part=p, drawing=d) for p, d in pairs]
    with server.serve_on_worker(create):
        first = server.cad_list_targets()
        state.lock = "locked"
        assert server.cad_reconnect_sw("sw")["error"]["details"]["stage"] == "desktop_lock"
        result = server.cad_preflight_sw_queue(jobs)
        assert result["status"] == "compiled" and result["errors"] == 0
        assert len(result["documents"]) == 2 * len(jobs)
        assert server.cad_list_targets() == first and len(state.calls) == 1


@pytest.mark.parametrize("mock", [True, False])
def test_retry_on_original_service_thread_after_delayed_registration(desktop, mock):
    create, state = desktop
    with server.serve_on_worker(lambda: create(mock=mock)):
        first = server.cad_list_targets()
        assert first["sw_reconnect"] == {"sw": dict(version="2024", pid=42, started="first",
                                                     initial_stage="rot_lookup", mode="existing_only")}
        assert "custom.prtdot" not in str(first)
        delayed = server.cad_reconnect_sw("sw")
        assert not delayed["ok"] and delayed["error"]["details"]["stage"] == "rot_lookup"
        assert server.cad_list_targets() == first
        state.available = True
        result = server.cad_reconnect_sw("sw")
        assert result["ok"] and result["active"] == ("preview" if mock else "sw"), result
        assert result["host"] == dict(pid=42, revision="32.5.0", started="first")
        t = server.svc().targets["sw"]
        assert t.node == "station" and t.adapter.templates == {"part": "custom.prtdot"}
        assert (t.part_drawing_frame_left_mm, t.drawing_frame_left_mm) == (25, 20)
        success = server.cad_list_targets()
        assert "sw_reconnect" not in success and not success["unavailable"]
        assert not server.cad_reconnect_sw("sw")["ok"]
        assert len(state.calls) == 4 and len({r[2] for r in state.calls}) == 1


@pytest.mark.parametrize("field,change", [
    ("started", "new"), ("processes", {}), ("processes", {42: "sldworks.exe", 51: "sldworks.exe"}),
    ("owner", False), ("lock", "locked"), ("lock", "unknown"), ("documents", 1),
    ("busy", True), ("revision", "33.0.0"), ("pid", 43)])
def test_refuse_without_publishing_or_clearing_retry(desktop, field, change):
    create, state = desktop
    svc = create()
    state.available = True
    setattr(state, field, change)
    with pytest.raises(CadError):
        svc.reconnect_sw("sw")
    assert not svc.targets and "sw" in svc.target_errors and "sw" in svc.list_targets()["sw_reconnect"]
    assert len(state.calls) == (1 if field in {"owner", "started", "lock", "processes"} else 2)


@pytest.mark.parametrize("field,change", [("documents", 1), ("revision", "32.5.1"), ("lock", "locked"),
                                          ("started", "new"), ("owner", False)])
def test_state_changed_between_probe_and_final_binding(desktop, field, change):
    create, state = desktop
    svc = create()
    state.available = True
    state.on_attach = lambda: setattr(state, field, change)
    with pytest.raises(CadError):
        svc.reconnect_sw("sw")
    assert not svc.targets and svc.active_target is None


def test_hidden_desktop_or_unknown_target_never_eligible(desktop):
    create, state = desktop
    svc = create(visible=False)
    assert "sw_reconnect" not in svc.list_targets()
    for key in ("sw", "arbitrary"):
        with pytest.raises(CadError):
            svc.reconnect_sw(key)
    assert len(state.calls) == 1


@pytest.mark.parametrize("exit_during_check", [True, False])
def test_late_launch_requires_original_process_still_alive(monkeypatch, tmp_path, exit_during_check):
    launches = []
    process = Obj(pid=42, poll=iter([None, 0 if exit_during_check else None]).__next__)
    monkeypatch.setitem(sys.modules, "pythoncom", Obj())
    monkeypatch.setattr(parallel, "subprocess", Obj(Popen=lambda *a, **kw: launches.append(a) or process))
    monkeypatch.setattr(parallel, "cad_processes", lambda: {})
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda pid: "unlocked")
    monkeypatch.setattr(adapter, "_desktop_started", lambda pid: "first")

    def timeout(pid, stage, *a, **kw):
        raise CadError(TARGET_BUSY, "late", details=dict(stage=stage, pid=pid, timeout_s=120))

    monkeypatch.setattr(parallel, "_read_desktop", timeout)
    with pytest.raises(CadError) as caught:
        parallel._new_server(tmp_path/"SLDWORKS.exe", 120, single=True)
    assert len(launches) == 1 and caught.value.details["stage"] == "rot_lookup"
    assert caught.value.details.get("started") == (None if exit_during_check else "first")


def test_initial_identity_timeout_can_recover_without_replaying_startup(desktop, monkeypatch):
    create, state = desktop
    state.available = True
    real = parallel._read_desktop

    def first_timeout(pid, stage, read, *a, **kw):
        if stage == "desktop_identity" and len(state.calls) == 1:
            raise CadError(TARGET_BUSY, "busy", details=dict(pid=pid, stage=stage, timeout_s=5))
        return real(pid, stage, read, *a, **kw)

    monkeypatch.setattr(parallel, "_read_desktop", first_timeout)
    svc = create()
    assert svc.list_targets()["sw_reconnect"]["sw"]["initial_stage"] == "desktop_identity"
    assert svc.reconnect_sw("sw")["ok"]
    assert len(state.calls) == 3
