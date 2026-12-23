from types import SimpleNamespace as Obj
import sys

import pytest

from cadmcp.adapters.solidworks import adapter, memory, parallel, resource_counts
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService


@pytest.fixture
def stable_process(monkeypatch):
    monkeypatch.setitem(sys.modules, "win32ts", Obj(ProcessIdToSessionId=lambda _: 1))
    monkeypatch.setattr(adapter, "_desktop_started", lambda pid: "old")


def _desktop():
    ad = adapter.SolidWorksAdapter.__new__(adapter.SolidWorksAdapter)
    ad.version = "2024"
    ad.visible = False
    ad.constants = Obj(swDocPART=1, swDocASSEMBLY=2, swDocDRAWING=3)
    return ad


@pytest.mark.parametrize("scenario", ["idle", "multiple", "unregistered", "wrong_pid", "changed", "wrong_version"])
def test_existing_desktop_never_activates_or_restarts(monkeypatch, stable_process, scenario):
    ad = _desktop()
    app = Obj(GetProcessID=lambda: 43 if scenario == "wrong_pid" else 42,
              RevisionNumber=lambda: "33.0" if scenario == "wrong_version" else "32.5.0", Visible=True)
    processes = {42: "sldworks.exe", 99: "parametric.exe"}
    if scenario == "multiple":
        processes[43] = "sldworks.exe"
    samples = iter([processes, {} if scenario == "changed" else processes])
    monkeypatch.setattr(memory, "cad_processes", lambda: next(samples))
    monkeypatch.setattr(adapter, "_connect_application", lambda _: pytest.fail("started another desktop"))
    monkeypatch.setattr(adapter, "_api_library", lambda _: None)
    monkeypatch.setattr(adapter, "_bind_interface", lambda lib, name, raw: raw)
    monkeypatch.setattr(parallel, "_find_instance", lambda pid: app if pid == 42 and scenario != "unregistered" else None)
    if scenario == "unregistered":
        monkeypatch.setattr(parallel, "cad_processes", lambda: processes)
        monkeypatch.setattr(parallel, "_machine_clsid", lambda _: None)
        monkeypatch.setitem(sys.modules, "pythoncom", Obj())
        monkeypatch.setattr(parallel, "time", Obj(monotonic=iter([0, 6]).__next__))
    if scenario == "idle":
        ad._connect()
        assert ad.sw._app is app
        assert ad.info()["desktop_binding"] == dict(pid=42, route="pid_rot", recovery=False)
        ad.recycle_every, ad.recycle_memory_mb, ad._builds = 1, 1, 60
        ad._recycle_if_needed()
        with pytest.raises(CadError, match="cannot restart desktop"):
            ad._restart()
    else:
        with pytest.raises(CadError):
            ad._connect()
    assert app.Visible


def test_wait_uses_only_original_desktop(monkeypatch):
    app = object()
    registrations = iter([None, None, app])
    monkeypatch.setattr(parallel, "_find_instance", lambda pid: next(registrations) if pid == 42 else pytest.fail())
    monkeypatch.setattr(parallel, "cad_processes", lambda: {42: "sldworks.exe"})
    monkeypatch.setattr(parallel, "time", Obj(monotonic=lambda: 0, sleep=lambda _: None))
    assert parallel._wait_for_desktop(42) is app
    monkeypatch.setattr(parallel, "_find_instance", lambda _: None)
    monkeypatch.setattr(parallel, "cad_processes", lambda: {43: "sldworks.exe"})
    with pytest.raises(CadError, match="changed"):
        parallel._wait_for_desktop(42)
    with pytest.raises(CadError) as error:
        parallel._wait_for_desktop(42, timeout=0)
    assert error.value.to_dict()["error"]["details"]["stage"] == "rot_lookup"


@pytest.mark.parametrize("fault", ["none", "exit", "wrong_pid", "timeout"])
def test_visible_launch_requires_reusable_pid_not_com_activation(monkeypatch, fault):
    ad = _desktop()
    ad.visible = True
    process = Obj(pid=42, poll=lambda: 1 if fault == "exit" else None)
    app = Obj(GetProcessID=lambda: 43 if fault == "wrong_pid" else 42,
              RevisionNumber=lambda: "32.5.0", Visible=False)
    samples = iter([{}, {42: "sldworks.exe"}])
    calls = []

    def launch(path, timeout, *, single):
        calls.append((path, timeout, single))
        if fault == "timeout":
            raise CadError("TARGET_UNAVAILABLE", "no registration")
        return process, app

    monkeypatch.setattr(memory, "cad_processes", lambda: next(samples))
    monkeypatch.setattr(adapter, "_connect_application", lambda _: pytest.fail("activated COM"))
    monkeypatch.setattr(adapter, "_api_library", lambda _: None)
    monkeypatch.setattr(adapter, "_bind_interface", lambda lib, name, raw: raw)
    monkeypatch.setattr(parallel, "_desktop_executable", lambda progid: progid)
    monkeypatch.setattr(parallel, "_new_server", launch)
    if fault == "none":
        ad._connect()
        assert app.Visible and ad.sw._app is app
    else:
        with pytest.raises(CadError):
            ad._connect()
        assert not app.Visible
    assert calls == [("SldWorks.Application.32", 120, True)]


def test_launch_aborted_if_sw_appears_during_preparation(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "pythoncom", Obj())
    monkeypatch.setattr(parallel, "cad_processes", lambda: {42: "sldworks.exe"})
    monkeypatch.setattr(parallel, "subprocess", Obj(Popen=lambda *a, **k: pytest.fail("second instance")))
    with pytest.raises(CadError, match="appeared"):
        parallel._new_server(tmp_path / "sldworks.exe", 120, single=True)


@pytest.mark.parametrize("fault", ["none", "started", "version", "second"])
def test_recovery_after_registration_rechecks_identity(monkeypatch, fault):
    ad = _desktop()
    original = ad.sw = object()
    expected = dict(pid=42, revision="32.5.0", started="old")
    app = Obj(RevisionNumber=lambda: "33.0" if fault == "version" else "32.5.0")
    samples = iter([{42: "sldworks.exe"}, {42: "sldworks.exe", 99: "sldworks.exe"}
                    if fault == "second" else {42: "sldworks.exe"}])
    monkeypatch.setattr(memory, "cad_processes", lambda: next(samples))
    monkeypatch.setattr(adapter, "_api_library", lambda _: None)
    monkeypatch.setattr(adapter, "_bind_interface", lambda lib, name, raw: raw)
    monkeypatch.setattr(parallel, "_wait_for_desktop", lambda pid: app if pid == 42 else pytest.fail())
    monkeypatch.setattr(ad, "_host_identity", lambda app, require_idle: dict(
        expected, revision=app.RevisionNumber(), started="new" if fault == "started" else "old"))
    if fault == "none":
        ad._attach_project_host(expected)
        assert ad.sw._app is app
    else:
        with pytest.raises(CadError, match="identity changed"):
            ad._attach_project_host(expected)
        assert ad.sw is original


@pytest.mark.parametrize("fault", [None, 0x80010108, -2147220995, 0x80010001, "wrong_pid"])
def test_only_lost_application_can_rebind_after_save(monkeypatch, stable_process, fault):
    ad = _desktop()
    ad._project_pid = 42
    expected = dict(pid=42, started="old", revision="32.5.0")
    calls = []

    def pid():
        if isinstance(fault, int):
            exc = RuntimeError("COM")
            exc.hresult = fault
            raise exc
        return 43 if fault else 42

    ad.sw = Obj(_app=Obj(GetProcessID=pid))
    monkeypatch.setattr(ad, "_attach_project_host", calls.append)
    if fault in (0x80010108, -2147220995):
        assert ad.reconnect_after_save(expected) == fault
        assert calls == [expected]
        return
    if fault == 0x80010001:
        clock = _clock(monkeypatch)
        with pytest.raises(CadError) as caught:
            ad.reconnect_after_save(expected)
        assert clock.now == 5
        assert caught.value.details == dict(stage="saved_probe", attempts=20, pid=42, timeout_s=5., hresult=fault)
    elif fault:
        with pytest.raises(CadError):
            ad.reconnect_after_save(expected)
    else:
        assert ad.reconnect_after_save(expected) is None
    assert not calls


