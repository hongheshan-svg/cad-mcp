"""SolidWorks 类型库对账：假 COM 对象和适配器源码按导出的类型库 JSON 核对成员名、参数个数、属性读写和常量。"""
import importlib.util
import json
import math
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import sw_typelib
from fake_sw import ArityError, FakeConstants, FakeSw
from sw_typelib import Typelib, TypelibError, arg_range

IN, OUT, OPT, HASDEFAULT = 1, 2, 16, 32
# 形状照 scripts/win/dump_sw_typelib.py 的真实产物写（用 pywin32 自己的 build.DispatchItem 跑过一个样例类型库核对过）：
# 带参数的属性 Text 被 makepy 改成方法 Text（读）/ SetText（写）；纯 [out] 参数的标志是 2，[in, out] 是 3。
MINI = {
    "version": 2,
    "enums": {"swDocumentTypes_e": {"swDocPART": 1, "swDocASSEMBLY": 2}},
    "interfaces": {
        "ISldWorks": {"methods": {
            "NewDocument": {"a": [["TemplateName", IN, 8], ["PaperSize", IN, 3], ["Width", IN, 5], ["Height", IN, 5]], "rv": 9},
            "OpenDoc6": {"a": [["FileName", IN, 8], ["Type", IN, 3], ["Options", IN, 3], ["Configuration", IN, 8],
                               ["Errors", IN | OUT, 16387], ["Warnings", IN | OUT, 16387]], "ret": "IModelDoc2", "rv": 9},
            "ActivateDoc3": {"a": [["Name", IN, 8], ["UseUserPreferences", IN, 11], ["Option", IN, 3],
                                   ["Errors", IN | OUT, 16387]], "rv": 9},
        }, "get": {"ActiveDoc": {"a": [], "inv": 2, "rv": 9}, "Visible": {"a": [], "inv": 2, "rv": 11}},
            "put": {"Visible": {"a": [["arg0", IN, 11]], "inv": 4}}},
        "IModelDoc2": {"methods": {"GetPathName": {"a": [], "rv": 8}},
                       "get": {"FeatureManager": {"a": [], "inv": 2, "ret": "IFeatureManager", "rv": 9}}, "put": {}},
        "IFeatureManager": {"methods": {
            "FeatureCut4": {"a": [[f"P{i}", IN, 11] for i in range(27)], "ret": "IFeature", "rv": 9},
            "ZorkOp": {"a": [["A", IN, 3], ["B", IN, 3]]},
            "InsertFoo": {"a": [["A", IN, 3], ["B", IN, 3], ["C", IN, 3], ["D", IN | OPT, 12], ["E", IN | HASDEFAULT, 3]]},
        }, "get": {}, "put": {}},
        "ICustomPropertyManager": {"methods": {
            "Get6": {"a": [["FieldName", IN, 8], ["UseCached", IN, 11], ["ValOut", OUT, 16392], ["ResolvedValOut", OUT, 16392],
                           ["WasResolved", OUT, 16395], ["LinkToProperty", OUT, 16395]], "rv": 3},
        }, "get": {}, "put": {}},
        "ITableAnnotation": {"methods": {
            "Text": {"a": [["Row", IN, 3], ["Column", IN, 3]], "inv": 2, "rv": 8},
            "SetText": {"a": [["Row", IN, 3], ["Column", IN, 3], ["arg2", IN, 8]], "inv": 4},
        }, "get": {"RowCount": {"a": [], "inv": 2, "rv": 3}}, "put": {}},
        "IView": {"methods": {}, "get": {"ScaleDecimal": {"a": [], "inv": 2, "rv": 5}, "Name": {"a": [], "inv": 2, "rv": 8}},
                  "put": {"ScaleDecimal": {"a": [["arg0", IN, 5]], "inv": 4}}},
    },
}


def mini_sw():
    return FakeSw(typelib=Typelib(MINI))


@contextmanager
def violates(match):
    """这一段应当被类型库核对拦下；顺带清掉记录，免得 conftest 的收尾检查再报一次。"""
    with pytest.raises(TypelibError, match=match):
        yield
    assert sw_typelib.VIOLATIONS
    sw_typelib.VIOLATIONS.clear()


