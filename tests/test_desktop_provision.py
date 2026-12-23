"""安装版首次运行的配置生成、程序路径和工具目录设置。"""
import sys
from pathlib import Path

import pytest
import yaml

from cadmcp import licensing
from cadmcp.desktop import core, provision
from cadmcp.design.store import design_root
from cadmcp.errors import CadError
from cadmcp.policy import Policy


@pytest.fixture()
def cfgdir(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "config_dir", lambda: tmp_path / "cfg")
    return tmp_path / "cfg"


def ensure(tmp_path, settings, versions):
    return provision.ensure_config(settings, directory=tmp_path / "cfg", root=tmp_path / "data", versions=versions)


def test_detects_registered_versions_newest_first():
    found = provision.detect_solidworks(lambda progid: progid.endswith((".30", ".32")))
    assert found == ["2024", "2022"]
    assert provision.detect_solidworks(lambda progid: False) == []


def test_first_run_writes_solidworks_target_and_readable_inputs(tmp_path, cfgdir):
    s = core.Settings()
    node = ensure(tmp_path, s, ["2024", "2022"])
    cfg = yaml.safe_load(node.read_text(encoding="utf-8"))
    assert [(w["id"], w["adapter"], w["version"]) for w in cfg["workers"]] == [("sw2024", "solidworks", "2024")]
    assert core.Settings.load().node_config == str(node)
    policy = Policy.load(cfg["policy"], cfg["workspace_root"])
    policy.check_read(tmp_path / "data" / "inputs" / "product.step")
    with pytest.raises(CadError):
        policy.check_read(tmp_path / "data" / "elsewhere.step")
    assert design_root(cfg, policy.workspace_root) == (tmp_path / "data" / "design").resolve()


def test_user_edits_survive_and_mock_config_upgrades_when_solidworks_appears(tmp_path, cfgdir):
    s = core.Settings()
    node = ensure(tmp_path, s, [])
    assert yaml.safe_load(node.read_text(encoding="utf-8"))["workers"][0]["adapter"] == "mock"
    ensure(tmp_path, s, ["2025"])
    assert yaml.safe_load(node.read_text(encoding="utf-8"))["workers"][0]["id"] == "sw2025"
    edited = node.read_text(encoding="utf-8") + "# 公司模板\n"
    node.write_text(edited, encoding="utf-8")
    policy = tmp_path / "cfg" / "policy.yaml"
    policy.write_text("read_allow: ['D:/lib']\n", encoding="utf-8")
    ensure(tmp_path, s, ["2026"])
    assert node.read_text(encoding="utf-8") == edited and "D:/lib" in policy.read_text(encoding="utf-8")
    own = core.Settings(node_config=str(tmp_path / "mine.yaml"))
    assert ensure(tmp_path, own, ["2024"]) == tmp_path / "mine.yaml" and own.node_config.endswith("mine.yaml")


def test_installed_client_configs_use_the_real_program_and_core_tools(cfgdir, monkeypatch):
    """Nuitka 编译后 sys.executable 指向不存在的 python：接入配置必须用真实的程序路径。"""
    monkeypatch.setattr(core, "is_packaged", lambda: True)
    monkeypatch.setattr(core, "app_executable", lambda: "C:/Program Files/CadMCP/CadMCP.exe")
    s = core.Settings(client_mode="stdio")
    assert core.stdio_command(s) == ["C:/Program Files/CadMCP/CadMCP.exe", "serve", "--stdio", "--tool-profile", "core"]
    assert core._launch_command() == ["C:/Program Files/CadMCP/CadMCP.exe"]
    s.tool_profile = "full"
    assert core.stdio_command(s)[-2:] == ["serve", "--stdio"]


def test_program_path_is_this_process():
    assert core.program_path().resolve() == Path(sys.executable).resolve() or core.program_path().is_file()


def test_packaged_cli_defaults_to_local_config(tmp_path, cfgdir, monkeypatch):
    from cadmcp.desktop import app

    for name in ("CADMCP_NODE_CONFIG", "CADMCP_WORKSPACE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(app.provision, "prepare_com_cache", lambda: None)
    monkeypatch.setattr(app.provision, "config_dir", lambda: cfgdir)
    monkeypatch.setattr(app.provision, "data_dir", lambda: tmp_path / "data")
    import os

    app._prepare_packaged(["CadMCP", "selftest"])
    assert "CADMCP_NODE_CONFIG" not in os.environ and not cfgdir.exists()
    app._prepare_packaged(["CadMCP", "serve", "--stdio"])
    assert os.environ["CADMCP_NODE_CONFIG"] == str(cfgdir / "node.yaml")
    monkeypatch.delenv("CADMCP_NODE_CONFIG")


def test_packaged_app_still_requires_a_license(tmp_path, monkeypatch):
    monkeypatch.setattr(licensing, "is_packaged", lambda: True)
    monkeypatch.delenv("CADMCP_LICENSE", raising=False)
    monkeypatch.setenv("CADMCP_LICENSE_FILE", str(tmp_path / "none"))
    with pytest.raises(SystemExit, match="未激活"):
        licensing.require()


def test_console_entry_never_opens_the_window(monkeypatch, tmp_path):
    """开始菜单的命令行快捷方式跑 --help：控制台入口必须走命令行，主程序才开界面。"""
    from cadmcp.desktop import app

    calls = []
    monkeypatch.setattr(app.licensing, "is_packaged", lambda: True)
    monkeypatch.setattr(app, "_prepare_packaged", lambda argv: None)
    monkeypatch.setattr(app, "run_gui", lambda argv: calls.append("gui") or 0)
    monkeypatch.setattr("cadmcp.cli.main", lambda argv: calls.append(argv) or 0)
    monkeypatch.setattr(app, "program_path", lambda: tmp_path / "cadmcp-cli.exe")
    app.main(["cadmcp-cli", "--help"])
    monkeypatch.setattr(app, "program_path", lambda: tmp_path / "CadMCP.exe")
    app.main(["CadMCP", "--minimized"])
    assert calls == [["--help"], "gui"]


def test_upgraded_solidworks_updates_an_untouched_config(tmp_path):
    from types import SimpleNamespace

    settings = SimpleNamespace(node_config="", save=lambda: None)
    run = lambda versions: provision.ensure_config(settings, directory=tmp_path, root=tmp_path / "data", versions=versions)  # noqa: E731
    node = run(["2024", "2023"])
    run(["2025", "2024"])
    assert "version: '2024'" in node.read_text(encoding="utf-8")  # 旧版还在：可能是用户的选择
    run(["2025"])
    assert "version: '2025'" in node.read_text(encoding="utf-8")
    node.write_text(node.read_text(encoding="utf-8") + "# 我的备注\n", encoding="utf-8")
    run(["2026"])
    assert "version: '2025'" in node.read_text(encoding="utf-8")


def test_unsupported_solidworks_is_recognised():
    assert provision.unsupported_solidworks(lambda p: p == "SldWorks.Application.35")
    assert not provision.unsupported_solidworks(lambda p: p == "SldWorks.Application.32")
