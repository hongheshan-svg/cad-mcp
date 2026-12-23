"""Explicitly started SolidWorks desktop process bound by its own ROT entry."""
from __future__ import annotations

import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from ...errors import CadError, TARGET_BUSY, TARGET_UNAVAILABLE
from ...program import external_env
from .adapter import SolidWorksAdapter, SW_REVISION, _api_library, _bind_interface, _ApplicationDispatch
from .memory import cad_processes, require_headroom


def _find_instance(pid):
    import pythoncom
    from win32com.client import Dispatch

    rot = pythoncom.GetRunningObjectTable()
    context = pythoncom.CreateBindCtx(0)
    for item in rot.EnumRunning():
        try:
            name = item.GetDisplayName(context, None)
        except pythoncom.com_error:
            continue
        if name.lstrip("!").casefold() == f"solidworks_pid_{pid}":
            return Dispatch(rot.GetObject(item).QueryInterface(pythoncom.IID_IDispatch))
    return None


def _read_desktop(pid, stage, read, timeout=5., *, process=None):
    """Retry only PID discovery and read-only probes. Never replay a writer."""
    from .connection import busy_hresult, disconnected_hresult

    lookup = stage == "rot_lookup"
    deadline = time.monotonic() + timeout
    attempts = 0
    last = None

    def expired():
        details = dict(pid=pid, attempts=attempts, timeout_s=timeout, stage=stage)
        if last is not None:
            details["hresult"] = last
        raise CadError(TARGET_BUSY, "SolidWorks process present without PID registration" if lookup else
                       "SolidWorks desktop not ready for read-only probe", details=details,
                       hint="保留窗口。检查启动对话框、Windows 登录会话与权限，勿重复启动。" if lookup else
                       "保留窗口。检查正在执行的命令、重建或模态对话框，待空闲后重试连接。")

    while True:
        if process is not None and process.poll() is not None:
            raise CadError(TARGET_UNAVAILABLE, "SolidWorks exited during startup",
                           details=dict(pid=pid, stage=stage, exit_code=process.returncode))
        if attempts:
            if [p for p, image in cad_processes().items() if image == "sldworks.exe"] != [pid]:
                raise CadError(TARGET_BUSY, "SolidWorks desktop changed while waiting for registration or readiness")
            if time.monotonic() >= deadline:
                expired()
        attempts += 1
        try:
            value = read()
        except Exception as exc:
            code = busy_hresult(exc)
            if stage == "recovery_identity" and (lost := disconnected_hresult(exc)) is not None:
                raise CadError(TARGET_BUSY, "SolidWorks disconnected during identity verification",
                               details=dict(pid=pid, attempts=attempts, stage=stage, hresult=lost),
                               hint="保留原窗口。待原实例空闲后重新核验项目身份。") from exc
            if lookup and code is None:
                code = disconnected_hresult(exc)
                raw_code = getattr(exc, "hresult", None)
                if code is None and type(raw_code) is int and (raw_code & 0xFFFFFFFF) == 0x800401E3:
                    code = raw_code  # MK_E_UNAVAILABLE
            if code is None:
                raise
            last = code
        else:
            if not lookup or value is not None:
                return value
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            expired()
        if process is not None:
            import pythoncom

            pythoncom.PumpWaitingMessages()
        time.sleep(min(.5 if process is not None else .25, remaining))


def _wait_for_desktop(pid, timeout=5.):
    return _read_desktop(pid, "rot_lookup", lambda: _find_instance(pid), timeout)


def _machine_value(key):
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\Classes\\" + key,
                        0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as handle:
        return winreg.QueryValueEx(handle, "")[0]


def _machine_clsid(progid):
    from uuid import UUID

    return "{" + str(UUID(_machine_value(progid + "\\CLSID"))) + "}"


