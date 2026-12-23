#!/usr/bin/env python3
"""盘点 src/cadmcp 每个模块被哪些正式入口用到（静态分析，不导入、不需要 CAD）。

两层可达性：
  模块级：沿 import（含函数内 import）、"cadmcp.x.y" 字符串、能力库内置来源、按文件名运行的脚本走。
          删模块以此为准：任何一条 import 链能到就不算“没人用”。
  符号级：从入口函数沿名字引用走到具体函数/类/方法，用来区分 core 工具目录和只在 full 目录里用到。
          对 obj.name 按方法名过近似（宁可多算为 core），所以 full-only 是下限。

用法：python scripts/module_usage.py [--json 文件] [--list unused|tests|full] [--why 模块名]
"""
from __future__ import annotations

import argparse
import ast
import json
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PKG = SRC / "cadmcp"
SERVER = "cadmcp.gateway.server"
# registry/catalog.py 用 f"{__package__}.{name}" 导入内置来源，静态看不出来
DYNAMIC = {"cadmcp.registry.catalog": [f"cadmcp.registry.{n}" for n in ("methods", "general", "specs", "modules", "cards")]}
MODNAME = re.compile(r"^cadmcp(\.\w+)+$")


def modname(path: Path) -> str:
    parts = list(path.relative_to(SRC).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


class Source:
    def __init__(self, name: str, path: Path, is_package: bool):
        self.name, self.path, self.is_package = name, path, is_package
        text = path.read_text(encoding="utf-8")
        self.lines = text.count("\n")
        self.tree = ast.parse(text, str(path))
        self.has_main = 'if __name__ == "__main__"' in text


def load() -> tuple[dict[str, Source], dict[str, Source]]:
    """返回（包内模块，包外入口文件）。"""
    modules, scripts = {}, {}
    for path in sorted(PKG.rglob("*.py")):
        if path.name == "sizing.py" and "data" in path.parts:
            scripts[path.relative_to(ROOT).as_posix()] = Source(path.relative_to(ROOT).as_posix(), path, False)
        else:
            modules[modname(path)] = Source(modname(path), path, path.name == "__init__.py")
    for folder in ("scripts", "packaging", "skills", "tests", "config", "examples"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            key = path.relative_to(ROOT).as_posix()
            if key != "scripts/module_usage.py":
                scripts[key] = Source(key, path, False)
    return modules, scripts


def resolve_from(src: Source, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    base = src.name.split(".")
    base = base[:len(base) - node.level + (1 if src.is_package else 0)]
    return ".".join(base + ([node.module] if node.module else []))


def with_parents(name: str, modules) -> set[str]:
    parts = name.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts) + 1) if ".".join(parts[:i]) in modules}


def imports(src: Source, modules) -> set[str]:
    out: set[str] = set()
    files = {p.name: modname(p) for p in src.path.parent.glob("*.py")} if src.name in modules else {}
    for node in ast.walk(src.tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out |= with_parents(a.name, modules)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_from(src, node)
            out |= with_parents(base, modules)
            for a in node.names:
                out |= with_parents(f"{base}.{a.name}", modules)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if MODNAME.match(value) or value.startswith(("from cadmcp", "import cadmcp")):
                for found in re.findall(r"cadmcp(?:\.\w+)+", value):
                    out |= with_parents(found, modules)
            elif value in files and files[value] != src.name:  # 按文件名另起进程运行（freecad worker 等）
                out.add(files[value])
    for extra in DYNAMIC.get(src.name, []):
        out |= with_parents(extra, modules)
    return out - {src.name}


def closure(roots: set[str], graph: dict[str, set[str]]) -> set[str]:
    seen, todo = set(), list(roots)
    while todo:
        m = todo.pop()
        if m not in seen:
            seen.add(m)
            todo.extend(graph.get(m, ()))
    return seen


# ---------------- 符号级 ----------------
class Unit:
    def __init__(self, module: str, nodes: list[ast.AST], cls: str | None = None):
        self.module, self.nodes, self.cls = module, nodes, cls


def import_table(src: Source, roots, modules) -> dict[str, tuple[str, str | None]]:
    table: dict[str, tuple[str, str | None]] = {}
    for node in (n for root in roots for n in ast.walk(root)):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.startswith("cadmcp"):
                    table[a.asname or a.name.split(".")[0]] = (a.name if a.asname else "cadmcp", None)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_from(src, node)
            if base.startswith("cadmcp"):
                for a in node.names:
                    sub = f"{base}.{a.name}"
                    table[a.asname or a.name] = (sub, None) if sub in modules else (base, a.name)
    return table


def build_units(modules, extra):
    units: dict[str, Unit] = {}
    bindings: dict[str, dict[str, tuple[str, str | None]]] = {}
    bases: dict[str, list[str]] = {}
    for name, src in {**modules, **extra}.items():
        # 模块级名字表只收函数外的 import（含 if TYPE_CHECKING / try）；函数内 import 归各自单元
        bindings[name] = import_table(src, [n for n in src.tree.body
                                            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))],
                                      modules)
        body: list[ast.AST] = []
        for node in src.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                units[f"{name}:{node.name}"] = Unit(name, [node])
            elif isinstance(node, ast.ClassDef):
                head: list[ast.AST] = [*node.bases, *node.decorator_list, *node.keywords]
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                            not item.name.startswith("__") and not item.decorator_list:
                        units[f"{name}:{node.name}.{item.name}"] = Unit(name, [item], f"{name}:{node.name}")
                    else:
                        head.append(item)
                units[f"{name}:{node.name}"] = Unit(name, head, f"{name}:{node.name}")
                bases[f"{name}:{node.name}"] = [b.id for b in node.bases if isinstance(b, ast.Name)]
            elif not isinstance(node, (ast.Import, ast.ImportFrom)):
                body.append(node)
        units[f"{name}:"] = Unit(name, body)
    sources = {**modules, **extra}
    for unit in units.values():  # 函数内 import 只在本单元内生效，避免同名互相覆盖（server.py 里很多 build）
        unit.table = {**bindings[unit.module], **import_table(sources[unit.module], unit.nodes, modules)}
    return units, bindings, bases