@pytest.mark.parametrize("suffix", ["", " -Embedding", ".bak"])
def test_desktop_path_uses_machine_version_only(monkeypatch, tmp_path, suffix):
    from contextlib import nullcontext

    exe = tmp_path / "SolidWorks Corp" / "sldworks.exe"
    exe.parent.mkdir()
    exe.touch()
    clsid = "{afbec3b2-b1a6-4908-b608-d97d2aab5498}"
    keys = {"SOFTWARE\\Classes\\SldWorks.Application.32\\CLSID": clsid,
            "SOFTWARE\\Classes\\CLSID\\" + clsid + "\\LocalServer32": f'"{exe}"{suffix}'}
    registry = Obj(HKEY_LOCAL_MACHINE=1, KEY_READ=2, KEY_WOW64_64KEY=4,
                   OpenKey=lambda root, key, _, access: nullcontext(keys[key]) if (root, access) == (1, 6) else pytest.fail(),
                   QueryValueEx=lambda value, _: (value, 1))
    monkeypatch.setitem(sys.modules, "winreg", registry)
    if suffix:
        with pytest.raises(CadError):
            parallel._desktop_executable("SldWorks.Application.32")
    else:
        assert parallel._desktop_executable("SldWorks.Application.32") == exe


@pytest.mark.parametrize("scenario", ["wrong_pid", "busy", "pinned", "document"])
def test_protect_worker_during_project_or_activity(scenario):
    ad = _desktop()
    ad._memory_budget = Obj(pid=42)
    ad.sw = Obj(GetProcessID=lambda: 99 if scenario == "wrong_pid" else 42,
                CommandInProgress=scenario == "busy", GetDocumentCount=lambda: int(scenario == "document"),
                ExitApp=lambda: pytest.fail("closed SW"))
    if scenario == "pinned":
        ad._project_pid = 42
    with pytest.raises(CadError):
        ad._restart()


def test_capacity_process_snapshot_is_opt_in(monkeypatch, tmp_path):
    svc = CadService.from_config(None, workspace_root=tmp_path)
    monkeypatch.setattr(server, "_svc", svc)
    monkeypatch.setattr(memory, "solidworks_snapshot", lambda: pytest.fail("implicit scan"))
    monkeypatch.setattr(resource_counts, "inspection_resources", lambda: pytest.fail("implicit diagnostics"))
    assert "solidworks" not in server.cad_drawing_capacity()
    monkeypatch.setattr(memory, "solidworks_snapshot", lambda: dict(status="not_observed", processes=[]))
    monkeypatch.setattr(memory, "client_memory_snapshot", lambda: dict(commit_used_percent=50))
    monkeypatch.setattr(resource_counts, "inspection_resources", lambda: dict(
        pagefile_used_percent=100, configured_gdi_process_quota=10000))
    result = server.cad_drawing_capacity(inspect_solidworks=True)
    assert result["solidworks"]["status"] == "not_observed"
    assert result["memory_snapshot"] == dict(commit_used_percent=50, pagefile_used_percent=100,
                                              configured_gdi_process_quota=10000)


def test_gui_peaks_only_for_explicit_inspection(monkeypatch):
    errors = []
    monkeypatch.setattr(resource_counts.ct, "set_last_error", errors.append, raising=False)
    monkeypatch.setattr(resource_counts.ct, "get_last_error", lambda: errors[-1], raising=False)
    calls = []

    def gui(handle, flag):
        assert handle == 17
        calls.append(flag)
        if flag == 4:
            errors.append(5)
        return {0: 90, 1: 0, 2: 215, 4: 0}[flag]

    assert resource_counts._gui_counts(gui, 17, "client", False) == dict(client_gdi=90, client_user=0)
    assert calls == [0, 1]
    assert resource_counts._gui_counts(gui, 17, "solidworks", True) == dict(
        solidworks_gdi=90, solidworks_user=0, solidworks_gdi_peak=215)
    assert calls[2:] == [0, 1, 2, 4]


def test_pagefile_usage_combines_pages_and_discards_incomplete_counts(monkeypatch):
    import ctypes as ct

    monkeypatch.setattr(resource_counts, "mmap", Obj(PAGESIZE=4096))
    info = resource_counts._PageFileInfo

    def totals(*rows, success=True, peak=512):
        def enumerate_files(callback, context):
            for total, used in rows:
                if not callback(context, ct.pointer(info(cb=ct.sizeof(info), total=total, used=used, peak=peak)), None):
                    break
            return success
        return resource_counts._pagefile_totals(enumerate_files, lambda fn: fn)

    assert totals((128, 128), (384, 128)) == dict(pagefile_count=2, pagefile_allocated_mb=2,
                                                 pagefile_used_mb=1, pagefile_used_percent=50)
    assert totals() == dict(pagefile_count=0, pagefile_allocated_mb=0, pagefile_used_mb=0)
    assert totals((256, 128))["pagefile_peak_used_mb"] == 2
    assert "pagefile_peak_used_mb" not in totals((256, 128), peak=64)
    assert totals((128, 128), success=False) == {}
    assert totals((128, 128), (128, 129)) == {}


def test_snapshot_closes_handles_and_preserves_unmeasured_pids(monkeypatch):
    monkeypatch.setattr(memory, "os", Obj(name="nt"))
    monkeypatch.setitem(sys.modules, "pywintypes", Obj(error=OSError))
    monkeypatch.setattr(memory, "cad_processes", lambda: {42: "sldworks.exe", 43: "sldworks.exe", 45: "xtop.exe"})
    closed = []

    def handle(pid):
        def sample():
            if pid == 43:
                raise OSError
            return 9012
        return Obj(sample=sample, exited=lambda ms: False, peak=9900, close=lambda: closed.append(pid))

    monkeypatch.setattr(memory, "ProcessMemory", handle)
    assert memory.solidworks_snapshot() == dict(status="multiple", processes=[
        dict(pid=42, committed_mb=9012, peak_committed_mb=9900), dict(pid=43, committed_mb=None)])
    assert closed == [42, 43]


@pytest.mark.parametrize("failure", [False, True])
def test_close_drops_document_wrappers_even_if_executor_survives(tmp_path, failure):
    import weakref
    from cadmcp.adapters.solidworks.executor import SwExecutor

    class Wrapper:
        def GetTitle(self):
            return "test.SLDDRW"

    ex = object.__new__(SwExecutor)
    ex.saved_path = tmp_path / "test.SLDDRW"
    ex.readback = {"verified": ["A1"]}
    ex.model = ex._preview_part = Wrapper()
    ex.views = {"top": Wrapper()}
    ex.features = {"hole": Wrapper()}
    ex.sketch_ctx = {"point": Wrapper()}
    wrappers = [weakref.ref(v) for v in (ex.model, ex.views["top"], ex.features["hole"], ex.sketch_ctx["point"])]

    def close(title):
        assert title == "test.SLDDRW"
        assert all(ref() is None for ref in wrappers)
        if failure:
            raise RuntimeError("native close failed")

    ex.sw = Obj(CloseDoc=close)
    if failure:
        with pytest.raises(RuntimeError, match="native close failed"):
            ex.op_close_document()
    else:
        ex.op_close_document()
    assert ex.model is None and ex.saved_path.name == "test.SLDDRW"
    assert ex.readback == {"verified": ["A1"]}


