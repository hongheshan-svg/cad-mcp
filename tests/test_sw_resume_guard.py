"""Offline WTS and ROT fixtures for a desktop that changes during a probe."""
import ctypes as c
from types import SimpleNamespace

import pytest
from test_sw_reconnect import desktop  # noqa: F401

from cadmcp.adapters.solidworks import parallel
from cadmcp.errors import CadError, TARGET_BUSY


def _session(state, flags):
    data = (c.c_uint32 * 5)(1, 0, 7, state, flags)
    freed = []

    def query(server, session, kind, buf, size):
        assert (server, session, kind) == (None, 7, 25)
        c.cast(buf, c.POINTER(c.c_void_p))[0] = c.addressof(data)
        c.cast(size, c.POINTER(c.c_uint32))[0] = c.sizeof(data)
        return True

    wts = SimpleNamespace(WTSQuerySessionInformationW=query, WTSFreeMemory=lambda ptr: freed.append(ptr.value))
    result = parallel._query_lock_state(wts, 7)
    assert freed == [c.addressof(data)]
    return result


@pytest.mark.parametrize("state", [1, 4, 5, 0xffffffff])
def test_only_active_session_can_confirm_unlocked(state):
    assert _session(state, 1) == "unknown"
    assert _session(0, 1) == "unlocked"
    assert _session(0, 0) == "locked"


@pytest.mark.parametrize("before,after", [
    ("locked", "unlocked"), ("unlocked", "locked"), ("unlocked", "unknown"), ("locked", "locked"),
])
@pytest.mark.parametrize("disconnect", [True, False])
def test_connected_probe_reports_latest_lock_even_on_proxy_rebind(desktop, monkeypatch, before, after, disconnect):
    _, state = desktop
    state.lock = before
    calls = []

    def lookup(pid, progid):
        calls.append((pid, progid))

        def count():
            state.lock = after
            if disconnect and len(calls) == 1:
                error = RuntimeError("stale proxy")
                error.hresult = 0x80010108
                raise error
            return 0

        return SimpleNamespace(GetProcessID=lambda: pid, RevisionNumber=lambda: state.revision,
                               GetDocumentCount=count, CommandInProgress=False), "pid_rot"

    monkeypatch.setattr(parallel, "_existing_desktop", lookup)
    result = parallel.probe_existing("2024")
    # Connection success is diagnostic and can coexist with a locked desktop.
    assert result["ok"] and result["stage"] == "connected"
    assert result["desktop_lock"] == after
    assert result.get("desktop_lock_at_start") == (before if before != after else None)
    assert calls == [(42, "SldWorks.Application.32")] * (1 + disconnect)


def test_disconnected_session_keeps_original_retry_until_confirmed_unlock(desktop, monkeypatch):
    create, state = desktop
    service = create()
    state.available = True
    state.session = 4  # WTSDisconnected, with the previous unlock flag still set.
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda _: _session(state.session, 1))
    with pytest.raises(CadError) as error:
        service.reconnect_sw("sw")
    assert error.value.code == TARGET_BUSY and error.value.details["stage"] == "desktop_lock"
    assert not service.targets and len(state.calls) == 1
    state.session = 0
    resumed = service.reconnect_sw("sw")
    assert resumed["host"] == dict(pid=42, started="first", revision="32.5.0")
    assert resumed["mode"] == "existing_only" and len(state.calls) == 3