def symbol_reach(roots: list[str], units, bindings, bases, graph) -> set[str]:
    methods = defaultdict(list)  # 方法名 -> 单元
    for key, unit in units.items():
        if unit.cls and key != unit.cls:
            methods[key.rsplit(".", 1)[1]].append(key)
    seen: set[str] = set()
    pending: set[str] = set()  # 按名字调用过、但所在类还没到达的方法名
    todo: list[str] = []

    def lookup(module: str, symbol: str | None, depth=0) -> None:
        todo.append(f"{module}:")
        if symbol is None or depth > 8:
            return
        if f"{module}:{symbol}" in units:
            todo.append(f"{module}:{symbol}")
        elif symbol in bindings.get(module, {}):  # 转手导出
            lookup(*bindings[module][symbol], depth=depth + 1)

    todo.extend(roots)
    while todo:
        key = todo.pop()
        if key in seen or key not in units:
            continue
        seen.add(key)
        unit = units[key]
        module, table = unit.module, unit.table
        todo.append(f"{module}:")
        parent = module.rsplit(".", 1)[0]
        while parent.startswith("cadmcp"):
            todo.append(f"{parent}:")
            parent = parent.rsplit(".", 1)[0] if "." in parent else ""
        todo.extend(f"{m}:" for m in DYNAMIC.get(module, []))
        if unit.cls == key:  # 类刚到达：补上之前按名字调用过的方法和父类
            todo.extend(k for n in pending for k in methods[n] if units[k].cls == key)
            for base in bases.get(key, []):
                if base in table:
                    lookup(*table[base])
                else:
                    todo.append(f"{module}:{base}")
        for node in (n for root in unit.nodes for n in ast.walk(root)):
            if isinstance(node, ast.Name):
                if node.id in table:
                    lookup(*table[node.id])
                elif f"{module}:{node.id}" in units:
                    todo.append(f"{module}:{node.id}")
            elif isinstance(node, ast.Attribute):
                chain, base = [node.attr], node.value
                while isinstance(base, ast.Attribute):
                    chain.append(base.attr)
                    base = base.value
                if isinstance(base, ast.Name) and base.id in table:
                    target, symbol = table[base.id]
                    if symbol is None:
                        path = chain[::-1]
                        while path and f"{target}.{path[0]}" in graph:
                            target = f"{target}.{path.pop(0)}"
                        lookup(target, path[0] if path else None)
                        continue
                if node.attr in methods:
                    if node.attr not in pending:
                        pending.add(node.attr)
                    todo.extend(k for k in methods[node.attr] if units[k].cls in seen)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and MODNAME.match(node.value):
                if node.value in graph:
                    todo.append(f"{node.value}:")
    return {units[k].module for k in seen}


