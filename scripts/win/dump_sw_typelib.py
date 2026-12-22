"""导出 SolidWorks 类型库签名，供 tests/fake_sw.py 核对成员名、参数个数和属性读写（由 tests/sw_typelib.py 读取）。

只能在 Windows 上运行（需要 pywin32，且装过 SolidWorks，类型库已注册）：
    uv run python scripts/win/dump_sw_typelib.py [--sw-version 2026] [--out tests/data/sw_typelib.json]
    uv run python scripts/win/dump_sw_typelib.py --tlb "C:\\...\\sldworks.tlb" --tlb "C:\\...\\swconst.tlb"

缺省从注册表读：API 库就是适配器绑定的那个类型库（GUID 同 adapters/solidworks/adapter.py 的 SW_API_TYPELIB，
主版本 = SolidWorks 修订号；不给 --sw-version 时取已注册的最高版本），常量库按描述含 "SOLIDWORKS … Constant"
找（同 executor.load_constants）。注册表里没有再试固定安装路径；给了 --tlb 就只读这些文件。

解析复用 pywin32 自己的 win32com.client.build.DispatchItem（makepy / gencache 生成早绑定类用的就是它），
所以导出的是“早绑定下 Python 实际看得到的成员”：
  - dual 接口取 dispatch 视图：[out, retval] 已变成返回值，不在参数表里；IUnknown / IDispatch 的 7 个方法不导出；
  - 带参数的属性被 makepy 改成方法（读：同名或 Get<名>；写：Set<名>），不带参数的属性进 get / put；
  - dispinterface 的 properties: 段（VARDESC）进 get / put，标 "var": 1。

输出格式（version 2；每个接口、每个枚举占一行）：
{
 "version": 2, "created": "...", "python": "3.12.x", "pywin32": "311",
 "libs": [{"name": "SldWorks", "guid": "{83A3...}", "major": 34, "minor": 0, "source": "..."}],
 "errors": ["<类型名>: <异常>"],                 # 个别类型解析失败不影响其余；非空时连同输出一起带回
 "coclasses": {"SldWorks": [["ISldWorks", 1]]},   # [接口名, IMPLTYPEFLAG：1=default 2=source]
 "enums": {"swDocumentTypes_e": {"swDocPART": 1}},
 "interfaces": {
  "IFeatureManager": {"iid": "{...}", "tk": 4, "tf": 4416, "skipped": 7,
   "methods": {"FeatureCut4": {"a": [["Sd", 1, 11], ["Flip", 1, 11]], "ret": "IFeature", "rv": 9}},
   "get": {"Name": {"a": [], "inv": 2, "rv": 8}},
   "put": {"Name": {"a": [["arg0", 1, 8]], "inv": 4}}}
 }
}
成员签名：a = 参数表，每项 [参数名, PARAMFLAG 位（1=in 2=out 4=lcid 8=retval 16=opt 32=hasdefault）, VT 类型码]；
opt = FUNCDESC.cParamsOpt（非 0 才写；-1 = 末尾是可变参数）；inv = INVOKEKIND（方法 1 不写；2 读 4 写 8 写引用）；
rv = 返回值 VT（void 不写）；ret = 返回的接口名（声明了具体接口时才有）；hidden = 1 表示类型库标了 hidden；
接口上 tk = TYPEKIND，tf = wTypeFlags，skipped = 没导出的受限 / 非 dispatch 方法个数。
这里只导出原始事实；“传几个参数算对”等规则在 tests/sw_typelib.py，改规则不需要重新导出。
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from pathlib import Path

VERSION = 2
SW_API_TYPELIB = "{83A33D31-27C5-11CE-BFD4-00400513BB57}"  # = adapters/solidworks/adapter.py 的 SW_API_TYPELIB
DEFAULT_TLBS = [
    r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\sldworks.tlb",
    r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\swconst.tlb",
]
# Win32 常量（数值固定；不从 pythoncom 取，脚本的纯函数才能在开发机上单测）
TKIND_ENUM, TKIND_MODULE, TKIND_INTERFACE, TKIND_DISPATCH, TKIND_COCLASS = 0, 2, 3, 4, 5
TYPEFLAG_FDISPATCHABLE = 0x1000
FUNC_DISPATCH = 4
FUNCFLAG_FRESTRICTED = 0x1
DISPID_NEWENUM = -4
INVOKE_FUNC = 1
VAR_CONST = 2
VARFLAG_FREADONLY = 0x1
VT_VOID = 24
# dispatch 视图里会带上 IUnknown / IDispatch 的 7 个方法（memid 0x6000xxxx / 0x6001xxxx）；有的类型库没给它们标 restricted
BASE_METHODS = frozenset({"QueryInterface", "AddRef", "Release", "GetTypeInfoCount", "GetTypeInfo", "GetIDsOfNames", "Invoke"})
# 导出后打印这几个成员的签名：一眼能看出解析对不对（数字应与 SOLIDWORKS API 帮助一致）
PROBES = [("ISldWorks", "OpenDoc6"), ("IFeatureManager", "FeatureCut4"), ("IView", "GetPolylines7"),
          ("ICustomPropertyManager", "Get6"), ("ITableAnnotation", "Text"), ("IView", "ScaleDecimal")]


def _vt(value):
    return value if isinstance(value, int) else str(value)


def entry_sig(entry) -> dict:
    """build.MapEntry（desc 是 FUNCDESC）→ 成员签名。

    FUNCDESC 字段见 pywin32 com/win32com/src/extensions/PyFUNCDESC.cpp：args 的每项经 build._AddFunc_ 处理后是
    (VT, PARAMFLAG, 默认值, 接口 IID)，rettype 是 (VT, 标志, 默认值, 接口 IID)；names[0] 是成员名，其后是参数名。
    """
    desc = entry.desc
    names = list(entry.names or ())
    args = []
    for i, arg in enumerate(desc.args):
        name = names[i + 1] if i + 1 < len(names) and names[i + 1] else f"arg{i}"
        args.append([name, int(arg[1] or 0), _vt(arg[0])])
    sig: dict = {"a": args}
    if desc.cParamsOpt:
        sig["opt"] = desc.cParamsOpt
    if desc.invkind != INVOKE_FUNC:
        sig["inv"] = desc.invkind
    if desc.rettype[0] != VT_VOID:
        sig["rv"] = _vt(desc.rettype[0])
    if entry.resultDocumentation:
        sig["ret"] = entry.resultDocumentation[0]
    if entry.hidden:
        sig["hidden"] = 1
    return sig


def item_members(item, public=lambda name: name) -> dict:
    """build.DispatchItem → {"methods", "get", "put", "skipped"}；筛选规则同 genpy 的 WriteClassBody。

    public 传 build.MakePublicAttributeName：makepy 会把撞 Python 关键字的成员名改写（如 None → NONE）。
    """
    methods, get, put, skipped = {}, {}, {}, 0
    for name, entry in item.mapFuncs.items():
        desc = entry.desc
        # 受限方法和不能经 IDispatch 调用的方法 makepy 不生成；IUnknown / IDispatch 那 7 个不是 SolidWorks 的成员，按名字再筛一遍
        if ((desc.wFuncFlags & FUNCFLAG_FRESTRICTED and desc.memid != DISPID_NEWENUM) or desc.funckind != FUNC_DISPATCH
                or (name in BASE_METHODS and 0x60000000 <= desc.memid <= 0x6001FFFF)):
            skipped += 1
            continue
        methods[public(name)] = entry_sig(entry)
    for name, entry in item.propMapGet.items():
        get[public(name)] = entry_sig(entry)
    for name, entry in item.propMapPut.items():
        put[public(name)] = entry_sig(entry)
    for name, entry in item.propMap.items():  # VARDESC：elemdescVar = (VT, 标志, 默认值)
        var: dict = {"var": 1, "rv": _vt(entry.desc.elemdescVar[0])}
        if entry.resultDocumentation:
            var["ret"] = entry.resultDocumentation[0]
        if entry.hidden:
            var["hidden"] = 1
        get[public(name)] = var
        if not entry.desc.wVarFlags & VARFLAG_FREADONLY:
            put[public(name)] = var
    return {"methods": methods, "get": get, "put": put, "skipped": skipped}


def enum_values(info, attr) -> dict:
    values = {}
    for j in range(attr.cVars):
        var = info.GetVarDesc(j)
        if var.varkind == VAR_CONST:
            value = var.value
            values[info.GetNames(var.memid)[0]] = value if isinstance(value, (bool, int, float, str)) else repr(value)
    return values


def coclass_interfaces(info, attr) -> list:
    out = []
    for j in range(attr.cImplTypes):
        try:
            ref = info.GetRefTypeInfo(info.GetRefTypeOfImplType(j))
            out.append([ref.GetDocumentation(-1)[0], info.GetImplTypeFlags(j)])
        except Exception:  # noqa: BLE001  引用的库没注册：只少这一条
            continue
    return out


def dump_typelib(tlb, build) -> dict:
    """tlb: pythoncom 的 ITypeLib；build: win32com.client.build。遍历方式同 genpy.CollectOleItemInfosFromType。"""
    out: dict = {"interfaces": {}, "enums": {}, "coclasses": {}, "errors": []}
    for i in range(tlb.GetTypeInfoCount()):
        name = f"#{i}"
        try:
            doc = tlb.GetDocumentation(i)
            name = doc[0]
            kind = tlb.GetTypeInfoType(i)
            info = tlb.GetTypeInfo(i)
            attr = info.GetTypeAttr()
            if kind in (TKIND_ENUM, TKIND_MODULE):
                out["enums"][name] = enum_values(info, attr)
            elif kind == TKIND_COCLASS:
                out["coclasses"][name] = coclass_interfaces(info, attr)
            elif kind == TKIND_DISPATCH or (kind == TKIND_INTERFACE and attr.wTypeFlags & TYPEFLAG_FDISPATCHABLE):
                # dual 接口在这里拿到的就是 dispatch 视图（GetRefTypeOfImplType(-1) 才是 vtable 视图，用不到）
                record = item_members(build.DispatchItem(info, attr, doc, 0), build.MakePublicAttributeName)
                record.update(iid=str(attr.iid), tk=kind, tf=attr.wTypeFlags)
                out["interfaces"][name] = record
        except Exception as exc:  # noqa: BLE001  个别类型解析失败不影响其余
            out["errors"].append(f"{name}: {type(exc).__name__}: {exc}")
    return out


def registered_typelibs(match) -> list[tuple[str, int, int, str]]:
    """HKCR\\TypeLib 下满足 match(guid, 描述) 的 (guid, 主版本, 次版本, 描述)；注册表里版本号是十六进制。"""
    import winreg  # 延迟导入：仅 Windows

    out = []
    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "TypeLib") as root:
        for i in range(winreg.QueryInfoKey(root)[0]):
            try:
                guid = winreg.EnumKey(root, i)
                with winreg.OpenKey(root, guid) as key:
                    for j in range(winreg.QueryInfoKey(key)[0]):
                        version = winreg.EnumKey(key, j)
                        try:
                            desc = winreg.QueryValue(key, version) or ""
                            major, minor = (int(x, 16) for x in version.split("."))
                        except (OSError, ValueError):
                            continue
                        if match(guid, desc):
                            out.append((guid, major, minor, desc))
            except OSError:
                continue
    return out


def pick_registered(rows, sw_major: int | None) -> tuple[list, str]:
    """从注册表结果里挑 API 库和常量库各一个；返回 (选中的行, 错误说明)。纯函数。"""
    api = [r for r in rows if r[0].upper() == SW_API_TYPELIB]
    const = [r for r in rows if r[0].upper() != SW_API_TYPELIB]
    if sw_major is not None:
        majors = sorted({r[1] for r in api})
        api = [r for r in api if r[1] == sw_major]
        if not api:
            return [], f"注册表里没有主版本 {sw_major} 的 SolidWorks API 类型库（已注册：{majors or '无'}）"
        const = [r for r in const if r[1] == sw_major] or const
    return [max(group, key=lambda r: r[1:3]) for group in (api, const) if group], ""


def write_json(doc: dict, path: Path) -> None:
    """接口、枚举各占一行：文件小，重新导出后的 diff 也看得懂。"""
    big = ("coclasses", "enums", "interfaces")
    lines = [f" {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}," for k, v in doc.items() if k not in big]
    for n, section in enumerate(big):
        rows = [f"  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}"
                for k, v in sorted(doc[section].items())]
        lines.append(f" {json.dumps(section)}: {{\n" + ",\n".join(rows) + "\n }" + ("," if n < len(big) - 1 else ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{\n" + "\n".join(lines) + "\n}\n", encoding="utf-8")


def describe(doc: dict, interface: str, member: str) -> str:
    record = doc["interfaces"].get(interface)
    if record is None:
        return f"{interface}: 没有这个接口"
    found = [f"{kind} {member}({', '.join(a[0] for a in record[kind][member].get('a', []))})"
             f" 共 {len(record[kind][member].get('a', []))} 个参数"
             for kind in ("methods", "get", "put") if member in record[kind]]
    return f"{interface}: " + ("；".join(found) or f"没有成员 {member}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sw-version", help="SolidWorks 年份（如 2026）；缺省取注册表里已注册的最高版本")
    ap.add_argument("--tlb", action="append", help="类型库文件路径，可重复；给了就不查注册表")
    ap.add_argument("--out", default="tests/data/sw_typelib.json")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # 非中文代码页的控制台：打印不出的字符用 ? 代替，不要崩
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if sys.platform != "win32":
        print("只能在 Windows（已装 SolidWorks 与 pywin32）上运行", file=sys.stderr)
        return 2
    try:
        import pythoncom
        from win32com.client import build
    except ImportError as exc:
        print(f"缺少 pywin32（{exc}）：先运行 uv sync --extra windows", file=sys.stderr)
        return 1

    sources = []  # (说明, 加载函数)
    api_fallback = None  # 固定安装路径的 sldworks.tlb：注册表里的 API 库没有或读不出来时才用
    if args.tlb:
        sources = [(path, lambda path=path: pythoncom.LoadTypeLib(path)) for path in args.tlb]
    else:
        sw_major = None
        if args.sw_version:
            from cadmcp.versioning import SW_REVISION

            if args.sw_version not in SW_REVISION:
                print(f"不认识的 SolidWorks 版本 {args.sw_version}（支持 {', '.join(SW_REVISION)}）", file=sys.stderr)
                return 1
            sw_major = SW_REVISION[args.sw_version]
        rows = registered_typelibs(lambda guid, desc: guid.upper() == SW_API_TYPELIB
                                   or ("solidworks" in desc.lower() and "constant" in desc.lower()))
        picked, problem = pick_registered(rows, sw_major)
        if problem:
            print(problem, file=sys.stderr)
            return 1
        sources = [(f"{desc} {guid} {major}.{minor}",
                    lambda guid=guid, major=major, minor=minor: pythoncom.LoadRegTypeLib(guid, major, minor, 0))
                   for guid, major, minor, desc in picked]
        api_fallback = DEFAULT_TLBS[0]
        have_const = any(guid.upper() != SW_API_TYPELIB for guid, *_ in picked)
        for path, wanted in zip(DEFAULT_TLBS, (True, not have_const)):  # 常量库只在注册表里没有时才试固定路径
            if wanted and Path(path).is_file():
                sources.append((path, lambda path=path: pythoncom.LoadTypeLib(path)))
    if not sources:
        print("找不到 SolidWorks 类型库，请用 --tlb 指定 sldworks.tlb（和 swconst.tlb）", file=sys.stderr)
        return 1

    try:
        from importlib.metadata import version as package_version

        pywin32 = package_version("pywin32")
    except Exception:  # noqa: BLE001
        pywin32 = ""
    doc: dict = {"version": VERSION, "created": time.strftime("%Y-%m-%d %H:%M:%S"), "python": platform.python_version(),
                 "pywin32": pywin32, "libs": [], "errors": [], "coclasses": {}, "enums": {}, "interfaces": {}}
    for label, load in sources:
        if label == api_fallback and doc["interfaces"]:
            continue  # 注册表里的 API 库已经读到，不需要备用
        try:
            tlb = load()
            part = dump_typelib(tlb, build)
            attr = tlb.GetLibAttr()  # (iid, lcid, syskind, 主版本, 次版本, 标志)
            doc["libs"].append({"name": tlb.GetDocumentation(-1)[0], "guid": str(attr[0]), "major": attr[3],
                                "minor": attr[4], "source": label})
        except Exception as exc:  # noqa: BLE001  某个库读不了不影响其余
            print(f"跳过 {label}: {type(exc).__name__}: {exc}", file=sys.stderr)
            doc["errors"].append(f"{label}: {type(exc).__name__}: {exc}")
            continue
        for section in ("interfaces", "enums", "coclasses"):
            for name, record in part[section].items():
                if doc[section].setdefault(name, record) != record:
                    doc["errors"].append(f"{label}: {section} 里 {name} 与先导出的同名但内容不同，保留先导出的")
        doc["errors"] += part["errors"]
        print(f"{label}: {len(part['interfaces'])} 个接口，{len(part['enums'])} 个枚举，{len(part['errors'])} 个类型解析失败")
    if not doc["interfaces"]:
        print("没有导出任何接口（API 类型库没读到）", file=sys.stderr)
        return 1
    out = Path(args.out)
    write_json(doc, out)
    for interface, member in PROBES:
        print("  " + describe(doc, interface, member))
    for error in doc["errors"][:20]:
        print(f"  解析失败 {error}", file=sys.stderr)
    counts = [sum(len(r[kind]) for r in doc["interfaces"].values()) for kind in ("methods", "get", "put")]
    print(f"已写入 {out}（{len(doc['interfaces'])} 个接口，{counts[0]} 个方法，{counts[1]} 个可读属性，{counts[2]} 个可写属性，"
          f"{sum(len(v) for v in doc['enums'].values())} 个常量，{len(doc['errors'])} 个解析失败）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
