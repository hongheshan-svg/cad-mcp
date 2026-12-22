"""SolidWorks 类型库签名索引（scripts/win/dump_sw_typelib.py 导出的 JSON，格式 version 2）。

JSON 里是 pywin32 早绑定（makepy）视角的成员表：methods 可带括号调用，get 可读属性，put 可赋值属性。
假对象目前不知道每个 Fake 对应哪个接口，所以缺省按成员名在所有接口里找（iface=None）；知道接口名时传 iface 精确核对。
  - 读 obj.X：X 是方法或可读属性；
  - 调用 obj.X(...)：X 是方法（不带参数的属性在早绑定下不能带括号调用），实参个数落在 [必填个数, 参数总数]；
    末尾连续的可省参数可以不传：纯 [out]（makepy 给的默认值是 pythoncom.Missing）、optional、带默认值；[in, out] 必须传；
  - 赋值 obj.X = v：X 是可写属性。
两种用法：
  - 运行期（tests/fake_sw.py）：check_* 核对失败抛 TypelibError，同时记进 VIOLATIONS——执行器里有很多 except Exception
    会把异常吞成警告，tests/conftest.py 在每个测试结束时检查这个列表，被吞掉的也算失败；
  - 静态（source_usage + source_problems）：直接扫适配器源码里的成员名、调用实参个数、赋值和 sw* 常量，
    不依赖测试有没有执行到、假对象是不是手写的 SimpleNamespace。
"""
from __future__ import annotations

import ast
import json
import math
import os
import re
from pathlib import Path

DEFAULT_PATH = Path(__file__).parent / "data" / "sw_typelib.json"
ENV = "CADMCP_SW_TYPELIB"  # 指向别的 JSON；指向不存在的路径（如 none）= 不核对
VERSION = 2
PARAMFLAG_FIN, PARAMFLAG_FOUT, PARAMFLAG_FOPT, PARAMFLAG_FHASDEFAULT = 0x1, 0x2, 0x10, 0x20
VIOLATIONS: list[str] = []
SW_SOURCE = Path(__file__).parents[1] / "src" / "cadmcp" / "adapters" / "solidworks"
# 适配器源码里长得像 SolidWorks 成员、其实属于 Python 标准库 / pywin32 的名字（静态扫描时跳过）
NOT_SW_MEMBERS = frozenset({
    "CastTo", "EnsureDispatch", "EnsureModule", "GetClassForCLSID", "NamesToIIDMap", "GetIDsOfNames", "Invoke",
    "OpenKey", "EnumKey", "QueryInfoKey", "QueryValue", "NamedTemporaryFile", "TemporaryDirectory",
    "OpenProcess", "CloseHandle", "TerminateProcess", "GetProcessMemoryInfo", "WaitForSingleObject", "CDispatch",
})
_MEMBER = re.compile(r"[A-Z][A-Za-z0-9]*[a-z][A-Za-z0-9]*")  # SolidWorks 成员名：大写开头、不含下划线
_CONSTANT = re.compile(r"sw[A-Z]\w*")


class TypelibError(AssertionError):
    pass


def arg_range(sig: dict) -> tuple[int, float]:
    """一个方法签名允许的实参个数 (最少, 最多)。"""
    args = sig.get("a", ())
    count, optional = len(args), sig.get("opt", 0)
    if optional == -1:  # 末尾是可变参数：makepy 生成 def f(self, *args)
        return 0, math.inf
    required = count
    while required:
        flags = args[required - 1][1]
        if not (flags & (PARAMFLAG_FOPT | PARAMFLAG_FHASDEFAULT)
                or (flags & (PARAMFLAG_FIN | PARAMFLAG_FOUT)) == PARAMFLAG_FOUT or required > count - optional):
            break
        required -= 1
    return required, count