def test_close_rejects_empty_title():
    from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor

    ex = object.__new__(SwExecutor)
    ex.model = Obj(GetTitle=lambda: "")
    ex.sw = Obj(CloseDoc=lambda _: pytest.fail("must not close the active document"))
    with pytest.raises(OpFailed, match="unidentified"):
        ex.op_close_document()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows COM object lifetime")
def test_com_interfaces_return_to_baseline_before_reopen(monkeypatch):
    import gc
    from cadmcp.adapters.solidworks.executor import SwExecutor

    # The fake SW suite may already have installed its constants-only stub.
    if getattr(sys.modules.get("pythoncom"), "_fake", False):
        monkeypatch.delitem(sys.modules, "pythoncom")
    pythoncom = pytest.importorskip("pythoncom")
    gc.collect()
    ex = object.__new__(SwExecutor)
    ex.sw = Obj(CloseDoc=lambda _: None)
    for _ in range(3):
        count = pythoncom._GetInterfaceCount()
        ex.model = Obj(GetTitle=lambda: "sample", native=pythoncom.CreateBindCtx(0))
        ex.views = {i: pythoncom.CreateBindCtx(0) for i in range(1000)}
        ex.features = {i: pythoncom.CreateBindCtx(0) for i in range(1000)}
        ex.sketch_ctx = {"point": pythoncom.CreateBindCtx(0)}
        assert pythoncom._GetInterfaceCount() == count + 2002
        ex.op_close_document()
        assert pythoncom._GetInterfaceCount() == count


@pytest.mark.parametrize("interrupted", [False, True])
def test_borrowed_document_scope_releases_without_closing(tmp_path, interrupted):
    from contextlib import nullcontext

    ad = _desktop()
    path = tmp_path / "borrowed.SLDPRT"
    doc = Obj(GetPathName=lambda: str(path))
    ex = Obj(model=doc, features={"hole": object()}, op_open_document=lambda *a, **kw: None,
             op_close_document=lambda: pytest.fail("borrowed document must stay open"))
    ad._executor = lambda: ex
    dirs = []
    ad.sw = Obj(GetOpenDocumentByName=lambda _: doc, GetCurrentWorkingDirectory=lambda: "previous",
                SetCurrentWorkingDirectory=lambda value: dirs.append(value) or True)
    with pytest.raises(CadError, match="interrupted") if interrupted else nullcontext():
        with ad._native_document(path, close_after=True) as borrowed:
            assert borrowed.model is doc
            if interrupted:
                raise RuntimeError("interrupted")
    assert ex.model is None and not ex.features
    assert dirs[-1] == "previous"


def test_unload_drops_enumerated_documents_before_close(tmp_path):
    import weakref

    ad = _desktop()
    path = tmp_path / "one.SLDDRW"
    refs = []
    closed = []

    class Document:
        def GetTitle(self):
            return path.name

        def GetPathName(self):
            return str(path)

    def documents():
        if closed:
            return []
        doc = Document()
        refs.append(weakref.ref(doc))
        return [doc]

    def close(title):
        assert refs and refs[0]() is None
        closed.append(title)

    ad.sw = Obj(GetDocuments=documents, CloseDoc=close)
    ad.unload_generated([path])
    assert closed == [path.name]


def test_optional_resources_close_query_handle_on_error(monkeypatch):
    from cadmcp.adapters.solidworks import resource_counts

    closed = []
    monkeypatch.setattr(resource_counts, "os", Obj(name="nt"))
    monkeypatch.setitem(sys.modules, "pywintypes", Obj(error=OSError))
    monkeypatch.setitem(sys.modules, "win32con", Obj(PROCESS_QUERY_INFORMATION=1024))
    monkeypatch.setitem(sys.modules, "win32api", Obj(OpenProcess=lambda *args: Obj(Close=lambda: closed.append(1))))

    def fail(*args):
        raise RuntimeError("sampling failed")

    monkeypatch.setattr(resource_counts, "resource_sample", fail)
    with pytest.raises(RuntimeError, match="sampling failed"):
        resource_counts.host_resources(42)
    assert closed == [1]


def test_project_and_standalone_report_separate_handle_trends(monkeypatch):
    ad = _desktop()
    client = dict(client_mb=20, system_commit_mb=12000, client_handles=80,
                  kernel_paged_mb=900, kernel_nonpaged_mb=450, system_handles=50000)
    monkeypatch.setattr(memory, "client_memory_snapshot", lambda: dict(client))
    ad._project_sampler = Obj(host_resources=lambda: dict(solidworks_handles=730, solidworks_gdi=20))
    assert ad.project_client_memory() == dict(client, solidworks_handles=730, solidworks_gdi=20)
    tracker = memory.StandaloneMemory()
    for i in range(5):
        client["client_handles"] += 1
        tracker.unloaded(256)
        tracker.record_host(42, 6000, 0, resources=dict(solidworks_handles=730, solidworks_gdi=20+i))
    trend = tracker.summary["unload_trend"]
    assert trend["rising"] == ["client_handles", "solidworks_gdi"]
    assert trend["metrics"]["kernel_paged_mb"]["delta"] == 0
    tracker.unloaded(256)
    tracker.record_host(42, 6000, 0)
    assert "solidworks_gdi" not in tracker.summary["unload_trend"]["metrics"]
    assert tracker.summary["latest"]["client_handles"] == 85


def test_capacity_reports_resident_memory_separately_from_commit(monkeypatch):
    mib = memory.MIB
    monkeypatch.setattr(memory, "os", Obj(name="nt", getpid=lambda: 123))
    monkeypatch.setitem(sys.modules, "pythoncom", Obj())
    monkeypatch.setitem(sys.modules, "win32api", Obj(
        GetCurrentProcess=lambda: 1,
        GlobalMemoryStatusEx=lambda: dict(TotalPhys=32000*mib, AvailPhys=9000*mib,
                                          TotalPageFile=48000*mib, AvailPageFile=3500*mib)))
    monkeypatch.setitem(sys.modules, "win32process", Obj(
        GetProcessMemoryInfo=lambda handle: dict(PagefileUsage=10000*mib, WorkingSetSize=1400*mib)))
    monkeypatch.setattr(memory, "resource_sample", lambda *args: {})
    sample = memory.client_memory_snapshot()
    assert sample["client_mb"] == 10000 and sample["client_working_set_mb"] == 1400
    assert sample["system_ram_used_mb"] == 23000 and sample["ram_used_percent"] == 71.9
    assert sample["system_commit_mb"] == 44500
    assert sample["commit_used_percent"] == 92.7 and sample["system_commit_remaining_mb"] == 3500
    assert memory.available_memory_mb() == dict(available_ram_mb=9000, available_commit_mb=3500)

    # The system has more headroom than the client's job. Never borrow it for admission.
    monkeypatch.setattr(memory, "resource_sample", lambda *args: dict(
        system_commit_mb=52000, commit_limit_mb=60000, system_commit_peak_mb=57000))
    sample = memory.client_memory_snapshot()
    assert sample["commit_used_percent"] == 86.7 and sample["system_commit_remaining_mb"] == 8000
    assert sample["system_commit_peak_mb"] == 57000
    assert memory.available_memory_mb()["available_commit_mb"] == 3500


def _failure(code):
    error = RuntimeError("simulated COM failure")
    error.hresult = code
    return error


def _clock(monkeypatch):
    clock = Obj(now=0.)

    def advance(seconds):
        clock.now += seconds

    monkeypatch.setattr(parallel, "time", Obj(monotonic=lambda: clock.now, sleep=advance))
    monkeypatch.setattr(parallel, "cad_processes", lambda: {42: "sldworks.exe"})
    return clock