def test_correct_calls_pass():
    sw = mini_sw()
    sw.NewDocument("t", 0, 0.0, 0.0)
    sw.ActiveDoc
    sw.Visible = True
    sw.InsertFoo(1, 2, 3)  # 5 个里末尾 1 个 optional、1 个带默认值 → 3~5 个都行
    sw.InsertFoo(1, 2, 3, 4, 5)
    sw.Text(1, 2)  # 带参数的属性读：makepy 生成同名方法
    assert not sw_typelib.VIOLATIONS


def test_unknown_member_fails():
    with violates("NoSuchMethod"):
        mini_sw().NoSuchMethod


def test_unknown_member_via_chain_fails():
    with violates("Bogus"):
        mini_sw().ActiveDoc.Bogus(1)


def test_wrong_arg_count_fails():
    sw = mini_sw()
    with violates("ZorkOp"):
        sw.ZorkOp(1)  # 手工 ARITY 表里没有的方法，只有类型库能拦住
    sw.ZorkOp(1, 2)
    with violates("InsertFoo"):
        sw.InsertFoo(1, 2)
    with violates("InsertFoo"):
        sw.InsertFoo(1, 2, 3, 4, 5, 6)


def test_trailing_out_args_may_be_omitted_but_in_out_must_be_passed():
    sw = mini_sw()
    sw.Get6("料号", False)  # 末尾 4 个纯 [out]：早绑定下可以不传，结果从返回的元组里取
    sw.Get6("料号", False, "", "", False, False)
    with violates("Get6"):
        sw.Get6("料号")
    with violates("需要 4 个参数，实际传了 3：ActivateDoc3.*Errors"):  # [in, out] 的 Errors 必须传；报错里带参数名
        sw.ActivateDoc3("a.SLDPRT", False, 0)
    sw.ActivateDoc3("a.SLDPRT", False, 0, 0)


def test_calling_a_property_fails():
    with violates("ActiveDoc 是属性不是方法"):
        mini_sw().ActiveDoc()


def test_assignment_is_checked():
    sw = mini_sw()
    sw.ActiveDoc.ScaleDecimal = 0.5
    with violates("ActiveDoc 不能赋值：它是只读属性"):
        sw.ActiveDoc = None
    with violates("ScaleRatioo 不能赋值：类型库里没有这个成员"):
        sw.ActiveDoc.ScaleRatioo = (1, 2)
    with violates("ZorkOp 不能赋值：它是方法"):
        sw.ZorkOp = 1


def test_raw_oleobj_is_not_checked():
    table = mini_sw().ActiveDoc
    ole = table._oleobj_  # 原始 IDispatch：执行器用它直接 Invoke 写带参数的属性，不经过类型库里的成员
    ole.Invoke(ole.GetIDsOfNames("Text"), 0, 4, 0, 1, 2, "x")
    assert not sw_typelib.VIOLATIONS


def test_swallowed_violation_is_still_recorded():
    sw = mini_sw()
    try:
        sw.NoSuchMethod(1)
    except Exception:  # noqa: BLE001  执行器里“非关键操作失败只记警告”的写法
        pass
    assert sw_typelib.VIOLATIONS == ["类型库里没有可读成员 NoSuchMethod"]  # conftest 收尾时据此判失败
    sw_typelib.VIOLATIONS.clear()


def test_no_typelib_keeps_old_behaviour():
    sw = FakeSw(typelib=None)
    sw.AnythingGoes(1, 2, 3)
    sw.Whatever = 1
    with pytest.raises(ArityError):
        sw.NewDocument(1)  # 手工 ARITY 表仍然生效
    assert sw_typelib.VIOLATIONS == ["NewDocument expects 4 args, got 1"]  # 同样记下来：被执行器吞掉也算失败
    sw_typelib.VIOLATIONS.clear()


