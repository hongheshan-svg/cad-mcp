"""Windows 进程列表：直接用系统接口（Toolhelp）查，不启动 tasklist.exe。

tasklist 要新开进程、还依赖 WMI 服务：杀毒软件拦子程序或 WMI 异常时会失败，SolidWorks 就启动不了。"""
from __future__ import annotations

import ctypes
from ctypes import c_int32, c_size_t, c_uint32, c_void_p, c_wchar

_SNAP_PROCESS = 0x2
_NO_MORE_FILES = 18
_BAD_LENGTH = 24


class _Entry(ctypes.Structure):  # PROCESSENTRY32W
    _fields_ = [("size", c_uint32), ("usage", c_uint32), ("pid", c_uint32), ("heap", c_size_t), ("module", c_uint32),
                ("threads", c_uint32), ("parent", c_uint32), ("priority", c_int32), ("flags", c_uint32),
                ("name", c_wchar * 260)]


def process_images() -> dict[int, str]:
    """全部进程：PID → 程序文件名（小写）。查不到时抛 OSError。"""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [c_uint32, c_uint32]
    kernel.CreateToolhelp32Snapshot.restype = c_void_p
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [c_void_p, ctypes.POINTER(_Entry)]
    kernel.CloseHandle.argtypes = [c_void_p]
    for attempt in range(5):  # 进程正在增减时偶尔返回 ERROR_BAD_LENGTH，重取即可
        snapshot = kernel.CreateToolhelp32Snapshot(_SNAP_PROCESS, 0)
        if snapshot != c_void_p(-1).value:
            break
        if (code := ctypes.get_last_error()) != _BAD_LENGTH or attempt == 4:
            raise ctypes.WinError(code)
    try:
        entry = _Entry(size=ctypes.sizeof(_Entry))
        found = {}
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            found[int(entry.pid)] = entry.name.casefold()
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        if (code := ctypes.get_last_error()) != _NO_MORE_FILES:
            raise ctypes.WinError(code)  # 中途失败的名单不完整，不能当作“没有在运行”
        return found
    finally:
        kernel.CloseHandle(snapshot)


def elevated_by_uac() -> bool:
    """本进程是否经 UAC 提成了管理员权限（系统关掉 UAC 时大家权限相同，不算）。"""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = c_void_p
    kernel.CloseHandle.argtypes = [c_void_p]
    advapi.OpenProcessToken.argtypes = [c_void_p, c_uint32, ctypes.POINTER(c_void_p)]
    advapi.GetTokenInformation.argtypes = [c_void_p, c_uint32, c_void_p, c_uint32, ctypes.POINTER(c_uint32)]
    token, kind, size = c_void_p(), c_uint32(), c_uint32()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # 18 = TokenElevationType；2 = TokenElevationTypeFull
        if not advapi.GetTokenInformation(token, 18, ctypes.byref(kind), 4, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return kind.value == 2
    finally:
        kernel.CloseHandle(token)
