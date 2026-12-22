"""SolidWorks 连不上的原因是缺组件或没装时，只有这个目标不可用，服务照常启动。"""
from types import SimpleNamespace

import pytest
import yaml

from cadmcp.adapters.solidworks import adapter, executor
from cadmcp.gateway import cad_owner
from cadmcp.gateway.service import CadService


@pytest.mark.parametrize("error,text", [(ModuleNotFoundError("No module named 'win32com'"), "win32com"),
                                        (executor.OpFailed("type library not found"), "类型库")])
def test_service_starts_without_solidworks_support(tmp_path, monkeypatch, error, text):
    def missing():
        raise error

    monkeypatch.setattr(adapter, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(executor, "load_constants", missing)
    monkeypatch.setattr(cad_owner, "acquire", lambda *a: True)
    cfg = tmp_path / "node.yaml"
    cfg.write_text(yaml.safe_dump({"workers": [{"id": "sw", "adapter": "solidworks", "version": "2024"},
                                               {"id": "m", "adapter": "mock", "cad": "creo", "version": "10.0"}]}), encoding="utf-8")
    svc = CadService.from_config(str(cfg), workspace_root=str(tmp_path / "ws"))
    assert list(svc.targets) == ["m"] and text in svc.target_errors["sw"]