def _token_context(pid):
    import win32api
    import win32security as security

    process = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        token = security.OpenProcessToken(process, 8)  # TOKEN_QUERY
        try:
            login = security.GetTokenInformation(token, security.TokenStatistics)["AuthenticationId"]
            sid = security.GetTokenInformation(token, security.TokenIntegrityLevel)[0]
            return login, security.ConvertSidToStringSid(sid)
        finally:
            token.Close()
    finally:
        process.Close()


def _desktop_lock_state(pid):
    """WTSActive can still be locked. Return no session credentials or account data."""
    import ctypes
    import sys

    if sys.platform != "win32" or sys.getwindowsversion()[:2] <= (6, 1):
        return "unknown"
    try:
        import win32ts

        session = win32ts.ProcessIdToSessionId(pid)
        wts = ctypes.WinDLL("wtsapi32")
        return _query_lock_state(wts, session)
    except Exception:
        return "unknown"


def _query_lock_state(wts, session):
    import ctypes as c

    # WTSINFOEXW.Level followed by an eight-byte aligned union. Read only
    # the first three fields of WTSINFOEX_LEVEL1_W, never the user strings.
    class Header(c.Structure):
        _fields_ = [("level", c.c_uint32), ("padding", c.c_uint32), ("session", c.c_uint32),
                    ("state", c.c_uint32), ("flags", c.c_uint32)]

    size, buffer = c.c_uint32(), c.c_void_p()
    if not wts.WTSQuerySessionInformationW(None, session, 25, c.byref(buffer), c.byref(size)):
        return "unknown"
    try:
        if not buffer.value or size.value < c.sizeof(Header):
            return "unknown"
        header = Header.from_address(buffer.value)
        if header.level != 1 or header.session != session:
            return "unknown"
        if header.flags == 0:
            return "locked"
        # A disconnected session may retain its last unlock flag. Only
        # WTSActive (0) can confirm an interactive, unlocked desktop.
        return "unlocked" if header.state == 0 and header.flags == 1 else "unknown"
    finally:
        wts.WTSFreeMemory(buffer)


def _registration_diagnostic(pid, error):
    """Add evidence without replacing the original ROT timeout or probing documents."""
    import os

    details = error.details
    details["desktop_lock"] = _desktop_lock_state(pid)
    try:
        import win32ts

        client = win32ts.ProcessIdToSessionId(os.getpid())
        desktop = win32ts.ProcessIdToSessionId(pid)
    except Exception:
        details["session_check"] = "unknown"
    else:
        details.update(client_session=client, desktop_session=desktop,
                       session_check="same" if client == desktop else "different")
        if client != desktop:
            error.hint = "SW 与 MCP 位于不同的 Windows 会话。保留窗口，请在原 SW 会话中运行 MCP。"
            return
    try:
        import pythoncom

        entries = pythoncom.GetRunningObjectTable().EnumRunning().Next(1)
        details["rot_visibility"] = "nonempty" if entries else "empty"
    except Exception:
        details["rot_visibility"] = "unknown"
    try:
        client_login, client_level = _token_context(os.getpid())
        sw_login, sw_level = _token_context(pid)
    except Exception:
        details.update(logon_check="unknown", integrity_check="unknown")
    else:
        details.update(logon_check="same" if client_login == sw_login else "different",
                       integrity_check="same" if client_level == sw_level else "different")
        if client_login != sw_login or client_level != sw_level:
            error.hint = _privilege_hint(client_level, sw_level)
            return
    code = details.get("active_object_hresult")
    if code is None:
        code = details.get("pid_object_hresult")
    if type(code) is int and (code & 0xFFFFFFFF) == 0x80070005:
        error.hint = "读取 SW 已运行对象被拒绝。保留窗口，请核对两个程序的账户和权限级别。"
    elif type(code) is int and (code & 0xFFFFFFFF) == 0x800401E3:
        if details["desktop_lock"] == "locked":
            error.hint = "SW 所在桌面已锁定，PID 注册和版本活动对象均不可见。请解锁原 Windows 桌面后重试，保留现有窗口。"
        elif details["rot_visibility"] == "empty" and all(
                details[k] == "same" for k in ("session_check", "logon_check", "integrity_check")):
            error.hint = "登录和权限级别一致，但当前可见的运行对象表为空，版本活动对象也不可用。保留窗口，等待注册后重试。"
        else:
            error.hint = "当前看不到 SW 的 PID 注册和版本活动对象。保留窗口，检查启动对话框和会话权限后重试。"