@pytest.mark.parametrize("code", [0x80010001, -2147417846, 0x800401E3, -2147221021, 0x80010108])
def test_transient_registration_is_retried_for_same_pid(monkeypatch, code):
    clock = _clock(monkeypatch)
    seen = []
    obj = object()

    def find(pid):
        seen.append(pid)
        if len(seen) < 3:
            raise _failure(code)
        return obj

    monkeypatch.setattr(parallel, "_find_instance", find)
    assert parallel._wait_for_desktop(42) is obj
    assert seen == [42]*3 and clock.now == .5


@pytest.mark.parametrize("code", [0x80070005, 0x80004005, 0x80010108, 0x800401E3])
def test_ready_probe_does_not_mask_permanent_or_lost_proxy(monkeypatch, code):
    clock = _clock(monkeypatch)

    def fail():
        raise _failure(code)

    with pytest.raises(RuntimeError) as err:
        parallel._read_desktop(42, "desktop_identity", fail)
    assert clock.now == 0 and err.value.hresult == code


def test_registration_before_api_ready_never_relaunches(monkeypatch, tmp_path):
    clock = _clock(monkeypatch)
    # The simulated launch must reach ROT registration even on a locked test host.
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda pid: "unlocked")
    launches = []
    process = Obj(pid=42, poll=lambda: None)
    monkeypatch.setitem(sys.modules, "pythoncom", Obj(PumpWaitingMessages=lambda: None))
    monkeypatch.setattr(parallel, "subprocess", Obj(Popen=lambda *a, **k: launches.append(a) or process))
    monkeypatch.setattr(parallel, "cad_processes", lambda: {42: "sldworks.exe"} if launches else {})
    monkeypatch.setattr(memory, "cad_processes", parallel.cad_processes)
    monkeypatch.setattr(parallel, "_desktop_executable", lambda _: tmp_path / "sldworks.exe")
    monkeypatch.setattr(adapter, "_api_library", lambda _: None)
    monkeypatch.setattr(adapter, "_bind_interface", lambda lib, name, raw: raw)
    monkeypatch.setattr(adapter, "_connect_application", lambda _: pytest.fail("COM activation"))

    def revision():
        if clock.now < 1:
            raise _failure(0x8001010A)
        return "32.5.0"

    app = Obj(RevisionNumber=revision, GetProcessID=lambda: 42, Visible=False)
    monkeypatch.setattr(parallel, "_find_instance", lambda _: app if clock.now else None)
    ad = _desktop()
    ad.visible = True
    ad._connect()
    assert app.Visible and len(launches) == 1 and clock.now == 1 and ad.sw._app is app
    assert ad.info()["desktop_binding"]["route"] == "launched_pid_rot"


def test_saved_busy_then_ready_or_disconnected(monkeypatch, stable_process):
    clock = _clock(monkeypatch)
    ad = _desktop()
    ad._project_pid = 42
    host = dict(pid=42, revision="32.5.0", started="old")
    calls = []
    monkeypatch.setattr(ad, "_attach_project_host", calls.append)

    def probe():
        if clock.now in (0, .5):
            raise _failure(0x80010001)
        if clock.now > .5:
            raise _failure(0x80010108)
        return 42

    ad.sw = Obj(_app=Obj(GetProcessID=probe))
    assert ad.reconnect_after_save(host) is None and not calls
    clock.now = .5
    assert ad.reconnect_after_save(host) == 0x80010108 and calls == [host]


def test_busy_recovery_identity_rechecks_idle(monkeypatch):
    clock = _clock(monkeypatch)
    ad = _desktop()
    host = dict(pid=42, revision="32.5.0", started="original")
    monkeypatch.setattr(memory, "cad_processes", parallel.cad_processes)
    monkeypatch.setattr(parallel, "_find_instance", lambda _: object())
    monkeypatch.setattr(adapter, "_api_library", lambda _: None)
    monkeypatch.setattr(adapter, "_bind_interface", lambda lib, name, raw: raw)

    def identity(app, require_idle):
        assert require_idle
        if clock.now < .5:
            raise _failure(0x8001010A)
        return host.copy()

    monkeypatch.setattr(ad, "_host_identity", identity)
    ad._attach_project_host(host)
    assert ad.revision == host["revision"] and clock.now == .5
    assert ad.info()["desktop_binding"] == dict(pid=42, route="pid_rot", recovery=True)


def test_busy_probe_aborts_if_process_changed(monkeypatch):
    _clock(monkeypatch)
    monkeypatch.setattr(parallel, "cad_processes", lambda: {42: "sldworks.exe", 43: "sldworks.exe"})
    calls = []

    def probe():
        calls.append(1)
        raise _failure(0x8001010A)

    with pytest.raises(CadError, match="changed"):
        parallel._read_desktop(42, "saved_probe", probe)
    assert len(calls) == 1


@pytest.mark.parametrize("fault", ["none", "wrong_pid", "wrong_version", "second_before", "second_after",
                                   "missing", "access_denied"])
@pytest.mark.parametrize("direct", [True, False])
def test_existing_class_registration_is_read_only_and_must_match(monkeypatch, stable_process, fault, direct):
    ad = _desktop()
    ad.visible = True
    original = ad.sw = object()
    calls = []
    one = {42: "sldworks.exe"}
    two = {**one, 43: "sldworks.exe"}
    clsid = "{afbec3b2-b1a6-4908-b608-d97d2aab5498}"
    app = Obj(GetProcessID=lambda: 43 if fault == "wrong_pid" else 42,
              RevisionNumber=lambda: "33.0" if fault == "wrong_version" else "32.5.0", Visible=False)

    def active(key):
        assert key == clsid
        calls.append(key)
        if fault in ("missing", "access_denied"):
            raise _failure(0x800401E3 if fault == "missing" else 0x80070005)
        return Obj(QueryInterface=lambda iid: app if iid == "dispatch" else pytest.fail())

    samples = iter([one, two if fault == "second_after" else one])
    monkeypatch.setattr(memory, "cad_processes", lambda: next(samples))
    monkeypatch.setattr(parallel, "cad_processes", lambda: two if fault == "second_before" else one)
    monkeypatch.setattr(parallel, "_find_instance", lambda _: None)
    monkeypatch.setattr(parallel, "time", Obj(monotonic=iter([0, 6, 7]).__next__))
    monkeypatch.setattr(parallel, "_machine_value", lambda key: clsid if key == "SldWorks.Application.32\\CLSID"
                        else pytest.fail("unexpected registration"))
    def get_object(key):
        assert key == ("!", "SolidWorks_PID_42")
        if not direct:
            raise _failure(-2147221021)
        return active(clsid)

    rot = Obj(GetObject=get_object, EnumRunning=lambda: Obj(Next=lambda n: []))
    monkeypatch.setattr(parallel, "_token_context", lambda pid: (1, "medium"))
    monkeypatch.setitem(sys.modules, "pythoncom", Obj(
        GetActiveObject=active, IID_IDispatch="dispatch", GetRunningObjectTable=lambda: rot,
        CreateItemMoniker=lambda sep, name: (sep, name)))
    monkeypatch.setattr(adapter, "_api_library", lambda _: None)
    monkeypatch.setattr(adapter, "_bind_interface", lambda lib, name, raw: raw._oleobj_)
    monkeypatch.setattr(adapter, "_connect_application", lambda _: pytest.fail("activation"))
    monkeypatch.setattr(parallel, "_new_server", lambda *a, **k: pytest.fail("launch"))
    if fault == "none":
        ad._connect()
        assert ad.sw._app is app
        assert ad.info()["desktop_binding"] == dict(pid=42, route="direct_pid_rot" if direct else "active_clsid", recovery=False)
    else:
        with pytest.raises(CadError) as caught:
            ad._connect()
        assert ad.sw is original
        if fault in ("missing", "access_denied"):
            assert caught.value.details["stage"] == "rot_lookup"
            details = caught.value.details
            assert details["rot_visibility"] == "empty"
            if direct and fault == "access_denied":
                assert details["pid_object_hresult"] == 0x80070005
                assert "active_object_hresult" not in details
            else:
                assert details["active_object_hresult"] == (0x800401E3 if fault == "missing" else 0x80070005)
            if direct and fault == "missing":
                assert calls == [clsid, clsid]
                return
    assert not app.Visible and calls == ([] if fault == "second_before" else [clsid])