class Typelib:
    def __init__(self, doc: dict):
        if doc.get("version") != VERSION:
            raise ValueError(f"类型库 JSON 是 version {doc.get('version')}，需要 {VERSION}："
                             "请用 scripts/win/dump_sw_typelib.py 重新导出")
        self.interfaces: dict[str, dict] = doc.get("interfaces", {})
        self.calls: dict[str, dict[str, tuple[int, float]]] = {}  # 方法名 → {接口名: (最少, 最多)}
        self.gets: dict[str, set[str]] = {}  # 可读属性名 → 接口名
        self.puts: dict[str, set[str]] = {}  # 可写属性名 → 接口名
        for iface, record in self.interfaces.items():
            for name, sig in record.get("methods", {}).items():
                self.calls.setdefault(name, {})[iface] = arg_range(sig)
            for name in record.get("get", {}):
                self.gets.setdefault(name, set()).add(iface)
            for name in record.get("put", {}):
                self.puts.setdefault(name, set()).add(iface)
        self.constants: dict[str, object] = {name: value for values in doc.get("enums", {}).values()
                                             for name, value in values.items()}

    def _owners(self, table: dict, name: str, iface: str | None):
        owners = table.get(name, ())
        return owners if iface is None or iface not in self.interfaces else [i for i in owners if i == iface]

    def has(self, name: str, iface: str | None = None) -> bool:
        return any(self._owners(table, name, iface) for table in (self.calls, self.gets, self.puts))

    def returns(self, iface: str, name: str) -> str | None:
        """iface.name 声明返回的接口名；只声明返回 IDispatch 的是 None。"""
        record = self.interfaces.get(iface, {})
        return (record.get("methods", {}).get(name) or record.get("get", {}).get(name) or {}).get("ret")

    def signature(self, name: str, iface: str | None = None) -> str:
        """报错用：X(参数名, ...) [接口]；多个接口同名时列出各自的写法。"""
        forms: dict[str, list[str]] = {}
        for owner in sorted(self._owners(self.calls, name, iface)):
            params = ", ".join(a[0] for a in self.interfaces[owner]["methods"][name].get("a", ()))
            forms.setdefault(f"{name}({params})", []).append(owner)
        return "；".join(f"{form} [{', '.join(who[:3])}{' 等' if len(who) > 3 else ''}]" for form, who in forms.items())

    # ---- 三种用法各自的问题说明；没问题返回 "" ----
    def member_problem(self, name: str, iface: str | None = None) -> str:
        if self._owners(self.calls, name, iface) or self._owners(self.gets, name, iface):
            return ""
        where = f"接口 {iface}" if iface in self.interfaces else "类型库"
        return f"{where}里没有可读成员 {name}" + ("（它是只写属性）" if self._owners(self.puts, name, iface) else "")

    def call_problem(self, name: str, nargs: int, iface: str | None = None) -> str:
        owners = self._owners(self.calls, name, iface)
        if not owners:
            if self._owners(self.gets, name, iface):
                return f"{name} 是属性不是方法：早绑定下不能带括号调用"
            return self.member_problem(name, iface)
        ranges = sorted({self.calls[name][owner] for owner in owners})
        if any(low <= nargs <= high for low, high in ranges):
            return ""
        want = "/".join(str(low) if low == high else f"{low}-{'任意' if high == math.inf else high}" for low, high in ranges)
        return f"{name} 需要 {want} 个参数，实际传了 {nargs}：{self.signature(name, iface)}"

    def put_problem(self, name: str, iface: str | None = None) -> str:
        if self._owners(self.puts, name, iface):
            return ""
        kind = "只读属性" if self._owners(self.gets, name, iface) else "方法" if self._owners(self.calls, name, iface) else ""
        return f"{name} 不能赋值：" + (f"它是{kind}" if kind else "类型库里没有这个成员")

    # ---- 运行期核对（假对象调用）：有问题就记下并抛出 ----
    def _check(self, problem: str) -> None:
        if problem:
            VIOLATIONS.append(problem)
            raise TypelibError(problem)

    def check_member(self, name: str, iface: str | None = None) -> None:
        self._check(self.member_problem(name, iface))

    def check_call(self, name: str, nargs: int, iface: str | None = None) -> None:
        self._check(self.call_problem(name, nargs, iface))

    def check_put(self, name: str, iface: str | None = None) -> None:
        self._check(self.put_problem(name, iface))

    # ---- 静态核对（源码扫描结果）----
    def source_problems(self, usage) -> list[str]:
        """usage: source_usage() 的结果；返回 "文件:行号 问题" 列表。没导出常量库时不核对常量。"""
        problems = []
        for where, kind, name, value in usage:
            if kind == "get":
                problem = self.member_problem(name)
            elif kind == "call":
                problem = self.call_problem(name, value)
            elif kind == "put":
                problem = self.put_problem(name)
            elif not self.constants:
                problem = ""
            elif name not in self.constants:
                problem = f"常量库里没有 {name}"
            elif kind == "const_default" and self.constants[name] != value:
                problem = f"常量 {name} 的备用值写的是 {value}，类型库里是 {self.constants[name]}"
            else:
                problem = ""
            if problem:
                problems.append(f"{where} {problem}")
        return problems