def test_interface_aware_checks():
    lib = Typelib(MINI)
    assert lib.call_problem("FeatureCut4", 27, "IFeatureManager") == ""
    assert "没有可读成员 FeatureCut4" in lib.call_problem("FeatureCut4", 27, "IModelDoc2")  # 名字对、对象错
    assert lib.call_problem("FeatureCut4", 27, "INotExported") == ""  # 不认识的接口退回按名字找
    assert lib.returns("ISldWorks", "OpenDoc6") == "IModelDoc2" and lib.returns("ISldWorks", "ActiveDoc") is None
    assert lib.returns("IModelDoc2", "FeatureManager") == "IFeatureManager"
    assert lib.has("ScaleDecimal") and not lib.has("ScaleDecimal", "ISldWorks")


def test_arg_range():
    assert arg_range({"a": []}) == (0, 0)
    assert arg_range({"a": [["A", IN, 3], ["B", OUT, 16389], ["C", IN, 3]]}) == (3, 3)  # 中间的 [out] 省不掉
    assert arg_range({"a": [["A", 0, 3], ["B", 0, 12], ["C", 0, 12]], "opt": 2}) == (1, 3)  # 老类型库：只有 cParamsOpt
    assert arg_range({"a": [["A", IN, 3], ["Rest", IN, 8204]], "opt": -1}) == (0, math.inf)  # 可变参数
    assert arg_range({"a": [["A", IN, 3], ["B", IN | OUT, 16387]]}) == (2, 2)


def test_load_from_env_and_cache(tmp_path, monkeypatch):
    p = tmp_path / "tl.json"
    p.write_text(json.dumps(MINI), encoding="utf-8")
    monkeypatch.setenv(sw_typelib.ENV, str(p))
    lib = sw_typelib.load()
    assert lib.has("FeatureCut4") and lib.constants["swDocPART"] == 1
    assert sw_typelib.load() is lib  # 同一个文件只解析一次
    monkeypatch.setenv(sw_typelib.ENV, str(tmp_path / "missing.json"))
    assert sw_typelib.load() is None
    with pytest.raises(ValueError, match="重新导出"):
        Typelib({"version": 1, "interfaces": {}})


def test_source_scan(tmp_path):
    source = tmp_path / "executor.py"
    source.write_text(
        "def run(self, sw, view, table):\n"
        "    doc = sw.OpenDoc6('a', self.c.swDocPART, 1, '', 0, 0)\n"
        "    sw.OpenDoc6('a', 1, 1, '')\n"                               # 少传 [in, out]
        "    doc.FeatureManager.FeatureCutt4(*args)\n"                    # 名字写错（带 *args 也查名字）
        "    view.ScaleDecimal = 0.5\n"
        "    view.Name = 'x'\n"                                           # 只读属性
        "    table.RowCount()\n"                                          # 属性带括号
        "    getattr(view, 'ScaleRatio', None)\n"                         # getattr 字面量名字
        "    kind = self._k('swDocASSEMBLY', 3) + self._k('swDocPART', 1) + self.c.swDocDRAWINGS\n"
        "    wc.CastTo(doc, 'IPartDoc')\n",                               # pywin32 的名字不查
        encoding="utf-8")
    problems = Typelib(MINI).source_problems(sw_typelib.source_usage(source))
    assert sorted(problems) == [
        "executor.py:3 OpenDoc6 需要 6 个参数，实际传了 4：OpenDoc6(FileName, Type, Options, Configuration, Errors, Warnings) [ISldWorks]",
        "executor.py:4 类型库里没有可读成员 FeatureCutt4",
        "executor.py:6 Name 不能赋值：它是只读属性",
        "executor.py:7 RowCount 是属性不是方法：早绑定下不能带括号调用",
        "executor.py:8 类型库里没有可读成员 ScaleRatio",
        "executor.py:9 常量 swDocASSEMBLY 的备用值写的是 3，类型库里是 2",
        "executor.py:9 常量库里没有 swDocDRAWINGS",
    ]
    assert not sw_typelib.VIOLATIONS  # 静态核对不走运行期记录
    usage = sw_typelib.source_usage()  # 真实适配器源码：扫得出东西，且 pywin32 / 标准库的名字没混进来
    names = {name for _, kind, name, _ in usage if kind in ("get", "call", "put")}
    assert len(names) > 200 and {"OpenDoc6", "SelectByID2"} <= names and not names & sw_typelib.NOT_SW_MEMBERS
    assert {kind for _, kind, _, _ in usage} == {"get", "call", "put", "const", "const_default"}


