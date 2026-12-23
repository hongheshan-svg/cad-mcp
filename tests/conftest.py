import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))

from cadmcp.errors import CadError  # noqa: E402
from cadmcp.gateway.service import CadService  # noqa: E402


@pytest.fixture
def svc(tmp_path):
    return CadService.from_config(None, None, str(tmp_path / "ws"))


# 最慢的几个文件，用例互不依赖：--dist loadgroup 时拆给多个进程；其余文件整份留在一个进程里
_SPLIT_FILES = {"test_fuzz_layout.py", "test_registry_modules.py", "test_bom_layout.py", "test_shoulder_gtol.py"}


def pytest_collection_modifyitems(config, items):
    if config.getoption("dist", "no") != "loadgroup" and not hasattr(config, "workerinput"):
        return
    for item in items:
        if item.path.name not in _SPLIT_FILES:
            item.add_marker(pytest.mark.xdist_group(item.path.name))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """OCP 是可选依赖（step）：没装时，直接用到它的用例记为跳过；其他错误照常失败。"""
    try:
        return (yield)
    except ModuleNotFoundError as exc:
        if (exc.name or "").partition(".")[0] == "OCP":
            pytest.skip("没装几何内核 OCP")
        raise


@pytest.fixture(autouse=True)
def _restore_mounted_packs():
    """启动 core 服务会改进程级的项目包挂载状态，用例结束后恢复为全部已安装包。"""
    yield
    from cadmcp import projects

    if projects._mounted is not None:
        projects.mount(None)


# ---- SolidWorks 类型库对账：被执行器的 except Exception 吞掉的 TypelibError 也算失败（见 tests/sw_typelib.py）----
@pytest.fixture(autouse=True)
def _sw_typelib_violations():
    if (module := sys.modules.get("sw_typelib")) is not None:  # 没用到假 SolidWorks 的测试不导入它
        module.VIOLATIONS.clear()
    yield
    module = sys.modules.get("sw_typelib")
    if module is not None and module.VIOLATIONS:
        found = list(dict.fromkeys(module.VIOLATIONS))
        module.VIOLATIONS.clear()
        pytest.fail("调用了 SolidWorks 类型库里没有的成员 / 参数个数不符（异常可能被执行器吞成了警告）：\n" + "\n".join(found),
                    pytrace=False)


# ---- 适配器契约：所有测试里，任何适配器 inspect() 的返回都必须符合 cadmcp.primitives.DocumentInfo ----
_ADAPTER_MODULES = ("mock", "solidworks.adapter", "creo.adapter", "nx.adapter", "solidedge.adapter", "catia.adapter",
                    "solvespace.adapter", "inventor.adapter", "freecad.adapter")


def _adapter_classes():
    import importlib

    from cadmcp.adapters.base import CadAdapter

    for name in _ADAPTER_MODULES:
        try:
            importlib.import_module(f"cadmcp.adapters.{name}")
        except Exception:  # noqa: BLE001  可选依赖缺失的适配器跳过
            pass
    seen, stack = set(), [CadAdapter]
    while stack:
        for sub in stack.pop().__subclasses__():
            if sub not in seen:
                seen.add(sub)
                stack.append(sub)
    return [c for c in seen if "inspect" in vars(c)]


@pytest.fixture(autouse=True)
def _adapter_inspect_contract(monkeypatch):
    from cadmcp.primitives import contract_violations

    for cls in _adapter_classes():
        original = vars(cls)["inspect"]

        def checked(self, *args, _original=original, _cls=cls, **kwargs):
            result = _original(self, *args, **kwargs)
            if violations := contract_violations(result):
                raise AssertionError(f"{_cls.__name__}.inspect 违反适配器契约：{violations}")
            return result

        monkeypatch.setattr(cls, "inspect", checked)
    yield


@pytest.fixture
def signed_commits(monkeypatch):
    """真实目标假件的发布测试：每次发布前按当前内容走一遍干涉检查和人签流程，原有断言照旧由发布本身触发。

    只给需要签署的用例用（usefixtures），不关任何门禁开关。"""
    from release_checks import sign_release

    commit = CadService.commit

    def signed(self, *args, **kwargs):
        try:
            sign_release(self)
        except CadError as error:  # 不能让签署步骤的错误冒充用例期望的发布错误
            raise AssertionError(f"签署准备失败：{error.message}") from error
        return commit(self, *args, **kwargs)

    monkeypatch.setattr(CadService, "commit", signed)


@pytest.fixture(scope="session")
def qapp():
    """界面测试共用一个 QApplication，一直留到测试结束：部件还在就销毁它，进程退出时会段错误。"""
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app
    for widget in app.topLevelWidgets():  # 信号里引用自己的部件回收不掉：退出前删干净，免得进程退出时段错误
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