def test_class_registration_cannot_replace_original_host(monkeypatch):
    ad = _desktop()
    original = ad.sw = object()
    host = dict(pid=42, revision="32.5.0", started="original")
    monkeypatch.setattr(memory, "cad_processes", lambda: {42: "sldworks.exe"})
    monkeypatch.setattr(parallel, "cad_processes", memory.cad_processes)
    monkeypatch.setattr(parallel, "_find_instance", lambda _: None)
    monkeypatch.setattr(parallel, "time", Obj(monotonic=iter([0, 6, 7]).__next__))
    monkeypatch.setattr(parallel, "_machine_clsid", lambda _: "mock")
    monkeypatch.setitem(sys.modules, "pythoncom", Obj(
        GetActiveObject=lambda _: Obj(QueryInterface=lambda _: object()), IID_IDispatch="dispatch"))
    monkeypatch.setattr(adapter, "_api_library", lambda _: None)
    monkeypatch.setattr(adapter, "_bind_interface", lambda lib, name, raw: raw._oleobj_)
    monkeypatch.setattr(ad, "_host_identity", lambda app, require_idle: dict(host, started="changed"))
    with pytest.raises(CadError, match="identity changed"):
        ad._attach_project_host(host)
    assert ad.sw is original


def test_lost_recovery_identity_preserves_boundary_without_retrying_stale_object(monkeypatch):
    clock = _clock(monkeypatch)

    def stale():
        raise _failure(0x80010108)

    with pytest.raises(CadError) as error:
        parallel._read_desktop(42, "recovery_identity", stale)
    assert error.value.details == dict(pid=42, attempts=1, stage="recovery_identity", hresult=0x80010108)
    assert clock.now == 0


@pytest.mark.parametrize("case", ["ready", "reused", "lost_twice", "second", "denied", "changed_after"])
def test_initial_stale_proxy_reacquired_only_for_same_process(monkeypatch, case):
    ad = _desktop()
    previous = ad.sw = object()
    lookups = []
    starts = []
    app = Obj(GetProcessID=lambda: 42, RevisionNumber=lambda: "32.5.0", Visible=False)

    def started(pid):
        assert pid == 42
        starts.append(pid)
        changed = (case == "reused" and len(starts) > 1) or (case == "changed_after" and len(starts) == 3)
        return "replacement" if changed else "original"

    def fail():
        raise _failure(0x80070005 if case == "denied" else 0x80010108)

    def find(pid):
        lookups.append(pid)
        if len(lookups) == 1 or case == "lost_twice":
            return Obj(RevisionNumber=fail, GetProcessID=lambda: 42)
        return app

    monkeypatch.setattr(adapter, "_desktop_started", started)
    monkeypatch.setattr(parallel, "_registration_wait", lambda pid: 5.)
    monkeypatch.setattr(memory, "cad_processes", lambda: {42: "sldworks.exe", 43: "sldworks.exe"}
                        if case == "second" and lookups else {42: "sldworks.exe"})
    monkeypatch.setattr(adapter, "_api_library", lambda _: None)
    monkeypatch.setattr(adapter, "_bind_interface", lambda lib, name, raw: raw)
    monkeypatch.setattr(parallel, "_find_instance", find)
    monkeypatch.setattr(adapter, "_connect_application", lambda _: pytest.fail("activation"))
    monkeypatch.setattr(parallel, "_new_server", lambda *a, **k: pytest.fail("launch"))
    if case == "ready":
        ad._connect()
        assert ad.sw._app is app
    else:
        with pytest.raises(CadError) as caught:
            ad._connect()
        assert ad.sw is previous
        if case == "denied":
            assert caught.value.details["hresult"] == 0x80070005
            assert "cannot attach" in caught.value.message
        if case == "lost_twice":
            assert caught.value.details == dict(pid=42, stage="desktop_identity", hresult=0x80010108, attempts=2)
    assert lookups == [42]*(1 if case in ("reused", "second", "denied") else 2)
    assert not app.Visible


def test_saved_probe_stops_on_reused_pid_even_if_com_answers(monkeypatch):
    ad = _desktop()
    ad._project_pid = 42
    ad.sw = Obj(_app=Obj(GetProcessID=lambda: 42))
    monkeypatch.setattr(adapter, "_desktop_started", lambda _: "replacement")
    monkeypatch.setattr(ad, "_attach_project_host", lambda _: pytest.fail("rebound"))
    with pytest.raises(CadError, match="host changed"):
        ad.reconnect_after_save(dict(pid=42, started="original", revision="32.5.0"))


@pytest.mark.parametrize("fault", ["none", "denied", "exited"])
def test_process_identity_releases_handle_after_query(monkeypatch, fault):
    events = []
    handle = Obj(Close=lambda: events.append("closed"))

    def open_process(flags, inherit, pid):
        assert (flags, inherit, pid) == (4096, False, 42)
        if fault == "denied":
            raise PermissionError()
        return handle

    def times(h):
        assert h is handle
        if fault == "exited":
            raise OSError()
        return {"CreationTime": Obj(isoformat=lambda: "original")}

    monkeypatch.setitem(sys.modules, "win32api", Obj(OpenProcess=open_process))
    monkeypatch.setitem(sys.modules, "win32con", Obj(PROCESS_QUERY_LIMITED_INFORMATION=4096))
    monkeypatch.setitem(sys.modules, "win32process", Obj(GetProcessTimes=times))
    if fault == "none":
        assert adapter._desktop_started(42) == "original"
    else:
        with pytest.raises(CadError) as caught:
            adapter._desktop_started(42)
        assert caught.value.details["stage"] == "process_identity"
    assert events == ([] if fault == "denied" else ["closed"])


@pytest.mark.parametrize("client,desktop,code,hint", [
    (1, 2, 0x800401E3, "不同的 Windows 会话"),
    (1, 1, -2147024891, "被拒绝"),
    (1, 1, 0x800401E3, "版本活动对象"),
    (1, None, 0x80070005, "被拒绝"),
])
def test_registration_diagnostic_preserves_original_failure(monkeypatch, client, desktop, code, hint):
    import os

    def session(pid):
        if pid == os.getpid():
            return client
        if desktop is None:
            raise OSError()
        return desktop

    monkeypatch.setattr(parallel, "_token_context", lambda pid: (1, "medium"))
    monkeypatch.setitem(sys.modules, "pythoncom", Obj())
    monkeypatch.setitem(sys.modules, "win32ts", Obj(ProcessIdToSessionId=session))
    error = CadError("TARGET_BUSY", "missing", details=dict(stage="rot_lookup", active_object_hresult=code))
    parallel._registration_diagnostic(os.getpid()+1, error)
    result = error.to_dict()["error"]
    assert result["details"]["session_check"] == ("unknown" if desktop is None else
                                                  "same" if desktop == client else "different")
    assert result["details"]["active_object_hresult"] == code
    assert result["details"]["stage"] == "rot_lookup"
    assert hint in result["hint"]


