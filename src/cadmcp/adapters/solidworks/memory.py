"""Windows commit limits for dedicated CAD worker processes."""

import csv
import logging
import os
from pathlib import Path
import subprocess
from threading import Event, Lock, Thread

from ...memory_trend import CLIENT_COUNTERS, record_unload
from .resource_counts import resource_sample
from ...errors import CadError, TARGET_BUSY, TARGET_UNAVAILABLE


MIB = 2**20
_LOG = logging.getLogger(__name__)
_CAD_IMAGES = {"sldworks.exe", "parametric.exe", "xtop.exe"}
HEADROOM_MESSAGE = "Windows memory is below the SolidWorks worker reserve"


def cad_processes() -> dict[int, str]:
    import win32con

    tasklist = Path(os.environ["SystemRoot"]) / "System32" / "tasklist.exe"
    try:
        result = subprocess.run([str(tasklist), "/FO", "CSV", "/NH"], check=True, capture_output=True,
                                text=True, errors="replace", creationflags=win32con.CREATE_NO_WINDOW, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CadError(TARGET_UNAVAILABLE, "Cannot verify active CAD processes before starting SolidWorks") from exc
    return {int(row[1]): row[0].casefold() for row in csv.reader(result.stdout.splitlines())
            if len(row) > 1 and row[0].casefold() in _CAD_IMAGES}


def solidworks_snapshot():
    """Report visible processes in this Windows context without connecting to CAD."""
    if os.name != "nt":
        return dict(status="unsupported", processes=[])
    try:
        pids = sorted(p for p, name in cad_processes().items() if name == "sldworks.exe")
    except CadError:
        return dict(status="unavailable", processes=[])
    import pywintypes

    processes = []
    for pid in pids:
        row = dict(pid=pid, committed_mb=None)
        try:
            sample = ProcessMemory(pid)
            try:
                amount = sample.sample()
                if amount and not sample.exited(0):
                    row.update(committed_mb=amount, peak_committed_mb=sample.peak,
                               **resource_sample(getattr(sample, "handle", None), "solidworks", peaks=True))
            finally:
                sample.close()
        except (OSError, pywintypes.error):
            pass
        processes.append(row)
    status = "not_observed" if not pids else "single" if len(pids) == 1 else "multiple"
    return dict(status=status, processes=processes)


def available_memory_mb() -> dict[str, int]:
    import win32api

    status = win32api.GlobalMemoryStatusEx()
    return {"available_ram_mb": status["AvailPhys"] // MIB, "available_commit_mb": status["AvailPageFile"] // MIB}


def client_memory_snapshot():
    """Measure the current MCP process separately from the pinned CAD process."""
    if os.name != "nt":
        return {}
    import pythoncom
    import win32api
    import win32process

    info = win32process.GetProcessMemoryInfo(win32api.GetCurrentProcess())
    status = win32api.GlobalMemoryStatusEx()
    sample = dict(client_pid=os.getpid(), client_mb=info["PagefileUsage"] // MIB,
                  system_commit_mb=(status["TotalPageFile"] - status["AvailPageFile"]) // MIB,
                  commit_limit_mb=status["TotalPageFile"] // MIB)
    if "WorkingSetSize" in info:
        sample["client_working_set_mb"] = info["WorkingSetSize"] // MIB
    if status.get("TotalPhys"):
        sample.update(total_ram_mb=status["TotalPhys"] // MIB,
                      system_ram_used_mb=(status["TotalPhys"] - status["AvailPhys"]) // MIB,
                      ram_used_percent=round(100 * (1 - status["AvailPhys"] / status["TotalPhys"]), 1))
    sample.update(resource_sample(win32api.GetCurrentProcess(), "client"))
    if sample["commit_limit_mb"]:
        sample["commit_used_percent"] = round(100 * sample["system_commit_mb"] / sample["commit_limit_mb"], 1)
        sample["system_commit_remaining_mb"] = sample["commit_limit_mb"] - sample["system_commit_mb"]
    if count := getattr(pythoncom, "_GetInterfaceCount", None):
        sample["client_com_interfaces"] = count()
    return sample


class StandaloneMemory:
    """Bounded observations on the CAD thread, outside the pinned project queue."""

    def __init__(self):
        self.baseline = None
        self.summary = {}
        self.boundaries = 0
        self.interval = self.next_cleanup = 1

    def observe(self):
        sample = client_memory_snapshot()
        if not sample:
            return None
        current = sample["client_mb"]
        self.baseline = current if self.baseline is None else min(self.baseline, current)
        self.summary = {**self.summary, "latest": sample, "boundaries": self.boundaries}
        return sample

    def reclaim(self, reason="pressure", *, before=None):
        import gc

        before = before or self.observe()
        if not before:
            return None
        collected = gc.collect()
        after = self.observe()
        self.baseline = after["client_mb"]
        report = dict(reason=reason, before=before, after=after, collected_objects=collected,
                      client_change_mb=after["client_mb"] - before["client_mb"])
        self.summary = {**self.summary, "last_cleanup": report, "attempts": self.summary.get("attempts", 0) + 1}
        return report

    def record_host(self, pid, committed_mb, documents, *, resources=None):
        """Keep only recent post-unload boundaries from one SW host."""
        latest = self.summary.get("latest")
        if not latest:
            return
        row = dict(boundary=self.boundaries, pid=pid, solidworks_mb=committed_mb, documents=documents,
                   client_mb=latest["client_mb"], system_commit_mb=latest["system_commit_mb"])
        row.update({k: latest[k] for k in CLIENT_COUNTERS if k in latest})
        if resources:
            row.update(resources)
        summary = self.summary.copy()
        record_unload(summary, row)
        self.summary = summary

    def unloaded(self, threshold_mb):
        self.boundaries += 1
        sample = self.observe()
        if (not sample or self.boundaries < self.next_cleanup
                or sample["client_mb"] - self.baseline < threshold_mb):
            return
        result = self.reclaim("growth", before=sample)
        self.interval = 1 if -2 * result["client_change_mb"] >= threshold_mb else min(64, self.interval * 2)
        self.next_cleanup = self.boundaries + self.interval


def require_headroom(required_mb: int) -> None:
    available = available_memory_mb()
    if min(available.values()) < required_mb:
        raise CadError(TARGET_BUSY, HEADROOM_MESSAGE,
                       details={"resource": "memory", "required_available_mb": required_mb, **available})


class ProcessMemory:
    """Track exactly one confirmed process across COM shutdown and PID reuse."""

    def __init__(self, pid):
        import win32api
        import win32con

        access = win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ
        self.handle = win32api.OpenProcess(access, False, pid)
        self.peak = 0

    def sample(self):
        import pywintypes
        import win32process

        try:
            info = win32process.GetProcessMemoryInfo(self.handle)
        except (OSError, pywintypes.error):
            if self.exited(0):
                return 0
            raise
        self.peak = max(self.peak, info["PeakPagefileUsage"] // MIB)
        return info["PagefileUsage"] // MIB

    def exited(self, timeout_ms):
        import win32event

        return win32event.WaitForSingleObject(self.handle, timeout_ms) == win32event.WAIT_OBJECT_0

    def close(self):
        self.handle.Close()


class ProjectMemory:
    """Sample one pinned SW process without invoking COM from the sampler."""

    def __init__(self, pid):
        self.pid = pid
        self._lock = Lock()
        self._stop = Event()
        self._error = None
        self._peak = 0

    def __enter__(self):
        self._process = ProcessMemory(self.pid)
        try:
            self.boundary()
            self._thread = Thread(target=self._watch, name="sw-project-memory", daemon=True)
            self._thread.start()
        except BaseException:
            self._process.close()
            raise
        return self

    def _sample(self):
        old = self._process.peak
        current = self._process.sample()
        if not current:
            raise CadError(TARGET_UNAVAILABLE, "SolidWorks project process is unavailable")
        # Include short spikes only when Windows reports a new lifetime peak.
        # A peak from a prior project is not the current document's demand.
        peak = self._process.peak if old and self._process.peak > old else current
        self._peak = max(self._peak, current, peak)
        return current

    def host_resources(self):
        return resource_sample(getattr(self._process, "handle", None), "solidworks")

    def _watch(self):
        while not self._stop.wait(.2):
            if not self.observe():
                return

    def observe(self):
        """Include short open/close peaks. Report failures at the next safe boundary."""
        with self._lock:
            if self._error is None:
                try:
                    self._sample()
                except Exception as exc:
                    self._error = exc
            return self._error is None

    def current_mb(self):
        """Read committed memory without consuming the current operation's peak."""
        with self._lock:
            if self._error is not None:
                raise CadError(TARGET_UNAVAILABLE, "SolidWorks memory monitoring failed") from self._error
            return self._sample()

    def boundary(self):
        with self._lock:
            if self._error is not None:
                raise CadError(TARGET_UNAVAILABLE, "SolidWorks memory monitoring failed") from self._error
            current = self._sample()
            peak, self._peak = self._peak, current
            return current, peak

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()
        self._process.close()


class MemoryBudget:
    def __init__(self, pid: int, limit_mb: int, reserve_mb: int, *, process_name: str = "SolidWorks"):
        import win32api
        import win32con
        import win32job

        self.pid = pid
        self.limit_mb = limit_mb
        self.reserve_mb = reserve_mb
        self.process_name = process_name
        self.trip: dict[str, int] | None = None
        self._stop = Event()
        access = (win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE | win32con.SYNCHRONIZE
                  | win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ)
        self._process = win32api.OpenProcess(access, False, pid)
        try:
            self._job = win32job.CreateJobObject(None, "")
            try:
                info = win32job.QueryInformationJobObject(self._job, win32job.JobObjectExtendedLimitInformation)
                info["BasicLimitInformation"]["LimitFlags"] = (win32job.JOB_OBJECT_LIMIT_JOB_MEMORY
                                                               | win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
                info["JobMemoryLimit"] = limit_mb * MIB
                win32job.SetInformationJobObject(self._job, win32job.JobObjectExtendedLimitInformation, info)
                win32job.AssignProcessToJobObject(self._job, self._process)
            except Exception:
                self._job.Close()
                raise
        except Exception:
            self._process.Close()
            raise
        self._monitor = Thread(target=self._watch, name=f"{process_name}-memory", daemon=True)
        self._monitor.start()

    def committed_mb(self) -> float:
        import win32process

        return win32process.GetProcessMemoryInfo(self._process)["PagefileUsage"] / MIB

    def peak_committed_mb(self) -> float:
        import win32job

        info = win32job.QueryInformationJobObject(self._job, win32job.JobObjectExtendedLimitInformation)
        return info["PeakJobMemoryUsed"] / MIB

    def running(self) -> bool:
        return not self.wait_for_exit(0)

    def wait_for_exit(self, timeout_ms: int) -> bool:
        import win32event

        return win32event.WaitForSingleObject(self._process, timeout_ms) == win32event.WAIT_OBJECT_0

    def _watch(self) -> None:
        import win32job

        low_samples = 0
        while not self._stop.wait(2) and self.running():
            try:
                available = available_memory_mb()
                low_samples = low_samples + 1 if min(available.values()) < self.reserve_mb else 0
                if low_samples >= 3:
                    self.trip = available
                    win32job.TerminateJobObject(self._job, 1)
                    _LOG.error("Stopped dedicated %s PID %s under memory pressure: %s", self.process_name, self.pid, available)
                    return
            except Exception:
                _LOG.exception("Cannot sample or enforce the %s memory reserve", self.process_name)
                return

    def stop(self) -> None:
        self._stop.set()
        self._monitor.join()
        self._job.Close()
        try:
            if not self.wait_for_exit(30_000):
                raise CadError(TARGET_UNAVAILABLE, f"The dedicated {self.process_name} process did not exit",
                               details={"resource": "memory", "pid": self.pid})
        finally:
            self._process.Close()
