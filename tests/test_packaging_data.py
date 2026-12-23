"""桌面包随包数据：Nuitka 不把 .py 当数据，data 下的 .py 必须由带 .py 的过滤模式显式列出。"""
import json
import os
import runpy
import struct
import subprocess
import sys
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_every_python_data_file_is_listed_for_nuitka():
    args = runpy.run_path(str(ROOT / "packaging" / "build.py"), run_name="build")["data_args"]()
    prefix = "--include-package-data=cadmcp:"
    patterns = [a.removeprefix(prefix) for a in args if a.startswith(prefix)]
    package = ROOT / "src" / "cadmcp"
    scripts = [p.relative_to(package).as_posix() for p in (package / "data").rglob("*.py")
               if p.name != "__init__.py" and "__pycache__" not in p.parts]
    assert scripts
    assert not [name for name in scripts if not any(fnmatch(name, pattern) for pattern in patterns)]
    assert "--include-package-data=cadmcp" in args


def test_skill_files_are_listed_for_nuitka():
    args = runpy.run_path(str(ROOT / "packaging" / "build.py"), run_name="build")["data_args"]()
    listed = {Path(a.split("=")[1]) for a in args if a.startswith("--include-data-files=")}
    skill = ROOT / "skills" / "mechanical-drawing"
    assert listed == {p for p in skill.rglob("*") if p.is_file() and "__pycache__" not in p.parts}


def build_module():
    return runpy.run_path(str(ROOT / "packaging" / "build.py"), run_name="build")


def test_step_reader_and_com_support_are_packaged():
    build = build_module()
    for name in ("OCP", "xlrd"):
        assert f"--include-package={name}" in build["dependency_args"]("darwin")
    windows = build["dependency_args"]("win32")
    for name in ("OCP", "win32com", "creopyson"):
        assert f"--include-package={name}" in windows
    assert "--include-module=pythoncom" in windows
    assert "--include-module=pythoncom" not in build["dependency_args"]("linux")


def test_mfc_is_left_out_of_the_windows_package(tmp_path):
    build = build_module()
    windows = build["dependency_args"]("win32")
    for name in ("win32ui", "dde", "pywin"):
        assert f"--nofollow-import-to={name}" in windows
    assert "--noinclude-dlls=mfc*.dll" in windows
    (tmp_path / "win32api.pyd").touch()
    build["reject_mfc"](tmp_path)
    (tmp_path / "mfc140u.dll").touch()
    with pytest.raises(SystemExit, match="mfc140u.dll"):
        build["reject_mfc"](tmp_path)


def test_installer_moves_locked_files_and_only_closes_our_programs():
    script = (ROOT / "packaging" / "windows" / "cadmcp.iss").read_text(encoding="utf-8-sig")
    assert "BeforeInstall: MoveLockedFile" in script and "procedure MoveLockedFile();" in script
    assert "\nCloseApplicationsFilter=*.exe\n" in script and "\nSetupLogging=yes\n" in script
    assert "Check: NeedsCopy" in script and '"{#HashFile}"' in script  # 杀毒软件占住、内容没变的文件跳过


def test_hash_list_covers_every_packaged_file(tmp_path):
    build = runpy.run_path(str(ROOT / "packaging" / "build.py"))
    out = tmp_path / "out"
    (out / "资料").mkdir(parents=True)
    (out / "a.dll").write_bytes(b"abc")
    (out / "资料" / "b.txt").write_bytes(b"")
    rows = build["hash_list"](out, tmp_path / "files.sha256").read_text(encoding="utf-8-sig").splitlines()
    assert rows == ["a.dll=ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
                    "资料\\b.txt=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"]


def test_other_programs_do_not_inherit_our_folder_on_path(monkeypatch, tmp_path):
    from cadmcp import program

    own, other = tmp_path / "CadMCP", tmp_path / "CadMCP-tools"
    path = os.pathsep.join(map(str, (own, own / "PySide6", other)))
    monkeypatch.setenv("PATH", path)
    monkeypatch.setattr(program, "program_path", lambda: own / "CadMCP.exe")
    monkeypatch.setattr(program, "is_packaged", lambda: False)
    assert program.external_env()["PATH"] == path
    monkeypatch.setattr(program, "is_packaged", lambda: True)
    assert program.external_env()["PATH"] == str(other)
    assert os.environ["PATH"] == path


def test_short_names_and_plugin_folders_are_removed_too(monkeypatch, tmp_path):
    """Nuitka 写进 PATH 的是 8.3 短名；这里用符号链接代替，都要解析到同一目录。"""
    from cadmcp import program

    own, alias = tmp_path / "CadMCP", tmp_path / "CADMCP~1"
    own.mkdir()
    try:
        alias.symlink_to(own, target_is_directory=True)
    except OSError:
        pytest.skip("没有建符号链接的权限")
    monkeypatch.setenv("PATH", os.pathsep.join((str(alias), str(tmp_path))))
    monkeypatch.setenv("QT_PLUGIN_PATH", str(alias / "PySide6"))
    monkeypatch.setenv("CADMCP_TEST_TEXT", "CadMCP")
    monkeypatch.setattr(program, "program_path", lambda: own / "CadMCP.exe")
    monkeypatch.setattr(program, "is_packaged", lambda: True)
    env = program.external_env()
    assert env["PATH"] == str(tmp_path) and "QT_PLUGIN_PATH" not in env and env["CADMCP_TEST_TEXT"] == "CadMCP"


