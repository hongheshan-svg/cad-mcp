"""scripts/win/acceptance.py 在模拟目标上完整跑一遍（真实的 stdio 服务进程）。

签署照现有测试的做法模拟工程师的交互终端（走命令行 design approve，没有绕过途径）。"""
import builtins
import getpass
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from cadmcp import cli

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("win_acceptance", ROOT / "scripts" / "win" / "acceptance.py")
acceptance = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acceptance)


class _Terminal:
    def __init__(self, stream):
        self.stream = stream

    def isatty(self):
        return True

    def __getattr__(self, name):
        return getattr(self.stream, name)


def _engineer(prompt):
    if token := re.search(r"请输入 (\w{8})", prompt):
        return token[1]
    return "测试理由" if "理由" in prompt else "接受"


def _sign(message):
    """按脚本打印的命令签署。"""
    found = re.search(r'design approve (\w+) (\w+) --by <你的姓名> --node-config "(.+?)"', message)
    assert found, message
    project, gate, node = found.groups()
    old = sys.stdin, sys.stdout, builtins.input
    sys.stdin, sys.stdout, builtins.input = _Terminal(sys.stdin), _Terminal(sys.stdout), _engineer
    try:
        assert cli.main(["design", "approve", project, gate, "--by", "张工", "--node-config", node]) == 0
    finally:
        sys.stdin, sys.stdout, builtins.input = old
    return ""


def _evidence(folder):
    return json.loads((folder / "evidence" / "evidence.json").read_text(encoding="utf-8"))


def test_full_flow_on_mock(tmp_path):
    pytest.importorskip("OCP")
    asked = []

    def sign(message):
        asked.append(re.search(r"design approve \w+ (\w+)", message)[1])
        return _sign(message)

    code = acceptance.main(["--mock", "--output", str(tmp_path)], pause=sign)
    data = _evidence(tmp_path)
    checks = {c["item"]: c for c in data["checks"]}
    assert not data.get("stopped"), data["stopped"]
    assert [c for c in data["checks"] if c["result"] == "失败"] == []
    assert asked == ["requirements", "concept", "drawings"]  # 三次签署都停下来等人
    tools = [s["tool"] for s in data["steps"]]
    assert tools.index("cad_check_interference") < tools.index("cad_prepare_review") < tools.index("cad_change_commit")
    assert checks["图纸签署门"]["result"] == "通过"
    # 模拟目标的几何、干涉、图纸复核都不是实测：只能是未决，不能算通过
    assert code == 2 and data["verdict"] == "未决" and data["real_cad"] is False
    assert checks["建模：Frame_Bottom 体积 mm3"]["result"] == "未决"
    assert abs(checks["建模：Frame_Bottom 质量 kg"]["delta"]) < 0.01
    assert checks["重开后：Frame_Post 质量 kg"]["result"] == "未决"
    assert checks["Frame_Support 干涉"]["result"] == "未决"
    assert checks["产品体积 mm3"]["result"] == checks["提交门禁"]["result"] == "通过"
    assert checks["工作量统计（本项目新做零件/装配/图纸）"]["actual"] == {"part": 3, "assembly": 1, "drawing": 4}
    assert checks["图纸张数"]["actual"] == 4 and data["release"]["files"]["change_report.json"]
    # 模拟目标不支持原生图纸复核，发布版也恢复不了（改为复制发布文件读回）；其余每一步都成功
    assert [s["tool"] for s in data["steps"] if s["status"] != "ok"] == ["cad_verify_drawing"] * 4 + ["cad_change_begin"]
    assert checks["从发布版恢复模型和图纸"]["result"] == "未决"
    assert all(s["seconds"] >= 0 for s in data["steps"])
    text = (tmp_path / "evidence" / "evidence.json").read_text(encoding="utf-8")
    assert str(tmp_path) not in text and str(Path.home()) not in text and "张工" not in text
    assert getpass.getuser().lower() not in text.lower()
    for line in (tmp_path / "evidence" / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ")
        assert hashlib.sha256((tmp_path / "evidence" / name).read_bytes()).hexdigest() == digest


@pytest.mark.parametrize("pause", [lambda message: "q", lambda message: (_ for _ in ()).throw(EOFError())],
                         ids=["quit", "no-terminal"])
def test_stops_at_unsigned_gate_and_keeps_scene(tmp_path, pause):
    assert acceptance.main(["--mock", "--output", str(tmp_path)], pause=pause) == 1
    data = _evidence(tmp_path)
    assert data["verdict"] == "失败" and data["stopped"]
    assert [s["tool"] for s in data["steps"]] == ["cad_project_begin", "cad_project_put"]
    assert (tmp_path / "design" / data["project"]).is_dir()


def test_pressing_enter_without_signing_does_not_continue(tmp_path):
    answers = iter(["", "q"])
    assert acceptance.main(["--mock", "--output", str(tmp_path)], pause=lambda message: next(answers)) == 1
    tools = [s["tool"] for s in _evidence(tmp_path)["steps"]]
    assert tools == ["cad_project_begin", "cad_project_put", "cad_project_get"]


def test_unsigned_drawings_block_release_and_resume_keeps_earlier_signatures(tmp_path, capsys):
    pytest.importorskip("OCP")

    def first(message):
        gate = re.search(r"design approve \w+ (\w+)", message)[1]
        if gate != "drawings":
            return _sign(message)
        return next(answers)

    answers = iter(["", "q"])  # 没签就按回车，再退出
    assert acceptance.main(["--mock", "--output", str(tmp_path)], pause=first) == 1
    data = _evidence(tmp_path)
    assert "cad_change_commit" not in [s["tool"] for s in data["steps"]]
    out = capsys.readouterr().out
    assert "图纸门还没有签" in out and f"--resume {data['project']}" in out

    asked = []

    def again(message):
        asked.append(re.search(r"design approve \w+ (\w+)", message)[1])
        return _sign(message)

    assert acceptance.main(["--mock", "--output", str(tmp_path), "--resume", data["project"]], pause=again) == 2
    resumed = _evidence(tmp_path)
    assert not resumed.get("stopped"), resumed["stopped"]
    assert resumed["project"] == data["project"] and asked == ["drawings"]
    assert {c["item"]: c["result"] for c in resumed["checks"]}["图纸签署门"] == "通过"


def test_interference_stops_instead_of_writing_exemptions():
    acceptance.require_no_interference("A", {"release_record": {"hits": []}})
    hit = {"components": ["Post-1", "Plate-1"], "volume_mm3": 12.5}
    with pytest.raises(acceptance.Stopped, match="Post-1 与 Plate-1 重叠 12.5"):
        acceptance.require_no_interference("A", {"release_record": {"hits": [hit]}})


def test_scrubber_removes_paths_and_names(tmp_path):
    clean = acceptance.scrubber({"工作区": tmp_path})
    out = json.dumps(clean({"a": f"{tmp_path}/x.prt 和 C:\\Users\\someone\\y.SLDPRT，用户 {getpass.getuser()}"}),
                     ensure_ascii=False)
    assert "<工作区>/x.prt" in out and "y.SLDPRT" in out
    assert "abcdefgh123" not in clean("连接 http://127.0.0.1:8765/mcp/abcdefgh123 失败")
    assert "someone" not in out and getpass.getuser() not in out and str(tmp_path) not in out