def _privilege_hint(client_level, sw_level):
    """说清哪个程序是管理员权限：Windows 不让权限不同的程序互相看见。"""
    def rank(sid):
        return int(sid.rsplit("-", 1)[1])

    fix = "请保存图纸，把两个程序都退出，再都直接双击打开（不要用“以管理员身份运行”）。"
    try:
        client, desktop = rank(client_level), rank(sw_level)
    except (AttributeError, IndexError, ValueError):
        client = desktop = 0
    if client > desktop:
        return "CadMCP 是管理员权限，SolidWorks 是普通权限，Windows 不让它们互相连接。" + fix
    if client < desktop:
        return "SolidWorks 是管理员权限，CadMCP 是普通权限，Windows 不让它们互相连接。" + fix
    return "SolidWorks 与 CadMCP 的登录身份不同，Windows 不让它们互相连接。" + fix


def _registration_wait(pid):
    """等 SolidWorks 登记的秒数。刚打开的还在加载，多等一会儿；权限不同时永远看不到，不空等。"""
    import os
    from datetime import datetime, timezone

    from .adapter import _desktop_started

    try:
        if _token_context(os.getpid()) != _token_context(pid):
            return .5
    except Exception:  # noqa: BLE001  读不到权限就照常等，失败后由诊断说明
        pass
    try:
        started = datetime.fromisoformat(_desktop_started(pid))
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - started).total_seconds()
    except (CadError, ImportError, TypeError, ValueError):
        return 5.
    return 90. if 0 <= age < 180 else 5.


def _existing_desktop(pid, progid):
    """Return an untrusted running object for read-only PID/version checks by the caller."""
    wait = _registration_wait(pid)
    try:
        return (_wait_for_desktop(pid) if wait == 5. else _wait_for_desktop(pid, wait)), "pid_rot"
    except CadError as exc:
        if (exc.details or {}).get("stage") != "rot_lookup":
            raise
        if [p for p, image in cad_processes().items() if image == "sldworks.exe"] != [pid]:
            raise CadError(TARGET_BUSY, "SolidWorks desktop changed before active-object lookup") from exc
        lookup = "pid_object"
        try:
            from types import SimpleNamespace
            import pythoncom

            # Look up the exact running moniker without binding or activating a server.
            if hasattr(pythoncom, "GetRunningObjectTable"):
                try:
                    rot = pythoncom.GetRunningObjectTable()
                    key = pythoncom.CreateItemMoniker("!", f"SolidWorks_PID_{pid}")
                    running = rot.GetObject(key)
                except Exception as failure:
                    hr = getattr(failure, "hresult", None)
                    if type(hr) is not int or (hr & 0xFFFFFFFF) != 0x800401E3:
                        raise
                    exc.details["pid_object_hresult"] = hr
                else:
                    raw = running.QueryInterface(pythoncom.IID_IDispatch)
                    return SimpleNamespace(_oleobj_=raw), "direct_pid_rot"

            # Never pass the ProgID to Dispatch. Only query an existing class object.
            lookup = "active_object"
            active = pythoncom.GetActiveObject(_machine_clsid(progid))
            return SimpleNamespace(_oleobj_=active.QueryInterface(pythoncom.IID_IDispatch)), "active_clsid"
        except (ImportError, ValueError, OSError, AttributeError) as failure:
            exc.details[lookup + "_error"] = type(failure).__name__
        except Exception as failure:
            if type(getattr(failure, "hresult", None)) is not int:
                raise
            exc.details[lookup + "_hresult"] = failure.hresult
        _registration_diagnostic(pid, exc)
        raise


