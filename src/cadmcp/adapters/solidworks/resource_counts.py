"""Read optional Windows resource counters without attaching to a CAD session."""
import ctypes as ct
from ctypes import wintypes as wt
from functools import lru_cache
import mmap
import os


class _PerformanceInfo(ct.Structure):
    _fields_ = ([("cb", wt.DWORD)] +
                [(name, ct.c_size_t) for name in (
                    "commit", "limit", "peak", "physical", "available", "cache",
                    "kernel", "paged", "nonpaged", "page_size")] +
                [(name, wt.DWORD) for name in ("handles", "processes", "threads")])


@lru_cache(maxsize=1)
def _functions():
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    handles = kernel.GetProcessHandleCount
    handles.argtypes = [wt.HANDLE, ct.POINTER(wt.DWORD)]
    gui = ct.WinDLL("user32", use_last_error=True).GetGuiResources
    gui.argtypes = [wt.HANDLE, wt.DWORD]
    gui.restype = wt.DWORD
    info = kernel.K32GetPerformanceInfo
    info.argtypes = [ct.POINTER(_PerformanceInfo), wt.DWORD]
    return handles, gui, info


def _gui_counts(gui, handle, prefix, peaks):
    flags = [(0, "_gdi"), (1, "_user")]
    if peaks:
        flags.extend([(2, "_gdi_peak"), (4, "_user_peak")])
    counts = {}
    for flag, suffix in flags:
        ct.set_last_error(0)
        value = gui(int(handle), flag)
        if value or not ct.get_last_error():
            counts[prefix + suffix] = value
    return counts


def resource_sample(handle, prefix, *, peaks=False):
    if os.name != "nt" or handle is None:
        return {}
    result = {}
    if prefix == "solidworks":
        try:
            import pywintypes
            import win32process

            try:
                data = win32process.GetProcessMemoryInfo(handle)
                result["solidworks_working_set_mb"] = data["WorkingSetSize"] // 2**20
            except (OSError, pywintypes.error, KeyError):
                pass
        except ImportError:
            pass
    try:
        handles, gui, info = _functions()
        count = wt.DWORD()
        if handles(int(handle), ct.byref(count)):
            result[prefix + "_handles"] = count.value
        result.update(_gui_counts(gui, handle, prefix, peaks))
        if prefix == "client":
            status = _PerformanceInfo()
            if info(ct.byref(status), ct.sizeof(status)) and status.page_size:
                result.update(system_handles=status.handles,
                              kernel_paged_mb=status.paged * status.page_size // 2**20,
                              kernel_nonpaged_mb=status.nonpaged * status.page_size // 2**20)
                # GlobalMemoryStatusEx can be capped by a job. For diagnostics
                # prefer the machine counters, keeping worker admission separate.
                if status.limit:
                    result.update(system_commit_mb=status.commit * status.page_size // 2**20,
                                  commit_limit_mb=status.limit * status.page_size // 2**20,
                                  system_commit_peak_mb=status.peak * status.page_size // 2**20)
    except (OSError, AttributeError, TypeError, ValueError):
        # A missing optional counter must not disable the existing commit guard.
        pass
    return result


class _PageFileInfo(ct.Structure):
    _fields_ = [("cb", wt.DWORD), ("reserved", wt.DWORD), ("total", ct.c_size_t),
                ("used", ct.c_size_t), ("peak", ct.c_size_t)]


def _pagefile_totals(enumerate_files, callback_type):
    # Sum pages first. Never expose names, or sum unrelated historical peaks.
    rows = []
    invalid = False

    @callback_type
    def collect(context, info, name):
        nonlocal invalid
        if not info or info.contents.cb < ct.sizeof(_PageFileInfo) or info.contents.used > info.contents.total:
            invalid = True
            return False
        rows.append((info.contents.total, info.contents.used, info.contents.peak))
        return True

    if not enumerate_files(collect, None) or invalid:
        return {}
    total = sum(size for size, _, _ in rows)
    used = sum(current for _, current, _ in rows)
    result = dict(pagefile_count=len(rows), pagefile_allocated_mb=total * mmap.PAGESIZE // 2**20,
                  pagefile_used_mb=used * mmap.PAGESIZE // 2**20)
    if total:
        result["pagefile_used_percent"] = round(100 * used / total, 1)
        # A single file may have changed size since its high-water mark.
        if len(rows) == 1 and rows[0][2] >= used:
            result["pagefile_peak_used_mb"] = rows[0][2] * mmap.PAGESIZE // 2**20
    return result


def inspection_resources():
    """Optional machine diagnostics, only for explicit capacity inspections."""
    if os.name != "nt":
        return {}
    result = {}
    try:
        callback = ct.WINFUNCTYPE(wt.BOOL, wt.LPVOID, ct.POINTER(_PageFileInfo), wt.LPVOID)
        enumerate_files = ct.WinDLL("kernel32", use_last_error=True).K32EnumPageFilesW
        enumerate_files.argtypes = [callback, wt.LPVOID]
        enumerate_files.restype = wt.BOOL
        result.update(_pagefile_totals(enumerate_files, callback))
    except (OSError, AttributeError, TypeError, ct.ArgumentError):
        pass
    try:
        import winreg

        path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Windows"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY) as key:
            quota, kind = winreg.QueryValueEx(key, "GDIProcessHandleQuota")
            if kind == winreg.REG_DWORD and quota > 0:
                result["configured_gdi_process_quota"] = quota
    except (ImportError, OSError):
        pass
    return result


def host_resources(pid):
    if os.name != "nt":
        return {}
    import pywintypes
    import win32api
    import win32con

    try:
        handle = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION, False, pid)
    except (OSError, pywintypes.error):
        return {}
    try:
        return resource_sample(handle, "solidworks")
    finally:
        handle.Close()
