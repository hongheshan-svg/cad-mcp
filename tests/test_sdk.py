"""适配器 SDK：契约测试套件（合格的过、违约的拦）、插件加载（入口点 / 包.模块:类名）、命令行、模板。"""
import sys
from pathlib import Path

import pytest

import cadmcp.sdk as sdk
from cadmcp.adapters.mock import MockAdapter
from cadmcp.cli import main
from cadmcp.errors import CadError
from cadmcp.gateway.service import make_adapter
from cadmcp.sdk import CAPABILITY_UNSUPPORTED, check_adapter

TEMPLATE = Path(__file__).resolve().parents[1] / "examples" / "adapter_template"


@pytest.fixture
def template(monkeypatch):
    monkeypatch.syspath_prepend(str(TEMPLATE / "src"))
    from cadmcp_example_cad.adapter import ExampleCadAdapter
    return ExampleCadAdapter


def test_public_surface():
    for name in sdk.__all__:
        assert hasattr(sdk, name), name
    assert set(sdk.REQUIRED_METHODS) == {"info", "capabilities", "file_version", "build_part", "build_assembly",
                                         "build_drawing", "open", "regenerate", "export"}
    assert "inspect" in sdk.OPTIONAL_METHODS and "learn_survey" in sdk.OPTIONAL_METHODS


def test_mock_and_template_pass(tmp_path, template):
    r = check_adapter(lambda: MockAdapter("solidworks", "2024"), tmp_path / "m")
    assert r.ok, r.text()
    passed = {c["name"] for c in r.checks if c["status"] == "pass"}
    assert {"build_part.extrude：建模", "build_drawing：建模", "inspect() 统一文档模型", "export.svg：导出"} <= passed
    assert "build_part.extrude：建模" in r.exercised and "支持 " in r.summary()


def test_template_fails_only_minimum(tmp_path, template):
    """模板什么都没实现：声明与行为一致，但未达接入最低要求（零件建模 + 出图），判为不合格。"""
    r = check_adapter(lambda: template("1.0"), tmp_path)
    assert not r.ok and r.supported == [] and r.exercised == []
    assert {c["name"] for c in r.failures} == {"接入最低要求", "最低要求实际跑通"}, r.text()
    assert "零件建模" in r.failures[0]["detail"]


class _LiesAboutStep(MockAdapter):
    def capabilities(self):
        return super().capabilities() | {"export.step": "full"}


class _SilentlyBuilds(MockAdapter):
    def capabilities(self):
        return super().capabilities() | {"build_part.shaft": "none"}


class _JunkVersion(MockAdapter):
    def file_version(self, path):
        return self.cad, self.version  # 什么文件都认


class _OddCapability(MockAdapter):
    def capabilities(self):
        return super().capabilities() | {"teleport": "full", "export.dxf": "yes"}


class _BadInspect(MockAdapter):
    def capabilities(self):
        return super().capabilities() | {"set_parameters_existing": "full"}

    def inspect(self, path):
        raise CadError(CAPABILITY_UNSUPPORTED, "not yet")


@pytest.mark.parametrize("cls, check, words", [
    (_LiesAboutStep, "export.step：导出", "CAPABILITY_UNSUPPORTED"),
    (_SilentlyBuilds, "build_part.shaft：建模", "却执行成功"),
    (_JunkVersion, "file_version() 不认识的文件返回 None", "返回 None"),
    (_OddCapability, "capabilities() 声明", "未知能力项"),
    (_BadInspect, "inspect() 统一文档模型", "not yet"),
])
def test_violations_are_caught(tmp_path, cls, check, words):
    r = check_adapter(lambda: cls("solidworks", "2024"), tmp_path)
    assert not r.ok
    failed = {c["name"]: c["detail"] for c in r.failures}
    assert check in failed and words in failed[check], r.text()


def test_static_only(tmp_path):
    r = check_adapter(lambda: MockAdapter("creo", "10.0"), tmp_path, deep=False)
    assert r.ok and not any("建模" in c["name"] for c in r.checks)


def test_plugin_loading(monkeypatch, template):
    a = make_adapter({"adapter": "cadmcp_example_cad.adapter:ExampleCadAdapter", "version": "2.0", "options": {"x": 1}})
    assert isinstance(a, template) and a.version == "2.0" and a.options == {"x": 1}

    class EP:
        name = "example-cad"

        def load(self):
            return template
    monkeypatch.setattr("cadmcp.sdk.plugins.entry_points", lambda group: [EP()] if group == sdk.ENTRY_POINT_GROUP else [])
    assert isinstance(make_adapter({"adapter": "example-cad", "version": "1"}), template)
    with pytest.raises(CadError) as e:
        make_adapter({"adapter": "nope", "version": "1"})
    assert e.value.code == "TARGET_UNAVAILABLE" and "example-cad" in e.value.hint
    with pytest.raises(CadError):
        make_adapter({"adapter": "cadmcp.errors:CadError", "version": "1"})  # 不是 CadAdapter 子类


def test_cli_check(tmp_path, template, capsys):
    assert main(["adapter", "check", "cadmcp_example_cad.adapter:ExampleCadAdapter", "--version", "1.0",
                 "--workdir", str(tmp_path)]) == 1  # 模板未达最低要求
    assert "未通过" in capsys.readouterr().out
    assert main(["adapter", "check", "cadmcp.adapters.mock:MockAdapter", "--version", "solidworks",
                 "--workdir", str(tmp_path / "m"), "--json"]) == 0  # MockAdapter(cad, version) 位置参数：仅作冒烟
    assert main(["adapter", "check", "no.such.module:X"]) == 2


def test_template_contract_test_runs(tmp_path, template):
    """模板自带的测试能跑起来，且在实现零件建模和出图之前如实失败。"""
    sys.path.insert(0, str(TEMPLATE / "tests"))
    try:
        import test_contract
        with pytest.raises(AssertionError, match="最低要求"):
            test_contract.test_contract(tmp_path)
    finally:
        sys.path.remove(str(TEMPLATE / "tests"))