def probe_existing(version):
    """Report a read-only handshake without constructing a service or starting a CAD server."""
    from ...versioning import SW_PROGID, sw_version_from_revision
    from .adapter import _desktop_started

    report = dict(ok=False, version=version, mode="existing_only")
    if version not in SW_PROGID:
        return dict(report, stage="unsupported_version")

    def pids():
        return sorted(pid for pid, name in cad_processes().items() if name == "sldworks.exe")

    def update_lock(current):
        if "desktop_lock" in report and report["desktop_lock"] != current:
            report["desktop_lock_at_start"] = report["desktop_lock"]
        report["desktop_lock"] = current

    try:
        report.update(stage="process_scan")
        found = pids()
        report.update(pids=found)
        if len(found) != 1:
            return dict(report, stage="multiple_instances" if found else "not_running")
        pid, = found
        report.update(stage="process_identity", pid=pid)
        started = _desktop_started(pid)
        report.update(stage="rot_lookup", started=started, desktop_lock=_desktop_lock_state(pid))
        from .connection import disconnected_hresult

        def handshake():
            raw, route = _existing_desktop(pid, SW_PROGID[version])
            report.update(stage="desktop_identity", route=route)
            app = _bind_interface(_api_library(version), "ISldWorks", raw)

            def identity():
                return int(app.GetProcessID()), str(app.RevisionNumber())

            observed, revision = _read_desktop(pid, "desktop_identity", identity)
            report.update(observed_pid=observed, revision=revision)
            if observed != pid or sw_version_from_revision(revision) != version:
                return dict(report, stage="identity_mismatch")
            if pids() != found or _desktop_started(pid) != started:
                return dict(report, stage="process_changed")
            report.update(stage="desktop_state")

            def state():
                return int(app.GetDocumentCount()), bool(app.CommandInProgress)

            count, busy = _read_desktop(pid, "desktop_state", state)
            # Registration and a stale-proxy retry can span a session change.
            # This remains a connectivity probe, independent of permission to resume.
            current_lock = _desktop_lock_state(pid)
            if pids() != found or _desktop_started(pid) != started:
                return dict(report, stage="process_changed")
            update_lock(current_lock)
            if count < 0:
                return dict(report, stage="invalid_document_count")
            return dict(report, ok=True, stage="connected", documents=count, command_in_progress=busy)

        try:
            return handshake()
        except Exception as exc:
            # A stale proxy may outlive its ROT entry. Reacquire only for this
            # read-only probe and only for the very same desktop process.
            lost = disconnected_hresult(exc)
            if lost is None or report["stage"] not in {"desktop_identity", "desktop_state"}:
                raise
            report.update(disconnect_stage=report["stage"], disconnect_hresult=lost)
        if pids() != found or _desktop_started(pid) != started:
            return dict(report, stage="process_changed")
        for key in ("route", "revision", "observed_pid"):
            report.pop(key, None)
        report.update(stage="rot_lookup", rebind_attempted=True)
        return handshake()
    except CadError as exc:
        details = exc.details or {}
        # A ROT timeout samples the session again after the wait. Keep both
        # observations if the desktop changed while registration was pending.
        if "desktop_lock" in details:
            update_lock(details["desktop_lock"])
        report.update(error=exc.to_dict()["error"], stage=details.get("stage", report["stage"]))
    except Exception as exc:
        report.update(error=dict(type=type(exc).__name__, hresult=getattr(exc, "hresult", None)))
    return report


def _desktop_executable(progid):
    """Resolve the versioned machine registration without executing a command string."""
    clsid = _machine_clsid(progid)
    path = Path(_machine_value(f"CLSID\\{clsid}\\LocalServer32").strip().strip('"'))
    if not path.is_absolute() or path.drive.startswith("\\\\") or path.name.lower() != "sldworks.exe" or not path.is_file():
        raise CadError(TARGET_UNAVAILABLE, "invalid SolidWorks desktop executable registration")
    return path