@pytest.mark.parametrize("other,entries,expected", [
    ((1, "medium"), [], "运行对象表为空"),
    ((1, "medium"), [object()], "启动对话框"),
    ((2, "medium"), [], "登录身份不同"),
    ((1, "high"), [], "登录身份不同"),
])
def test_registration_visibility(monkeypatch, other, entries, expected):
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda pid: "unlocked")
    contexts = iter([(1, "medium"), other])
    monkeypatch.setattr(parallel, "_token_context", lambda pid: next(contexts))
    monkeypatch.setitem(sys.modules, "win32ts", Obj(ProcessIdToSessionId=lambda pid: 1))
    rot = Obj(EnumRunning=lambda: Obj(Next=lambda n: entries[:n]))
    monkeypatch.setitem(sys.modules, "pythoncom", Obj(GetRunningObjectTable=lambda: rot))
    error = CadError("TARGET_BUSY", "missing", details=dict(active_object_hresult=-2147221021))
    parallel._registration_diagnostic(42, error)
    assert expected in error.hint
    assert error.details["rot_visibility"] == ("nonempty" if entries else "empty")
    assert error.details["logon_check"] == ("same" if other[0] == 1 else "different")
    assert error.details["integrity_check"] == ("same" if other[1] == "medium" else "different")


def test_failed_token_probe_releases_both_handles(monkeypatch):
    closed = []
    process = Obj(Close=lambda: closed.append("process"))
    token = Obj(Close=lambda: closed.append("token"))

    def denied(*args):
        raise PermissionError()

    monkeypatch.setitem(sys.modules, "win32api", Obj(OpenProcess=lambda *args: process))
    monkeypatch.setitem(sys.modules, "win32security", Obj(
        OpenProcessToken=lambda *args: token, TokenStatistics=10, GetTokenInformation=denied))
    with pytest.raises(PermissionError):
        parallel._token_context(42)
    assert closed == ["token", "process"]


@pytest.mark.parametrize("scenario,stage", [
    ("none", "not_running"), ("two", "multiple_instances"), ("missing", "rot_lookup"),
    ("wrong_pid", "identity_mismatch"), ("wrong_version", "identity_mismatch"),
    ("replaced", "process_changed"), ("changed_late", "process_changed"),
    ("ready", "connected"), ("busy", "connected"), ("unsupported", "unsupported_version"),
])
def test_doctor_existing_only(monkeypatch, capsys, scenario, stage):
    import json
    from cadmcp.cli import main

    def forbidden(*args, **kwargs):
        pytest.fail("must not initialize a service or activate SW")

    monkeypatch.setattr(CadService, "from_config", forbidden)
    monkeypatch.setattr(adapter, "_connect_application", forbidden)
    monkeypatch.setattr(parallel, "_new_server", forbidden)
    processes = {42: "sldworks.exe"}
    if scenario == "none":
        processes.clear()
    elif scenario == "two":
        processes[43] = "sldworks.exe"
    monkeypatch.setattr(parallel, "cad_processes", lambda: processes)
    starts = iter(["original", "new" if scenario == "replaced" else "original",
                   "new" if scenario == "changed_late" else "original"])
    monkeypatch.setattr(adapter, "_desktop_started", lambda pid: next(starts))
    calls = []

    def lookup(pid, progid):
        calls.append((pid, progid))
        if scenario == "missing":
            raise CadError("TARGET_BUSY", "no ROT", details=dict(stage="rot_lookup", rot_visibility="empty"))
        return object(), "pid_rot"

    def count():
        if stage == "identity_mismatch" or scenario == "replaced":
            pytest.fail("unverified desktop queried")
        return 2

    app = Obj(GetProcessID=lambda: 43 if scenario == "wrong_pid" else 42,
              RevisionNumber=lambda: "33.0" if scenario == "wrong_version" else "32.5",
              GetDocumentCount=count, CommandInProgress=scenario == "busy")
    monkeypatch.setattr(parallel, "_existing_desktop", lookup)
    monkeypatch.setattr(parallel, "_api_library", lambda version: object())
    monkeypatch.setattr(parallel, "_bind_interface", lambda *args: app)
    rc = main(["doctor", "--sw-existing", "2099" if scenario == "unsupported" else "2024"])
    report = json.loads(capsys.readouterr().out)
    assert report["stage"] == stage
    assert report["ok"] == (rc == 0) == (stage == "connected")
    assert calls == ([] if scenario in ("none", "two", "unsupported") else [(42, "SldWorks.Application.32")])
    if stage == "connected":
        assert report["documents"] == 2 and report["command_in_progress"] == (scenario == "busy")
    else:
        assert "documents" not in report
    if scenario == "missing":
        assert report["error"]["details"]["rot_visibility"] == "empty"


@pytest.mark.parametrize("flags,session,size,level,expected", [
    (0, 1, 232, 1, "locked"), (1, 1, 232, 1, "unlocked"), (0xffffffff, 1, 232, 1, "unknown"),
    (0, 2, 232, 1, "unknown"), (0, 1, 12, 1, "unknown"), (0, 1, 232, 2, "unknown"),
])
def test_wts_lock_query_frees_result(flags, session, size, level, expected):
    import ctypes as c

    data = (c.c_uint32 * 5)(level, 0, session, 0, flags)
    freed = []

    def query(server, sid, kind, pointer, count):
        assert server is None and sid == 1 and kind == 25
        c.cast(pointer, c.POINTER(c.c_void_p))[0] = c.addressof(data)
        c.cast(count, c.POINTER(c.c_uint32))[0] = size
        return True

    wts = Obj(WTSQuerySessionInformationW=query, WTSFreeMemory=lambda buf: freed.append(buf.value))
    assert parallel._query_lock_state(wts, 1) == expected
    assert freed == [c.addressof(data)]


def test_locked_desktop_stops_new_visible_launch(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "pythoncom", Obj())
    monkeypatch.setattr(parallel, "cad_processes", lambda: {})
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda pid: "locked")
    monkeypatch.setattr(parallel, "subprocess", Obj(Popen=lambda *a, **kw: pytest.fail("launched")))
    with pytest.raises(CadError) as caught:
        parallel._new_server(tmp_path / "SLDWORKS.exe", 120, single=True)
    assert caught.value.details["stage"] == "desktop_locked"


def test_locked_session_reports_actionable_rot_failure(monkeypatch, stable_process):
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda pid: "locked")
    monkeypatch.setattr(parallel, "_token_context", lambda pid: (1, "medium"))
    monkeypatch.setitem(sys.modules, "pythoncom", Obj())
    error = CadError("TARGET_BUSY", "missing", details=dict(stage="rot_lookup", active_object_hresult=-2147221021))
    parallel._registration_diagnostic(42, error)
    assert error.details["desktop_lock"] == "locked"
    assert error.details["session_check"] == "same"
    assert "解锁" in error.hint


def test_stale_factory_template_only(tmp_path, monkeypatch):
    from cadmcp.adapters.solidworks.executor import _installed_template, drawing_template

    monkeypatch.setenv("ProgramData", str(tmp_path))
    folder = tmp_path / "SolidWorks" / "SOLIDWORKS 2024" / "templates"
    folder.mkdir(parents=True)
    for name, fallback in [("零件.prtdot", "gb_part.prtdot"), ("工程图.drwdot", "gb_a3.drwdot")]:
        default = str(folder / name)
        assert _installed_template(default, fallback) == default
        (folder / fallback).touch()
        assert _installed_template(default, fallback) == str(folder / fallback)
        assert drawing_template(None, None, {"drawing_A3": default}, "A3", "A3") == default
        (folder / name).touch()
        assert _installed_template(default, fallback) == default


@pytest.mark.parametrize("sheet", ["A0", "A1", "A2", "A3"])
def test_drawing_template_recovers_matching_landscape_only(tmp_path, monkeypatch, sheet):
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks.executor import drawing_template

    monkeypatch.setenv("ProgramData", str(tmp_path))
    folder = tmp_path / "SolidWorks" / "SOLIDWORKS 2024" / "templates"
    folder.mkdir(parents=True)
    missing = folder / "工程图.drwdot"
    gb = folder / f"gb_{sheet.lower()}.drwdot"
    gb.touch()
    sw = SimpleNamespace(GetUserPreferenceStringValue=lambda _: str(missing))
    api = SimpleNamespace(swDefaultTemplateDrawing=123)
    assert drawing_template(sw, api, {}, sheet, sheet+"_landscape") == str(gb)
    assert drawing_template(sw, api, {}, sheet, sheet+"_portrait") == str(missing)
    assert drawing_template(sw, api, {"drawing_"+sheet: "custom"}, sheet, sheet) == "custom"
    missing.touch()
    assert drawing_template(sw, api, {}, sheet, sheet) == str(missing)


