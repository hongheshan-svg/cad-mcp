"""安装包验收（只在 Windows 打包机上跑）：干净安装 → 自动卸掉别处的旧版 → 文件被别的程序占用时覆盖安装 → 自检 → 卸载。

  python packaging/smoke_install.py dist/CadMCP-<版本>-windows-x64-setup.exe"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import winreg
from pathlib import Path

LOCKED = ("msvcp140.dll", "vcruntime140.dll", "shiboken6/msvcp140.dll")  # 含子目录
HOLD = """
import ctypes, sys
from ctypes import wintypes
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.LoadLibraryW.restype = wintypes.HMODULE
k.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
for path in sys.argv[1:]:
    handle = k.LoadLibraryW(path)
    buf = ctypes.create_unicode_buffer(32768)
    k.GetModuleFileNameW(handle, buf, len(buf))
    print(buf.value, flush=True)
print("ready", flush=True)
sys.stdin.read()
"""
# 像杀毒、加密软件那样只读打开、不许别人删除和改名
OPEN = """
import sys
files = [open(path, "rb") for path in sys.argv[1:]]
print("ready", flush=True)
sys.stdin.read()
"""


def install(setup: Path, app: Path, log: Path, tasks: str = "", scope: str = "/CURRENTUSER") -> None:
    code = subprocess.run([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", scope, f"/TASKS={tasks}",
                           f"/DIR={app}", f"/LOG={log}"], timeout=600).returncode
    if code:
        print(log.read_text(encoding="utf-8-sig", errors="replace")[-6000:])
        raise SystemExit(f"安装失败，退出码 {code}")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    setup = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory(prefix="cadmcp-install-", ignore_cleanup_errors=True) as folder:
        root = Path(folder).resolve()
        app = root / "app"
        # 旧版装给所有用户、在别的目录：装新版时要自动卸掉，用户自己放进去的文件要留下
        old = root / "old"
        install(setup, old, root / "old.log", "autostart", "/ALLUSERS")
        (old / "用户的文件.txt").write_text("keep", encoding="utf-8")
        install(setup, app, root / "first.log")
        if [p.name for p in old.iterdir()] != ["用户的文件.txt"]:
            print((root / "first.log").read_text(encoding="utf-8-sig", errors="replace")[-6000:])
            raise SystemExit(f"旧版没有清干净，或误删了用户的文件：{sorted(p.name for p in old.iterdir())[:20]}")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            if str(app).lower() not in winreg.QueryValueEx(key, "CadMCP")[0].lower():
                raise SystemExit("升级后开机自启没有保留到新版")
        targets = [p for name in LOCKED if (p := app / name).is_file()]
        fresh = {p: p.read_bytes() for p in targets}
        for p in targets:  # 装成“旧版本”：内容和安装包里的不同，必须换掉
            p.write_bytes(fresh[p] + b"old")
        scanned = next(p for p in sorted(app.glob("*.dll")) if p not in targets)
        before = scanned.stat()
        scanner = subprocess.Popen([sys.executable, "-c", OPEN, str(scanned)], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True)
        holder = subprocess.Popen([sys.executable, "-c", HOLD, *map(str, targets)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            held = [holder.stdout.readline().strip().lower() for _ in targets]
            if holder.stdout.readline().strip() != "ready" or str(targets[0]).lower() not in held:
                raise SystemExit(f"没能占用安装目录里的运行库：{held}")
            if scanner.stdout.readline().strip() != "ready":
                raise SystemExit(f"没能只读占住 {scanned.name}")
            try:
                scanned.rename(scanned.with_suffix(".moved"))
            except PermissionError:
                pass
            else:
                raise SystemExit("只读占用没有挡住改名，测不出问题")
            try:
                targets[0].unlink()
            except PermissionError:
                pass
            else:
                raise SystemExit("运行库没有被真正占用，测不出问题")
            install(setup, app, root / "second.log")
            if holder.poll() is not None or scanner.poll() is not None:
                raise SystemExit("覆盖安装关掉了占用文件的其他程序")
            for target in (t for t in targets if str(t).lower() in held):
                if not target.is_file() or target.read_bytes() != fresh[target]:
                    raise SystemExit(f"被占用的 {target.name} 没有换成新文件")
            after = scanned.stat()
            if (after.st_ino, after.st_size) != (before.st_ino, before.st_size):
                raise SystemExit(f"内容没变又被占住的 {scanned.name} 应当跳过")
        finally:
            for process in (holder, scanner):
                process.stdin.close()
                process.wait(30)
        install(setup, app, root / "third.log", "autostart")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            command = winreg.QueryValueEx(key, "CadMCP")[0]
        if command.lower() != f'"{app}\\CadMCP.exe" --minimized'.lower():
            raise SystemExit(f"开机自启命令不对：{command}")
        # 只看测试里占用过的：别的文件可能刚好被系统扫描占住而让位，下次安装会清
        if left := [p.name for t in targets for p in t.parent.glob(f"{t.name}.cadmcp-old*")]:
            raise SystemExit(f"没人占用后旧文件没有清掉：{left}")
        subprocess.run([str(app / "cadmcp-cli.exe"), "selftest"], check=True, stdout=subprocess.DEVNULL, timeout=600)
        subprocess.run([str(app / "unins000.exe"), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], check=True, timeout=300)
    print("安装、自动卸载旧版、文件被占用时覆盖安装、安装后自检、卸载：通过")


if __name__ == "__main__":
    main()