def _remember_launch(process, error):
    """Capture identity only while the original launch handle remains live."""
    from .adapter import _desktop_started

    details = error.details or {}
    if details.get("pid") != process.pid or process.poll() is not None:
        return
    try:
        started = _desktop_started(process.pid)
    except (ImportError, CadError):
        return
    if process.poll() is None:
        details["started"] = started


def _new_server(executable, timeout, *, single=False):
    """Never use global COM activation as fallback. It can return a sibling's session."""
    import pythoncom

    before = cad_processes()
    if single and "sldworks.exe" in before.values():
        raise CadError(TARGET_BUSY, "SolidWorks desktop appeared before launch")
    if single:
        import os

        if _desktop_lock_state(os.getpid()) == "locked":
            raise CadError(TARGET_BUSY, "Windows desktop locked before visible SolidWorks launch",
                           details=dict(stage="desktop_locked", desktop_lock="locked"),
                           hint="解锁原 Windows 桌面后再启动 SW。未创建新进程。")
    process = subprocess.Popen([str(executable)], cwd=executable.parent, env=external_env())
    if process.pid in before:
        raise CadError(TARGET_UNAVAILABLE, "SolidWorks PID is not new")
    if single:
        try:
            return process, _read_desktop(process.pid, "rot_lookup", lambda: _find_instance(process.pid),
                                          timeout, process=process)
        except CadError as exc:
            if (exc.details or {}).get("stage") == "rot_lookup":
                _remember_launch(process, exc)
            raise
    deadline = time.monotonic() + timeout
    while process.poll() is None and time.monotonic() < deadline:
        app = _find_instance(process.pid)
        if app is not None:
            return process, app
        pythoncom.PumpWaitingMessages()
        time.sleep(.5)
    raise CadError(TARGET_UNAVAILABLE, f"no isolated SolidWorks registration for PID {process.pid}",
                   details={"pid": process.pid, "exit_code": process.poll()})


class _PrivateAdapter(SolidWorksAdapter):
    def __init__(self, executable, timeout, **options):
        self.executable = executable
        self.timeout = timeout
        self.process = None
        super().__init__(visible=True, recycle_every=0, recycle_memory_mb=0, **options)

    def _connect(self):
        if self.process is not None:
            raise CadError(TARGET_UNAVAILABLE, "an isolated worker cannot reconnect")
        library = _api_library(self.version)
        process, raw = _new_server(self.executable, self.timeout)
        app = _bind_interface(library, "ISldWorks", raw)
        self.process = process
        self.revision = str(app.RevisionNumber())
        if (process.poll() is not None or app.GetProcessID() != process.pid or app.GetDocumentCount()
                or not self.revision.startswith(f"{SW_REVISION[self.version]}.")):
            raise CadError(TARGET_UNAVAILABLE, f"unexpected process, version or open documents for {process.pid}")
        self.sw = _ApplicationDispatch(app, library, self.constants)
        self._builds = 0
        app.Visible = True


@contextmanager
def private_worker(executable, *, required_mb, timeout=90, **options):
    """Open a single isolated project host for a local controller holding cad_owner."""
    path = Path(executable).resolve(strict=True)
    if not path.is_file() or path.name.casefold() != "sldworks.exe":
        raise ValueError("expected the local SolidWorks executable")
    if type(required_mb) is not int or required_mb <= 0:
        raise ValueError("positive memory allowance required")
    require_headroom(required_mb)
    adapter = _PrivateAdapter(path, timeout, **options)
    app = adapter.sw._app
    try:
        # Scope the out-of-process command sequence to the dedicated server.
        previous = app.CommandInProgress
        app.CommandInProgress = True
        try:
            yield adapter
        finally:
            if adapter.process.poll() is None and app.GetProcessID() == adapter.process.pid:
                app.CommandInProgress = previous
    finally:
        if (adapter.process.poll() is None and app.GetProcessID() == adapter.process.pid
                and not app.GetDocumentCount()):
            app.ExitApp()