def test_blank_assembly_template_only_uses_current_release(tmp_path, monkeypatch):
    from cadmcp.adapters.solidworks.executor import _installed_template

    monkeypatch.setenv("ProgramData", str(tmp_path))
    template = tmp_path / "SolidWorks" / "SOLIDWORKS 2024" / "templates" / "gb_assembly.asmdot"
    template.parent.mkdir(parents=True)
    template.touch()
    assert _installed_template("", template.name, revision="32.5.0") == str(template)
    for revision in ("33.0", "invalid", None):
        assert not _installed_template("", template.name, revision=revision)
    assert _installed_template("custom.asmdot", template.name, revision="32.5.0") == "custom.asmdot"


@pytest.mark.parametrize("before,after", [
    ("unlocked", "locked"), ("locked", "unlocked"), ("unlocked", "unlocked"), ("locked", None),
])
def test_probe_reports_latest_lock_on_registration_timeout(monkeypatch, stable_process, before, after):
    monkeypatch.setattr(parallel, "cad_processes", lambda: {42: "sldworks.exe"})
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda pid: before)

    def timeout(pid, progid):
        details = dict(stage="rot_lookup")
        if after is not None:
            details["desktop_lock"] = after
        raise CadError("TARGET_BUSY", "no ROT", details=details)

    monkeypatch.setattr(parallel, "_existing_desktop", timeout)
    report = parallel.probe_existing("2024")
    assert report["stage"] == "rot_lookup" and not report["ok"]
    assert report["desktop_lock"] == (after or before)
    if after and before != after:
        assert report["desktop_lock_at_start"] == before
    else:
        assert "desktop_lock_at_start" not in report


@pytest.mark.parametrize("fault", ["identity", "state", "twice", "changed", "wrong_pid", "access"])
def test_probe_reacquires_lost_proxy_only_once_for_same_desktop(monkeypatch, fault):
    calls = []
    starts = iter(["original", "changed" if fault == "changed" else "original", "original", "original", "original"])
    monkeypatch.setattr(adapter, "_desktop_started", lambda pid: next(starts))
    monkeypatch.setattr(parallel, "cad_processes", lambda: {42: "sldworks.exe"})
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda pid: "unlocked")
    monkeypatch.setattr(parallel, "_api_library", lambda version: None)
    monkeypatch.setattr(parallel, "_bind_interface", lambda lib, kind, obj: obj)

    def fail():
        error = RuntimeError()
        error.hresult = 0x80070005 if fault == "access" else 0x80010108
        raise error

    def lookup(pid, progid):
        calls.append(pid)
        first = len(calls) == 1
        app = Obj(GetProcessID=lambda: 42, RevisionNumber=lambda: "32.5.0",
                  GetDocumentCount=lambda: 0, CommandInProgress=False)
        if first and fault == "state":
            app.GetDocumentCount = fail
        elif first or fault == "twice":
            app.GetProcessID = fail
        elif fault == "wrong_pid":
            app.GetProcessID = lambda: 43
            app.GetDocumentCount = lambda: pytest.fail("wrong instance queried")
        return app, "pid_rot"

    monkeypatch.setattr(parallel, "_existing_desktop", lookup)
    report = parallel.probe_existing("2024")
    assert calls == ([42] if fault in {"changed", "access"} else [42, 42])
    assert report["ok"] == (fault in {"identity", "state"})
    if report["ok"]:
        assert report["rebind_attempted"] and report["documents"] == 0
        assert report["disconnect_stage"] == "desktop_" + fault
    elif fault == "changed":
        assert report["stage"] == "process_changed"
    elif fault == "wrong_pid":
        assert report["stage"] == "identity_mismatch"


@pytest.mark.parametrize("case", ["ready", "twice", "reused", "second", "busy", "denied"])
def test_recovery_discards_stale_registration_before_installing_host(monkeypatch, case):
    ad = _desktop()
    previous = ad.sw = object()
    host = dict(pid=42, revision="32.5.0", started="original")
    proxies = []
    monkeypatch.setattr(memory, "cad_processes", lambda: {42: "sldworks.exe", 43: "sldworks.exe"}
                        if case == "second" and proxies else {42: "sldworks.exe"})
    monkeypatch.setattr(adapter, "_desktop_started", lambda pid: "new" if case == "reused" else "original")
    monkeypatch.setattr(adapter, "_api_library", lambda _: None)
    monkeypatch.setattr(adapter, "_bind_interface", lambda lib, name, raw: raw)

    def lookup(pid, progid):
        def process_id():
            if stale:
                raise _failure(0x80070005 if case == "denied" else 0x80010108)
            return pid

        stale = not proxies or case == "twice"
        proxies.append(Obj(GetProcessID=process_id, RevisionNumber=lambda: "32.5.0",
                           GetDocumentCount=lambda: int(case == "busy"), CommandInProgress=False))
        return proxies[-1], "pid_rot"

    monkeypatch.setattr(parallel, "_existing_desktop", lookup)
    if case == "ready":
        ad._attach_project_host(host)
        assert ad.sw._app is proxies[1]
    else:
        with pytest.raises(RuntimeError if case == "denied" else CadError):
            ad._attach_project_host(host)
        assert ad.sw is previous
    assert len(proxies) == (1 if case in {"denied", "reused", "second"} else 2)


@pytest.mark.parametrize("case", ["idle", "disconnect", "busy", "doc", "changed", "second", "recovered",
                                  "pinned", "no_cleanup", "timeout", "late_document",
                                  "no_authorization", "missing_release", "changed_client", "sw_released", "late_release",
                                  "late_ram", "late_commit", "final_release", "final_document", "missing_ram"])
def test_authorized_idle_exit_only_after_failed_cleanup(monkeypatch, case):
    ad = _desktop()
    ad.memory_hard_limit_mb = 0
    ad._project_pid = 42 if case == "pinned" else None
    host = dict(pid=42, started="old", revision="32.5.0")
    cleanup = {stage: dict(client_pid=80, solidworks_mb=16000)
               for stage in ("before", "after_release", "after_wait")}
    if case == "sw_released":
        cleanup["after_wait"]["solidworks_mb"] = 12000
    if case == "missing_release":
        del cleanup["after_release"]
    if case == "changed_client":
        cleanup["after_release"]["client_pid"] = 81
    pressure = dict(resource="memory", system_memory_sufficient=False, required_available_mb=7680,
                    pinned_cleanup={} if case == "no_cleanup" else dict(pid=42, **cleanup))
    events = []
    docs = iter([int(case == "doc"), 0, int(case == "late_document"), int(case == "final_document")])

    def exit_app():
        events.append("exit")
        if case == "disconnect":
            raise _failure(0x80010108)

    app = Obj(GetProcessID=lambda: 42, GetDocumentCount=lambda: next(docs), CommandInProgress=case == "busy",
              RevisionNumber=lambda: "32.5.0", ExitApp=exit_app)
    ad.sw = Obj(_app=app)
    monkeypatch.setattr(adapter, "_desktop_started", lambda pid: "new" if case == "changed" else "old")
    monkeypatch.setattr(memory, "cad_processes", lambda: {42: "sldworks.exe", 43: "sldworks.exe"}
                        if case == "second" else {42: "sldworks.exe"})
    low = dict(available_ram_mb=8000, available_commit_mb=7000)
    high = dict(available_ram_mb=8000, available_commit_mb=8000)
    if case == "late_ram":
        low = dict(available_ram_mb=7000, available_commit_mb=8000)
    if case == "missing_ram":
        del low["available_ram_mb"]
    readings = iter([high if case == "recovered" else low, high if case in {"late_ram", "late_commit"} else low, high])
    usage = iter([12000 if case == "late_release" else 16000, 16000, 12000 if case == "final_release" else 16000])
    monkeypatch.setattr(memory, "available_memory_mb", lambda: next(readings))
    monkeypatch.setattr(memory, "ProcessMemory", lambda pid: Obj(sample=lambda: next(usage),
                        exited=lambda ms: bool(ms and case != "timeout"), close=lambda: events.append("closed")))
    if case in {"sw_released", "late_release", "late_ram", "late_commit", "final_release"}:
        assert ad.exit_idle_after_pressure(host, pressure, authorized=True)["exited"] is False
        assert "exit" not in events
        return
    if case in {"idle", "disconnect", "recovered"}:
        assert ad.exit_idle_after_pressure(host, pressure, authorized=True)["exited"] == (case != "recovered")
    else:
        with pytest.raises(CadError):
            ad.exit_idle_after_pressure(host, pressure, **({} if case == "no_authorization" else {"authorized": True}))
    assert events.count("exit") == int(case in {"idle", "disconnect", "timeout"})
    assert (ad.sw is None) == (case in {"idle", "disconnect"})
    if events:
        assert events[-1] == "closed"