# ---------------------------------------------------------------- 导出脚本 ----------------------------------------------------------------
def load_dump_script():
    path = Path(__file__).parents[1] / "scripts" / "win" / "dump_sw_typelib.py"
    spec = importlib.util.spec_from_file_location("dump_sw_typelib", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # 不能在导入时就要求 win32
    return mod


def _entry(names, args=(), invkind=1, ret=24, opt=0, flags=0, funckind=4, memid=1, result=None, hidden=0):
    """鸭子类型的 win32com.client.build.MapEntry：desc 的字段名照 PyFUNCDESC.cpp，args / rettype 是 _AddFunc_ 处理后的 4 元组。"""
    desc = SimpleNamespace(memid=memid, args=tuple((vt, flag, None, None) for vt, flag in args), funckind=funckind,
                           invkind=invkind, cParamsOpt=opt, rettype=(ret, 0, None, None), wFuncFlags=flags)
    return SimpleNamespace(desc=desc, names=names, hidden=hidden, resultDocumentation=result and (result, None, 0, None))


def _item():
    """鸭子类型的 build.DispatchItem（四张表的分法照真 build.py 跑出来的结果）。"""
    var = SimpleNamespace(desc=SimpleNamespace(elemdescVar=(3, 0, None), wVarFlags=0), hidden=0, resultDocumentation=None)
    readonly = SimpleNamespace(desc=SimpleNamespace(elemdescVar=(8, 0, None), wVarFlags=1), hidden=0, resultDocumentation=None)
    return SimpleNamespace(
        mapFuncs={
            "QueryInterface": _entry(("QueryInterface",), flags=1, memid=0x60000000),  # IUnknown 的受限方法
            "Invoke": _entry(("Invoke",), memid=0x60010003),  # 有的类型库没给 IDispatch 的方法标 restricted
            "VtableOnly": _entry(("VtableOnly",), funckind=1),
            "DoIt": _entry(("DoIt", "Name", None), [(8, IN), (3, IN)], ret=9, result="IOther"),
            "GetOut": _entry(("GetOut", "X", "A"), [(5, IN), (16389, OUT)], ret=11),
            "SetText": _entry(("Text", "Row"), [(3, IN), (8, IN)], invkind=4),
            "Rest": _entry(("Rest", "Items"), [(8204, IN)], opt=-1),
        },
        propMapGet={"Name": _entry(("Name",), invkind=2, ret=8)},
        propMapPut={"Name": _entry(("Name",), [(8, IN)], invkind=4, hidden=1)},
        propMap={"Count": var, "Label": readonly})


def test_dump_script_member_export():
    mod = load_dump_script()
    record = mod.item_members(_item(), lambda name: name.upper() if name == "Label" else name)
    assert record["skipped"] == 3 and set(record["methods"]) == {"DoIt", "GetOut", "SetText", "Rest"}
    assert record["methods"]["DoIt"] == {"a": [["Name", 1, 8], ["arg1", 1, 3]], "rv": 9, "ret": "IOther"}
    assert record["methods"]["GetOut"] == {"a": [["X", 1, 5], ["A", 2, 16389]], "rv": 11}
    assert record["methods"]["SetText"] == {"a": [["Row", 1, 3], ["arg1", 1, 8]], "inv": 4}
    assert record["methods"]["Rest"]["opt"] == -1
    assert record["get"] == {"Name": {"a": [], "inv": 2, "rv": 8}, "Count": {"var": 1, "rv": 3}, "LABEL": {"var": 1, "rv": 8}}
    assert record["put"] == {"Name": {"a": [["arg0", 1, 8]], "inv": 4, "hidden": 1}, "Count": {"var": 1, "rv": 3}}


class _Info:
    def __init__(self, name, kind, flags=0, consts=(), impls=(), broken=False):
        self.name, self.consts, self.impls, self.broken = name, consts, impls, broken
        self.attr = SimpleNamespace(typekind=kind, wTypeFlags=flags, iid="{IID-" + name + "}", cVars=len(consts), cImplTypes=len(impls))

    def GetTypeAttr(self):
        if self.broken:
            raise RuntimeError("引用的库没注册")
        return self.attr

    def GetVarDesc(self, j):
        return SimpleNamespace(memid=j, varkind=2 if j < 2 else 3, value=self.consts[j][1])

    def GetNames(self, memid):
        return (self.consts[memid][0],)

    def GetRefTypeOfImplType(self, j):
        return j

    def GetRefTypeInfo(self, href):
        return SimpleNamespace(GetDocumentation=lambda index: (self.impls[href][0], None, 0, None))

    def GetImplTypeFlags(self, j):
        return self.impls[j][1]


def test_dump_script_walks_typelib_and_output_loads(tmp_path):
    mod = load_dump_script()
    infos = [_Info("IThing", 4, 0x1040), _Info("IPlainVtable", 3), _Info("IOldStyle", 3, 0x1000), _Info("IBroken", 4, broken=True),
             _Info("swThing_e", 0, consts=[("swA", 1), ("swB", 2), ("NotConst", 9)]),
             _Info("Thing", 5, impls=[("IThing", 1), ("DEvents", 3)]), _Info("GUID", 1)]
    tlb = SimpleNamespace(GetTypeInfoCount=lambda: len(infos), GetTypeInfo=lambda i: infos[i],
                          GetTypeInfoType=lambda i: infos[i].attr.typekind,
                          GetDocumentation=lambda i: (infos[i].name, None, 0, None))
    built = []
    build = SimpleNamespace(DispatchItem=lambda info, attr, doc, for_user: built.append((doc[0], for_user)) or _item(),
                            MakePublicAttributeName=lambda name: name)
    part = mod.dump_typelib(tlb, build)
    assert built == [("IThing", 0), ("IOldStyle", 0)]  # dispatch 视图和可经 IDispatch 调用的接口才导出；纯 vtable 接口不导出
    assert part["interfaces"]["IThing"]["iid"] == "{IID-IThing}" and part["interfaces"]["IThing"]["tk"] == 4
    assert part["enums"] == {"swThing_e": {"swA": 1, "swB": 2}}
    assert part["coclasses"] == {"Thing": [["IThing", 1], ["DEvents", 3]]}
    assert part["errors"] == ["IBroken: RuntimeError: 引用的库没注册"]  # 个别类型失败不影响其余
    doc = {"version": mod.VERSION, "created": "now", "libs": [], "errors": part["errors"], "coclasses": part["coclasses"],
           "enums": part["enums"], "interfaces": part["interfaces"]}
    out = tmp_path / "data" / "sw_typelib.json"
    mod.write_json(doc, out)
    assert json.loads(out.read_text(encoding="utf-8")) == doc
    assert len(out.read_text(encoding="utf-8").splitlines()) < 20  # 每个接口 / 枚举一行
    lib = sw_typelib.load(out)  # 导出的文件能被对账代码直接读
    assert lib.calls["GetOut"] == {"IThing": (1, 2), "IOldStyle": (1, 2)} and lib.constants == {"swA": 1, "swB": 2}
    assert lib.call_problem("Rest", 7) == "" and lib.put_problem("Count") == "" and "只读属性" in lib.put_problem("Label")
    assert "DoIt(Name, arg1) 共 2 个参数" in mod.describe(doc, "IThing", "DoIt")
    assert mod.describe(doc, "INope", "X") == "INope: 没有这个接口" and "没有成员 Nope" in mod.describe(doc, "IThing", "Nope")


def test_dump_script_picks_registered_typelibs():
    mod = load_dump_script()
    api, const = mod.SW_API_TYPELIB, "{4687F359-55D0-4CD3-B6CF-2EB42C11F989}"
    rows = [(api.lower(), 32, 0, "SldWorks 2024 Type Library"), (api, 34, 0, "SldWorks 2026 Type Library"),
            (const, 32, 0, "SOLIDWORKS 2024 Constant type library"), (const, 34, 0, "SOLIDWORKS 2026 Constant type library")]
    assert mod.pick_registered(rows, None) == ([rows[1], rows[3]], "")  # 缺省取最高版本
    assert mod.pick_registered(rows, 32) == ([rows[0], rows[2]], "")
    picked, problem = mod.pick_registered(rows, 33)
    assert picked == [] and "[32, 34]" in problem  # 指定的版本没注册：报错，不悄悄换版本
    assert mod.pick_registered(rows[2:], None) == ([rows[3]], "")
    if sys.platform != "win32":
        assert mod.main([]) == 2


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows 与 pywin32")
@pytest.mark.xfail(strict=False, reason="还没在真机上跑过：失败不拦 Windows 上的全量测试；"
                                        "docs/CODEX_WINDOWS.md 第 9b 步用 --runxfail 单独跑它并带回结果，通过后去掉这个标记")
def test_dump_script_on_real_pywin32():
    """真 pywin32 + 每台 Windows 都有的 stdole2.tlb：导出脚本首次接触真类型库时，这里先暴露写错的地方。"""
    names = ("pythoncom", "win32com", "win32com.client", "win32com.client.build")
    saved = {name: sys.modules.get(name) for name in names}
    for name, module in saved.items():
        if module is not None and not getattr(module, "__file__", None):  # fake_sw.install_fake_win32 注入的假模块
            del sys.modules[name]
    try:
        pythoncom = pytest.importorskip("pythoncom")
        build = pytest.importorskip("win32com.client.build")
        tlb = pythoncom.LoadRegTypeLib("{00020430-0000-0000-C000-000000000046}", 2, 0, 0)
        part = load_dump_script().dump_typelib(tlb, build)
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
    assert part["errors"] == []
    font, picture = part["interfaces"]["Font"], part["interfaces"]["Picture"]
    assert "Name" in font["get"] and "Name" in font["put"]  # dispinterface 的属性
    assert len(picture["methods"]["Render"]["a"]) >= 9 and "Handle" in picture["get"]
    assert [arg[0] for arg in part["interfaces"]["FontEvents"]["methods"]["FontChanged"]["a"]] == ["PropertyName"]
    assert part["enums"]["OLE_TRISTATE"] == {"Unchecked": 0, "Checked": 1, "Gray": 2}
    assert "Font" in [name for name, _flags in part["coclasses"]["StdFont"]]
    assert Typelib({"version": 2, **part}).call_problem("FontChanged", 1) == ""


# ------------------------------------------------- 真实类型库（Windows 上导出推回后才跑）-------------------------------------------------
REAL = sw_typelib.load()
needs_real = pytest.mark.skipif(
    REAL is None, reason="没有 tests/data/sw_typelib.json（需在 Windows 上运行 scripts/win/dump_sw_typelib.py 导出并推回）")


@needs_real
def test_real_typelib_looks_complete():
    assert REAL.call_problem("FeatureCut4", 27) == "" and REAL.call_problem("OpenDoc6", 6) == ""
    assert len(REAL.interfaces) > 100 and len(REAL.calls) > 2000, "导出的接口 / 方法太少：类型库可能没读全"


@needs_real
def test_real_typelib_covers_hand_arity_table():
    import fake_sw
    bad = []
    for key, n in fake_sw.ARITY.items():
        name = key.split(".")[-1].split("(")[0] or key
        if problem := REAL.call_problem(name, n):
            bad.append((key, problem))
    assert not bad, bad


@needs_real
def test_real_typelib_covers_adapter_source():
    """适配器源码里每个成员名、固定实参个数的调用、赋值、sw* 常量及其备用值都对得上类型库。"""
    problems = REAL.source_problems(sw_typelib.source_usage())
    assert not problems, "\n".join(problems)


@needs_real
def test_real_typelib_covers_fake_constants():
    if not REAL.constants:
        pytest.skip("JSON 里没有常量库（swconst）")
    bad = {name: (value, REAL.constants.get(name)) for name, value in vars(FakeConstants).items()
           if name.startswith("sw") and REAL.constants.get(name) != value}
    assert not bad, bad
