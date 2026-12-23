"""/cad 命令：装到各 AI 软件的技能目录，不覆盖用户自己的同名技能。"""
import re

import yaml

from cadmcp.desktop import slash_command as slash
from cadmcp.gateway.tool_profile import CORE


def states(home):
    return [p.state for p in slash.status(home)]


def test_install_update_and_refresh(tmp_path):
    (tmp_path / ".claude").mkdir()
    slash.refresh(tmp_path)
    assert states(tmp_path) == ["missing", "missing"]  # 没装过的不擅自装
    assert [p.state for p in slash.install(tmp_path)] == ["installed", "installed"]
    skill = tmp_path / ".agents" / "skills" / "cad" / "SKILL.md"
    assert skill.read_bytes() == (tmp_path / ".claude" / "skills" / "cad" / "SKILL.md").read_bytes()
    skill.write_text(slash.MARK + "\n旧版", encoding="utf-8")
    assert states(tmp_path) == ["outdated", "installed"]
    slash.refresh(tmp_path)
    assert states(tmp_path) == ["installed", "installed"]
    assert not list(tmp_path.rglob("*.tmp"))


def test_users_own_skill_is_left_alone(tmp_path):
    folder = tmp_path / ".agents" / "skills" / "cad"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("我自己写的", encoding="utf-8")
    assert [p.state for p in slash.install(tmp_path)] == ["foreign"]
    slash.refresh(tmp_path)
    assert (folder / "SKILL.md").read_text(encoding="utf-8") == "我自己写的"
    assert [p.name for p in folder.iterdir()] == ["SKILL.md"]


def test_claude_code_is_skipped_when_not_used(tmp_path):
    assert len(slash.install(tmp_path)) == 1 and not (tmp_path / ".claude").exists()


def test_content_is_valid_and_only_names_available_tools():
    header = yaml.safe_load(slash.SKILL.split("---")[1])
    assert header["name"] == "cad" and 0 < len(header["description"]) <= 1024
    assert yaml.safe_load(slash.OPENAI_YAML)["policy"]["allow_implicit_invocation"] is True
    assert set(re.findall(r"cad_[a-z]+(?:_[a-z]+)*", slash.SKILL)) <= CORE