def test_factory_drawing_template_matches_the_planned_sheet(tmp_path, monkeypatch):
    """默认模板是别的图幅的国标模板时换成同一套里对应的；纵向 A4 另套本机自带的纵向图框。"""
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks.executor import drawing_template, stock_sheet_format

    monkeypatch.setenv("ProgramData", str(tmp_path))
    release = tmp_path / "SolidWorks" / "SOLIDWORKS 2024"
    folder = release / "templates"
    folder.mkdir(parents=True)
    for name in ("gb_a3.drwdot", "gb_a4.drwdot"):
        (folder / name).touch()
    a3, a4 = str(folder / "gb_a3.drwdot"), str(folder / "gb_a4.drwdot")
    api = SimpleNamespace(swDefaultTemplateDrawing=1, swFileLocationsSheetFormat=2)

    def sw(default, formats=""):
        return SimpleNamespace(GetUserPreferenceStringValue=lambda key: default if key == 1 else formats,
                               RevisionNumber=lambda: "32.5.0")

    assert drawing_template(sw(a4), api, {}, "A3", "A3") == a3
    assert drawing_template(sw(a3), api, {}, "A4", "A4") == a4
    assert drawing_template(sw(""), api, {}, "A4", "A4") == a4
    assert drawing_template(sw("D:/公司/图框.drwdot"), api, {}, "A3", "A3") == "D:/公司/图框.drwdot"
    assert stock_sheet_format(sw(a4), api, {}, "A4", a4) is None
    for language in ("english", "chinese-simplified"):
        (release / "lang" / language / "sheetformat").mkdir(parents=True)
        (release / "lang" / language / "sheetformat" / "a4 - gb.slddrt").touch()
    found = stock_sheet_format(sw(a4), api, {}, "A4", a4)
    assert found == str(release / "lang" / "chinese-simplified" / "sheetformat" / "a4 - gb.slddrt")
    assert stock_sheet_format(sw(a4), api, {}, "A4_landscape", a4) is None
    assert stock_sheet_format(sw(a4), api, {"drawing_A4": a4}, "A4", a4) is None
    assert stock_sheet_format(sw(a4), api, {"sheet_format_A4": "mine"}, "A4", a4) == "mine"


def test_own_desktop_is_used_after_startup_completes(monkeypatch):
    import time
    from cadmcp.adapters.solidworks import adapter

    states = [False, RuntimeError("busy"), False, True]

    class App:
        @property
        def StartupProcessCompleted(self):
            value = states.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

    monkeypatch.setattr(time, "sleep", lambda _: None)
    adapter._wait_started(App())
    assert not states


def test_files_the_user_opened_meanwhile_stay_open(tmp_path):
    """建模期间用户自己打开的窗口不关；本程序打开的和随装配载入的照常关。"""
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter, _ApplicationDispatch

    api = SimpleNamespace(swDocPART=1, swDocASSEMBLY=2, swDocDRAWING=3)
    app = SimpleNamespace(OpenDoc6=lambda *a: None)
    sw = _ApplicationDispatch(app, None, api)
    old, ours, loaded, users = (tmp_path.resolve() / f"{n}.SLDPRT" for n in ("old", "ours", "loaded", "users"))
    sw.OpenDoc6(str(ours), 1, 1, "", 0, 0)
    documents = {old: SimpleNamespace(Visible=True), ours: SimpleNamespace(Visible=True),
                 loaded: SimpleNamespace(Visible=False), users: SimpleNamespace(Visible=True)}
    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    adapter.sw = sw
    adapter._open_documents = lambda: documents
    assert adapter._opened_since({old}) == {ours, loaded}


@pytest.mark.parametrize("client, desktop, expected", [
    ("S-1-16-12288", "S-1-16-8192", "CadMCP 是管理员权限，SolidWorks 是普通权限"),
    ("S-1-16-8192", "S-1-16-12288", "SolidWorks 是管理员权限，CadMCP 是普通权限"),
    ("S-1-16-8192", "S-1-16-8192", "登录身份不同"),
])
def test_privilege_hint_names_the_elevated_program(client, desktop, expected):
    from cadmcp.adapters.solidworks.parallel import _privilege_hint

    hint = _privilege_hint(client, desktop)
    assert expected in hint and "直接双击打开" in hint


@pytest.mark.parametrize("age, same, expected", [(6, True, 90.), (3600, True, 5.), (6, False, .5)])
def test_registration_wait_depends_on_age_and_privilege(monkeypatch, age, same, expected):
    import os
    from datetime import datetime, timedelta, timezone

    from cadmcp.adapters.solidworks import adapter

    started = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()
    monkeypatch.setattr(adapter, "_desktop_started", lambda pid: started)
    monkeypatch.setattr(parallel, "_token_context", lambda pid: "a" if same or pid == os.getpid() else "b")
    assert parallel._registration_wait(-1) == expected


def test_rollback_never_closes_the_users_documents(tmp_path):
    """撤销修改只关本程序打开的文件，先关图纸和装配再关零件；用户的窗口、没存过的新文件都留着。"""
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter, _ApplicationDispatch

    root = tmp_path.resolve()
    names = ["ours.SLDPRT", "ours.SLDASM", "ours.SLDDRW", "users.SLDPRT", ""]
    docs = [SimpleNamespace(GetPathName=lambda n=n: str(root / n) if n else "", GetTitle=lambda n=n: n or "零件1",
                            Visible=True) for n in names]
    closed = []

    def close(title):
        closed.append(title)
        docs[:] = [d for d in docs if d.GetTitle() != title]

    app = SimpleNamespace(OpenDoc6=lambda *a: None, CloseDoc=close, GetDocuments=lambda: tuple(docs),
                          CloseAllDocuments=lambda _: pytest.fail("会丢掉用户没保存的图"))
    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    adapter.sw = _ApplicationDispatch(app, None, SimpleNamespace(swDocPART=1, swDocASSEMBLY=2, swDocDRAWING=3))
    adapter.sw._bind_document = lambda document: document
    adapter._observe_project_memory = lambda: None
    for name in names[:3]:
        adapter.sw.own_file(root / name)
    adapter.close_all()
    assert closed == ["ours.SLDDRW", "ours.SLDASM", "ours.SLDPRT"]
    assert [d.GetTitle() for d in docs] == ["users.SLDPRT", "零件1"]