# ---------------- 汇总 ----------------
def catalog_names() -> tuple[set[str], set[str]]:
    """core 工具名（读 tool_profile.py 的字面量）和 server.py 全部工具名。"""
    core: set[str] = set()
    tree = ast.parse((PKG / "gateway" / "tool_profile.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in ("GENERIC", "DESIGN", "CORE"):
            for c in ast.walk(node.value):
                if isinstance(c, ast.Constant):
                    core |= set(c.value.split())
    server = ast.parse((PKG / "gateway" / "server.py").read_text(encoding="utf-8"))
    every = {n.name for n in server.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("cad_")}
    return core, every


def analyse() -> dict:
    modules, extra = load()
    graph = {name: imports(src, modules) for name, src in modules.items()}
    outside = {name: imports(src, modules) for name, src in extra.items()}

    def files(prefix: str) -> set[str]:
        return {m for name, found in outside.items() if name.startswith(prefix) for m in found}

    entries = {
        "cli": {"cadmcp.cli"},
        "desktop": {"cadmcp.desktop.app", "cadmcp.desktop.__main__"} & set(modules),
        "gateway": {SERVER},
        "registry": {"cadmcp.registry.catalog", *DYNAMIC["cadmcp.registry.catalog"]},
        "sizing": files("src/cadmcp/data/"),
        "adapters": {m for m in modules if m == "cadmcp.adapters"},
        "sdk": {"cadmcp.sdk"},
        "scripts": files("scripts/") | files("config/") | files("examples/") | files("skills/"),
        "packaging": files("packaging/"),
        "main": {n for n, src in modules.items() if src.has_main},  # python -m 手动运行
    }
    reach = {k: closure(v, graph) for k, v in entries.items()}
    tested = closure(files("tests/"), graph)

    units, bindings, bases = build_units(modules, extra)
    core, every = catalog_names()
    # 符号级的根：除 server.py 工具函数外的所有正式入口
    other = [f"{m}:{s}" for m in ("cadmcp.cli", "cadmcp.desktop.app", "cadmcp.sdk", "cadmcp.gateway.tool_profile",
                                   "cadmcp.gateway.rest", "cadmcp.selftest")
             for s in [k.split(":", 1)[1] for k in units if k.startswith(f"{m}:")]]
    other += [k for k in units if k.startswith("src/cadmcp/data/")]
    other += [k for k in units if k.startswith("cadmcp.registry.")]
    other += [f"{SERVER}:{n}" for n in ("main", "serve", "run")] + [f"{SERVER}:"]
    other += [k for k in units if k.split(":")[0] in entries["main"]]
    core_used = symbol_reach(other + [f"{SERVER}:{n}" for n in core], units, bindings, bases, graph)
    full_used = symbol_reach(other + [f"{SERVER}:{n}" for n in every], units, bindings, bases, graph)

    users = defaultdict(set)
    for name, found in {**graph, **outside}.items():
        for m in found:
            users[m].add(name)
    formal = set().union(*reach.values())
    rows = {}
    for name, src in modules.items():
        by = [k for k, v in reach.items() if name in v]
        full_only = name in full_used and name not in core_used
        rows[name] = dict(
            lines=src.lines,
            entries=by,
            importers=sorted(users[name]),
            unused=name not in formal and name not in tested,
            tests_only=name not in formal and name in tested,
            catalog="core" if name in core_used else "full" if full_only else "import-only",
            case=full_only)
    return dict(modules=rows, core_tools=len(core), all_tools=len(every))


def summary(data: dict) -> None:
    rows = data["modules"]

    def area(name: str) -> str:
        parts = name.split(".")
        return parts[1] if len(parts) > 2 else "(顶层)"

    total = sum(r["lines"] for r in rows.values())
    print(f"模块 {len(rows)} 个，{total} 行；工具 core {data['core_tools']} / 全部 {data['all_tools']}")
    for key, title in (("core", "core 路径用到"), ("full", "只被 full 目录用到（个案候选）"),
                       ("import-only", "只有 import、没有入口函数走到")):
        found = [r for r in rows.values() if r["catalog"] == key]
        print(f"  {title}: {len(found)} 个 {sum(r['lines'] for r in found)} 行")
    for key, title in (("tests_only", "只有测试用到"), ("unused", "谁都没用到")):
        found = {n: r for n, r in rows.items() if r[key]}
        print(f"  {title}: {len(found)} 个 {sum(r['lines'] for r in found.values())} 行")
    table = defaultdict(lambda: [0, 0, 0, 0])
    for name, r in rows.items():
        t = table[area(name)]
        t[0] += 1
        t[1] += r["lines"]
        t[2] += r["lines"] if r["catalog"] == "core" else 0
        t[3] += r["lines"] if r["catalog"] == "full" else 0
    print("\n目录  模块数  行数  core  full-only")
    for name, t in sorted(table.items(), key=lambda kv: -kv[1][1]):
        print(f"  {name:10} {t[0]:5} {t[1]:7} {t[2]:7} {t[3]:7}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", type=Path, help="逐模块结果写到这个文件")
    ap.add_argument("--list", choices=("unused", "tests", "full", "import-only"))
    ap.add_argument("--why", help="看一个模块被谁 import")
    a = ap.parse_args()
    data = analyse()
    rows = data["modules"]
    if a.json:
        a.json.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    if a.why:
        print(json.dumps(rows[a.why], ensure_ascii=False, indent=1))
    elif a.list:
        pick = {"unused": lambda r: r["unused"], "tests": lambda r: r["tests_only"],
                "full": lambda r: r["catalog"] == "full", "import-only": lambda r: r["catalog"] == "import-only"}[a.list]
        for name, r in rows.items():
            if pick(r):
                print(r["lines"], name, ",".join(i.removeprefix("cadmcp.") for i in r["importers"][:6]))
    else:
        summary(data)


if __name__ == "__main__":
    main()