def test_freecad_worker_files_are_packaged():
    assert "--include-package-data=cadmcp:adapters/freecad/*.py" in build_module()["data_args"]()


def test_license_texts_and_notices_ship_with_ocp():
    args = build_module()["license_args"]()
    for name in ("LGPL-2.1.txt", "OCCT_LGPL_EXCEPTION.txt", "FreeImage-FIPL-1.0.txt", "LGPL-3.0.txt", "GPL-3.0.txt", "xlrd.txt"):
        assert any(a.endswith(f"=licenses/{name}") for a in args), name
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for word in ("LGPL-2.1", "Open CASCADE", "FreeImage", "FreeImage Public License", "替换动态库", "cadquery-ocp-novtk", "xlrd", "David Giffin"):
        assert word in notices, word


def test_workflow_syncs_step_extra_and_builds_windows_by_default():
    text = (ROOT / ".github" / "workflows" / "desktop.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    on = workflow[True]  # YAML 把键 on 读成 True
    platform = on["workflow_dispatch"]["inputs"]["platform"]
    assert platform["default"] == "windows" and set(platform["options"]) == {"windows", "macos", "linux", "all"}
    assert on["push"] == {"tags": ["v*"]} and workflow["concurrency"]["cancel-in-progress"] is True
    syncs = [line for line in text.splitlines() if "uv sync" in line]
    assert syncs and all(part.count("--extra step") == 1 for line in syncs for part in line.split(";") if "uv sync" in part)


def test_console_entry_only_changes_the_subsystem(tmp_path):
    data = bytearray(512)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 128)
    data[128:132] = b"PE\0\0"
    optional = 128 + 24
    struct.pack_into("<H", data, optional, 0x20B)
    struct.pack_into("<I", data, optional + 64, 12345)
    struct.pack_into("<H", data, optional + 68, 2)
    gui, cli = tmp_path / "CadMCP.exe", tmp_path / "cadmcp-cli.exe"
    gui.write_bytes(data)
    console_copy = build_module()["console_copy"]
    console_copy(gui, cli)
    out = cli.read_bytes()
    assert struct.unpack_from("<H", out, optional + 68)[0] == 3 and gui.read_bytes() == bytes(data)
    assert [i for i, (a, b) in enumerate(zip(data, out)) if a != b and not optional + 64 <= i < optional + 70] == []
    gui.write_bytes(b"not an exe")
    with pytest.raises(SystemExit):
        console_copy(gui, cli)


def test_installer_keeps_user_data_and_cleans_autostart():
    script = (ROOT / "packaging" / "windows" / "cadmcp.iss").read_text(encoding="utf-8-sig")
    code = "\n".join(line for line in script.splitlines() if not line.startswith(";"))
    assert "[UninstallDelete]" not in code and "{userappdata}" not in code and "{%USERPROFILE}" not in code
    assert "AppId={{0552C534-30CA-4110-BF8A-466C03869D3A}" in code
    assert "ValueType: none" in code and "cadmcp-cli.exe" in code
    # 装新版前先卸掉旧版，两种装法都查；开机自启要还原
    assert "UninstallOld(True);\n    UninstallOld(False);\n    if AutoStart then" in code


def test_selftest_passes_from_source():
    """与打包后 cadmcp selftest 是同一套检查。"""
    pytest.importorskip("OCP")
    run = subprocess.run([sys.executable, "-m", "cadmcp.cli", "selftest"], capture_output=True, text=True,
                         encoding="utf-8", env=os.environ | {"PYTHONIOENCODING": "utf-8"}, timeout=600)
    result = json.loads(run.stdout)
    assert run.returncode == 0 and result["ok"], result


def test_docstrings_are_kept_because_they_are_the_tool_descriptions():
    source = (ROOT / "packaging" / "build.py").read_text(encoding="utf-8")
    assert "--python-flag=no_docstrings" not in source


def test_version_matches_pyproject():
    import tomllib

    from cadmcp import __version__
    from cadmcp.gateway.server import mcp
    root = Path(__file__).resolve().parents[1]
    assert __version__ == tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert mcp.version == __version__


def test_launcher_does_not_start_the_program_in_child_processes(monkeypatch):
    """多进程的子进程以别的模块名再导入打包入口，这时不能打开桌面窗口。"""
    from cadmcp.desktop import app

    monkeypatch.setattr(app, "main", lambda: pytest.fail("子进程启动了主程序"))
    runpy.run_path(str(ROOT / "packaging" / "launcher.py"), run_name="__mp_main__")