def source_usage(root: Path = SW_SOURCE, skip: frozenset[str] = NOT_SW_MEMBERS) -> list[tuple[str, str, str, object]]:
    """静态扫 SolidWorks 适配器源码，返回 (文件:行号, 种类, 名字, 值)：
    get = 读成员（含 getattr(obj, "X", …) 的字面量名字）；call = 调用成员（值 = 实参个数；带 *args / 关键字参数的
    调用数不出个数，只记 get）；put = 给成员赋值；const = 用到 sw* 常量；const_default = self._k("swX", 备用值)（值 = 备用值）。
    """
    usage: list[tuple[str, str, str, object]] = []
    files = sorted(root.rglob("*.py")) if root.is_dir() else [root]
    for file in files:
        tree = ast.parse(file.read_text(encoding="utf-8"))
        called = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            where = f"{file.name}:{node.lineno}"
            if isinstance(node.func, ast.Name):  # getattr(obj, "X", 缺省)：名字写错会被缺省值永远盖住
                literal = node.args[1].value if len(node.args) > 1 and isinstance(node.args[1], ast.Constant) else None
                if node.func.id in ("getattr", "hasattr", "setattr") and isinstance(literal, str):
                    if _CONSTANT.fullmatch(literal):
                        usage.append((where, "const", literal, None))
                    elif _MEMBER.fullmatch(literal) and literal not in skip:
                        usage.append((where, "put" if node.func.id == "setattr" else "get", literal, None))
            elif not isinstance(node.func, ast.Attribute):
                continue
            elif node.func.attr == "_k" and len(node.args) == 2 and isinstance(node.args[0], ast.Constant):
                try:
                    usage.append((where, "const_default", node.args[0].value, ast.literal_eval(node.args[1])))
                except ValueError:  # 备用值不是字面量
                    usage.append((where, "const", node.args[0].value, None))
            elif (_MEMBER.fullmatch(node.func.attr) and node.func.attr not in skip and not node.keywords
                  and not any(isinstance(arg, ast.Starred) for arg in node.args)):
                called.add(id(node.func))
                usage.append((where, "call", node.func.attr, len(node.args)))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or id(node) in called or node.attr in skip:
                continue
            where = f"{file.name}:{node.lineno}"
            if _CONSTANT.fullmatch(node.attr):
                usage.append((where, "const", node.attr, None))
            elif _MEMBER.fullmatch(node.attr):
                usage.append((where, "put" if isinstance(node.ctx, ast.Store) else "get", node.attr, None))
    return usage


_CACHE: dict[tuple[str, int], Typelib] = {}


def load(path: str | Path | None = None) -> Typelib | None:
    """没有 JSON 返回 None（不核对）。同一个文件只解析一次：每个测试都会建 FakeSw，而 JSON 有几 MB。"""
    p = Path(path or os.environ.get(ENV) or DEFAULT_PATH)
    try:
        key = (str(p), p.stat().st_mtime_ns)
    except OSError:
        return None
    if key not in _CACHE:
        _CACHE[key] = Typelib(json.loads(p.read_text(encoding="utf-8")))
    return _CACHE[key]
