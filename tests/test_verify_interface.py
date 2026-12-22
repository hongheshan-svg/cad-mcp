"""真机验证脚本 scripts/win/verify_interface.py 在模拟目标上能跑通（保证给 Codex 的脚本本身没坏）。"""
import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "win" / "verify_interface.py"


def test_verify_interface_on_mock(tmp_path):
    spec = importlib.util.spec_from_file_location("verify_interface", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main(["--workspace", str(tmp_path / "ws"), "--output", str(tmp_path / "out")]) == 0
    report = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    steps = {s["name"]: s["status"] for s in report["steps"]}
    assert steps["适配器契约测试"] == "pass" and steps["REST：cad_doc_structure 装配组成"] == "pass"
    assert "✔" in (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
