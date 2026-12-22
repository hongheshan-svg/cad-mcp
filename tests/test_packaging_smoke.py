"""打包脚本依赖 tests/ 里的文件：引用的文件要在，冒烟流程对源码方式也要能跑通（授权码只在 __main__ 里要求）。"""
import ast
import importlib.util
import re
import sys
from pathlib import Path

import anyio
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = sorted((ROOT / "packaging").rglob("*.py"))


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_packaging_references_exist(script):
    source = script.read_text(encoding="utf-8")
    missing = [ref for ref in re.findall(r"tests/[\w/]+\.\w+", source) if not (ROOT / ref).is_file()]
    if '"tests"' in source:  # 脚本把 tests/ 加进了 sys.path，导入的模块也要能找到
        nodes = list(ast.walk(ast.parse(source)))
        names = [a.name for n in nodes if isinstance(n, ast.Import) for a in n.names]
        names += [n.module for n in nodes if isinstance(n, ast.ImportFrom) and not n.level]
        missing += [name for name in names if name.partition(".")[0] not in sys.stdlib_module_names
                    and not (ROOT / "tests" / f"{name}.py").is_file()
                    and importlib.util.find_spec(name.partition(".")[0]) is None]
    assert not missing, f"{script.name} 引用了不存在的文件或模块：{missing}"


def test_smoke_flow_runs_against_source(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    monkeypatch.setattr(sys, "path", list(sys.path))  # 冒烟脚本会改 sys.path
    spec = importlib.util.spec_from_file_location("smoke_stdio", ROOT / "packaging" / "smoke_stdio.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    anyio.run(script.smoke, [sys.executable, "-m", "cadmcp.cli"], tmp_path.resolve())
