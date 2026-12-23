"""构建当前平台的安装包（Nuitka 编译成本机代码 + 平台安装器）。Nuitka 不能交叉编译：三个平台各在本平台构建，
CI 见 .github/workflows/desktop.yml。

  uv run --extra desktop --extra step --group build python packaging/build.py            # 编译 + 自检 + 打安装包
  uv run --extra desktop --extra step --group build python packaging/build.py --no-installer
  （Windows 另加 --extra windows。CADMCP_BUILD_JOBS 限制编译并行数。）

产物在 dist/：
  Windows  CadMCP-<版本>-windows-x64-setup.exe（Inno Setup，需已安装 ISCC）
  macOS    CadMCP-<版本>-macos-<arch>.dmg
  Linux    cadmcp_<版本>_amd64.deb"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packaging"
BUILD = ROOT / "build" / "nuitka"
DIST = ROOT / "dist"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
COMPANY = os.environ.get("CADMCP_COMPANY", "CadMCP")
# 可执行文件名：macOS / Linux 不能叫 CadMCP——与数据目录 cadmcp 只差大小写，在不区分大小写的文件系统上冲突
EXE = "CadMCP" if sys.platform == "win32" else "CadMCPApp"

MFC_MODULES = ("win32ui", "win32uiole", "dde", "pywin")


def run(cmd: list[str], **kw) -> None:
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def data_args() -> list[str]:
    """随包数据的 Nuitka 参数。Nuitka 默认不把 .py 当数据：能力模板的 sizing.py 要靠带 .py 的过滤模式单独列出，
    运行时由 registry.modules 按源码读入执行（它们 import 的模块须在 cadmcp 包内或已被主程序用到）。"""
    skill = ROOT / "skills" / "mechanical-drawing"
    skill_dest = "cadmcp/data/skills/mechanical-drawing"
    skill_files = [skill / "SKILL.md", *sorted((skill / "references").glob("*.md")),
                   *sorted((skill / "scripts").glob("*.py"))]
    return ["--include-package-data=cadmcp", "--include-package-data=cadmcp:data/modules/*/sizing.py",
            "--include-package-data=cadmcp:adapters/freecad/*.py",  # 由 FreeCAD 自带的 Python 按文件运行（STEP 交付复核）
            *(f"--include-data-files={path}={skill_dest}/{path.relative_to(skill).as_posix()}" for path in skill_files)]


def dependency_args(platform_name: str = sys.platform) -> list[str]:
    """延迟导入、Nuitka 不一定能自己发现完整的依赖。OCP 的动态库随包单独放置（LGPL：用户可替换）。"""
    args = ["--include-package=cadmcp", "--include-package=uvicorn", "--include-package=OCP", "--include-package=xlrd"]
    if platform_name == "win32":
        args += ["--include-package=win32com", "--include-package=creopyson",
                 "--include-module=pythoncom", "--include-module=pywintypes", "--include-module=win32api",
                 "--include-module=win32con", "--include-module=win32process",
                 # pywin32 的 MFC 界面模块程序用不到，却会把 mfc140u.dll 带进安装包
                 *(f"--nofollow-import-to={name}" for name in MFC_MODULES), "--noinclude-dlls=mfc*.dll"]
    return args


def metadata_args() -> list[str]:
    """这些库以字节码随包，运行时会查自己的版本号或入口点，要带上它们的包信息（只能列实际随包的库）。"""
    names = ("click", "httpcore2", "httpx2", "jsonschema", "opentelemetry-api", "pydantic")
    return [f"--include-distribution-metadata={n}" for n in names]


def license_args() -> list[str]:
    files = [(ROOT / "LICENSE", "LICENSE.txt"), (ROOT / "THIRD_PARTY_NOTICES.md", "THIRD_PARTY_NOTICES.md"),
             *((p, f"licenses/{p.name}") for p in sorted((PKG / "licenses").glob("*.txt")))]
    return [f"--include-data-files={source}={dest}" for source, dest in files]


def require_dependencies() -> None:
    names = ["OCP", "PySide6", "xlrd", *(["win32com", "creopyson"] if sys.platform == "win32" else [])]
    if missing := [n for n in names if importlib.util.find_spec(n) is None]:
        extra = " --extra windows" if sys.platform == "win32" else ""
        raise SystemExit(f"缺少打包依赖 {', '.join(missing)}：先运行 uv sync --extra desktop --extra step{extra} --group build")


def console_copy(exe: Path, target: Path) -> None:
    """复制主程序并把 PE 子系统从图形界面改成控制台：cmd / PowerShell 会等它结束，交互输入正常。
    代价是主程序在安装包里存两份（超出 LZMA 字典范围，固实压缩去不了重）。要做代码签名时须在本步之后两个都签。"""
    data = bytearray(exe.read_bytes())
    header = struct.unpack_from("<I", data, 0x3C)[0] if data[:2] == b"MZ" else 0
    if not header or data[header:header + 4] != b"PE\0\0":
        raise SystemExit(f"{exe} 不是 Windows 可执行文件")
    optional = header + 24  # PE 签名 4 字节 + COFF 头 20 字节
    magic, subsystem = struct.unpack_from("<H", data, optional)[0], struct.unpack_from("<H", data, optional + 68)[0]
    if magic not in (0x10B, 0x20B) or subsystem not in (2, 3):
        raise SystemExit(f"{exe} 的 PE 头无法识别（magic {magic:#x}，subsystem {subsystem}）")
    struct.pack_into("<I", data, optional + 64, 0)  # 校验和（用户态程序不校验）
    struct.pack_into("<H", data, optional + 68, 3)  # IMAGE_SUBSYSTEM_WINDOWS_CUI
    target.write_bytes(data)


def rename_dotted_libs(package: Path) -> None:
    """macOS：codesign 把应用里名字带点的目录（ortools/.libs）当成嵌套程序包而拒签。编译前在打包环境里改名为 libs，
    并改掉各文件的动态库搜索路径，再重新临时签名（改过的文件原签名失效，系统会拒绝加载）。已改过则跳过。"""
    old = package / ".libs"
    if not old.is_dir():
        return
    old.rename(package / "libs")
    for f in sorted([*package.rglob("*.so"), *package.rglob("*.dylib")]):
        if f.is_symlink():
            continue
        load = subprocess.run(["otool", "-l", str(f)], check=True, capture_output=True, text=True, encoding="utf-8").stdout
        paths = {line.split()[1] for line in load.splitlines() if line.split()[:1] == ["path"] and "/.libs" in line}
        if paths:
            edits = [x for old_path in sorted(paths) for x in ("-rpath", old_path, old_path.replace("/.libs", "/libs"))]
            subprocess.run(["install_name_tool", *edits, str(f)], check=True, capture_output=True)
            subprocess.run(["codesign", "-s", "-", "--force", str(f)], check=True, capture_output=True)


def reject_mfc(out: Path) -> None:
    """用户电脑安装时在 mfc140u.dll 上报过错：确认安装包里没有它，也没有依赖它的模块。"""
    names = {f"{name}.pyd" for name in MFC_MODULES}
    if found := sorted(p.name for p in out.rglob("*") if p.name.lower() in names or
                       (p.name.lower().startswith("mfc") and p.suffix.lower() == ".dll")):
        raise SystemExit(f"安装包里混入了 MFC 文件：{', '.join(found)}")


def nuitka() -> Path:
    """编译，返回产物（Windows/Linux：standalone 目录；macOS：CadMCP.app）。"""
    require_dependencies()
    if sys.platform == "darwin":
        rename_dotted_libs(Path(importlib.util.find_spec("ortools").origin).parent)
    run([sys.executable, PKG / "make_icons.py"])
    cmd = [sys.executable, "-m", "nuitka", "--assume-yes-for-downloads", f"--output-dir={BUILD}",
           f"--output-filename={EXE}", "--enable-plugin=pyside6",
           f"--user-plugin={PKG / 'nuitka_bytecode.py'}",
           *dependency_args(), *metadata_args(), *data_args(), *license_args(), f"--report={BUILD / 'report.xml'}",
           *([f"--jobs={jobs}"] if (jobs := os.environ.get("CADMCP_BUILD_JOBS")) else []),
           "--nofollow-import-to=pytest,nuitka,*.tests",  # 不要加 no_docstrings：MCP 工具说明就是函数的 docstring
           f"--product-name=CadMCP", f"--company-name={COMPANY}", f"--file-version={VERSION}",
           f"--product-version={VERSION}", "--file-description=CadMCP"]
    if sys.platform == "win32":
        cmd += ["--mode=standalone", "--windows-console-mode=attach",  # 双击无黑框；客户端以管道启动 serve --stdio 照常收发
                f"--windows-icon-from-ico={PKG / 'assets' / 'icon.ico'}"]
    elif sys.platform == "darwin":
        cmd += ["--mode=app", "--macos-app-name=CadMCP", f"--macos-app-version={VERSION}",
                f"--macos-app-icon={PKG / 'assets' / 'icon.icns'}"]
    else:
        cmd += ["--mode=standalone", f"--linux-icon={PKG / 'assets' / 'icon.png'}"]
    run(cmd + [PKG / "launcher.py"])
    out = BUILD / ("launcher.app" if sys.platform == "darwin" else "launcher.dist")
    if sys.platform == "win32":
        reject_mfc(out)
        console_copy(out / f"{EXE}.exe", out / "cadmcp-cli.exe")
    if sys.platform == "darwin":
        app = BUILD / "CadMCP.app"
        if app.exists():
            shutil.rmtree(app)
        out.rename(app)
        return app
    return out


def _isolated(home: str) -> dict[str, str]:
    """冒烟用的环境：配置和工作区都落在临时目录，不碰本机用户数据。"""
    node = Path(home) / "node.yaml"
    node.write_text("workers:\n  - { id: mock-sw2024, adapter: mock, cad: solidworks, version: '2024' }\n",
                    encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("CADMCP_")}
    return env | {"HOME": home, "USERPROFILE": home, "APPDATA": str(Path(home) / "AppData"),
                  "XDG_CONFIG_HOME": str(Path(home) / "config"), "CADMCP_NODE_CONFIG": str(node)}


def smoke(binary: Path) -> None:
    """编译产物验收。不需要授权：自检、无授权时拒绝启动服务。设了 CADMCP_LICENSE 再以 stdio 走一遍设计项目流程。"""
    console = binary.with_name("cadmcp-cli.exe") if sys.platform == "win32" else binary
    with tempfile.TemporaryDirectory(prefix="cadmcp-smoke-") as home:
        env = _isolated(home)
        for exe in dict.fromkeys((console, binary)):  # Windows：控制台入口和图形入口都要能经管道输出
            run([exe, "selftest"], env=env, timeout=600)
        refused = subprocess.run([str(console), "serve", "--stdio"], env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=600)
        if refused.returncode == 0:
            raise SystemExit("打包程序在没有授权时启动了服务")
        print("无授权拒绝启动：通过")
        if key := os.environ.get("CADMCP_LICENSE"):
            run([sys.executable, PKG / "smoke_stdio.py", binary], env=env | {"CADMCP_LICENSE": key}, timeout=1800)
        else:
            print("未设置 CADMCP_LICENSE：没有做 stdio 服务冒烟（打包程序无授权拒绝启动服务）")


def hash_list(out: Path, target: Path) -> Path:
    """安装包里每个文件的 SHA-256（相对路径=摘要）：覆盖安装时，被占用而内容没变的文件据此跳过。"""
    rows = [f"{str(p.relative_to(out)).replace('/', chr(92))}={hashlib.sha256(p.read_bytes()).hexdigest()}"
            for p in sorted(out.rglob("*")) if p.is_file()]
    target.write_text("\n".join(rows) + "\n", encoding="utf-8-sig")  # Inno 靠 BOM 认 UTF-8
    return target


def installer(out: Path) -> None:
    DIST.mkdir(exist_ok=True)
    arch = {"x86_64": "x64", "AMD64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
    if sys.platform == "win32":
        iscc = shutil.which("ISCC") or r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
        run([iscc, f"/DAppVersion={VERSION}", f"/DSourceDir={out}", f"/DOutputDir={DIST}", f"/DCompany={COMPANY}",
             f"/DHashFile={hash_list(out, BUILD / 'files.sha256')}",
             f"/DIconFile={PKG / 'assets' / 'icon.ico'}", f"/DLicenseFile={ROOT / 'LICENSE'}",
             PKG / "windows" / "cadmcp.iss"])
        if os.environ.get("GITHUB_ACTIONS"):  # 会真的安装和卸载，只在打包机上做，不碰开发者电脑
            run([sys.executable, PKG / "smoke_install.py", DIST / f"CadMCP-{VERSION}-windows-x64-setup.exe"], timeout=1800)
    elif sys.platform == "darwin":
        stage = BUILD / "dmg"
        if stage.exists():
            shutil.rmtree(stage)
        stage.mkdir()
        run(["ditto", out, stage / "CadMCP.app"])
        (stage / "Applications").symlink_to("/Applications")
        dmg = DIST / f"CadMCP-{VERSION}-macos-{arch}.dmg"
        dmg.unlink(missing_ok=True)
        run(["hdiutil", "create", "-volname", "CadMCP", "-srcfolder", stage, "-ov", "-format", "UDZO", dmg])
    else:
        deb = BUILD / "deb"
        if deb.exists():
            shutil.rmtree(deb)
        shutil.copytree(out, deb / "opt" / "cadmcp")
        (deb / "usr" / "bin").mkdir(parents=True)
        (deb / "usr" / "bin" / "cadmcp").symlink_to(f"/opt/cadmcp/{EXE}")
        apps = deb / "usr" / "share" / "applications"
        apps.mkdir(parents=True)
        shutil.copy(PKG / "linux" / "cadmcp.desktop", apps / "cadmcp.desktop")
        icons = deb / "usr" / "share" / "icons" / "hicolor" / "512x512" / "apps"
        icons.mkdir(parents=True)
        shutil.copy(PKG / "assets" / "icon.png", icons / "cadmcp.png")
        (deb / "DEBIAN").mkdir()
        deb_arch = {"x64": "amd64", "arm64": "arm64"}.get(arch, arch)
        (deb / "DEBIAN" / "control").write_text(
            f"Package: cadmcp\nVersion: {VERSION}\nArchitecture: {deb_arch}\nMaintainer: {COMPANY}\n"
            "Section: graphics\nPriority: optional\nDepends: libxcb-cursor0\n"
            "Description: CadMCP - AI driven mechanical CAD modeling and drawings (MCP server, tray app)\n",
            encoding="utf-8")
        # zstd：默认的 xz 要压 6 分钟；能运行本程序的系统（glibc 2.35 起）都认 zstd
        run(["dpkg-deb", "-Zzstd", "--build", "--root-owner-group", deb, DIST / f"cadmcp_{VERSION}_{deb_arch}.deb"])


def main() -> None:
    for stream in (sys.stdout, sys.stderr):  # Windows CI 默认 cp1252，输出中文会报错
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-installer", action="store_true")
    ap.add_argument("--skip-compile", action="store_true", help="沿用 build/nuitka 里已编译的产物")
    a = ap.parse_args()
    if a.skip_compile:
        out = BUILD / ("CadMCP.app" if sys.platform == "darwin" else "launcher.dist")
    else:
        out = nuitka()
    binary = (out / "Contents" / "MacOS" / EXE) if sys.platform == "darwin" else \
        (out / ("CadMCP.exe" if sys.platform == "win32" else EXE))
    smoke(binary)
    if not a.no_installer:
        installer(out)
    print("done:", out)


if __name__ == "__main__":
    main()
