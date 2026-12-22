"""Safe arithmetic expressions for parametric specs.

Spec values may be numbers or expression strings referencing parameters, e.g.
``"L - 2*edge"``. Expressions map to SolidWorks equations / Creo relations, so the
grammar is deliberately small: + - * / ** unary, parentheses, and a few functions.
"""
from __future__ import annotations

import ast
import math
from collections.abc import Mapping

from .errors import SPEC_INVALID, CadError

_FUNCS = {
    "min": min, "max": max, "abs": abs, "round": round,
    "ceil": math.ceil, "floor": math.floor, "sqrt": math.sqrt,
    "sin": lambda d: math.sin(math.radians(d)),
    "cos": lambda d: math.cos(math.radians(d)),
    "tan": lambda d: math.tan(math.radians(d)),
}
_CONSTS = {"pi": math.pi}
_BINOPS = {
    ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b,
    ast.Pow: lambda a, b: a ** b, ast.Mod: lambda a, b: a % b,
}


def names_in(expr: str) -> set[str]:
    tree = _parse(expr)
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} - set(_FUNCS) - set(_CONSTS)


def _parse(expr: str) -> ast.Expression:
    try:
        return ast.parse(expr.strip(), mode="eval")
    except SyntaxError as e:
        raise CadError(SPEC_INVALID, f"bad expression {expr!r}: {e.msg}") from None


def evaluate(value: float | int | str, env: Mapping[str, float]) -> float:
    if isinstance(value, bool):
        raise CadError(SPEC_INVALID, "boolean is not a numeric value")
    if isinstance(value, (int, float)):
        return float(value)
    tree = _parse(value)

    def ev(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id in env:
                return float(env[node.id])
            if node.id in _CONSTS:
                return _CONSTS[node.id]
            raise CadError(SPEC_INVALID, f"unknown parameter {node.id!r} in {value!r}",
                           hint=f"defined parameters: {sorted(env)}")
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
            return _BINOPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            v = ev(node.operand)
            return -v if isinstance(node.op, ast.USub) else v
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
            return float(_FUNCS[node.func.id](*[ev(a) for a in node.args]))
        raise CadError(SPEC_INVALID, f"unsupported syntax in expression {value!r}")

    try:
        return ev(tree)
    except ZeroDivisionError:
        raise CadError(SPEC_INVALID, f"division by zero in {value!r}") from None


_COMPARE = {
    ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b,
    ast.Lt: lambda a, b: a < b, ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}


def _check_condition_syntax(node: ast.AST, expr: str) -> None:
    """先整棵校验白名单，短路求值不会放过后半段的非法语法。"""
    if isinstance(node, ast.Name):
        return
    if isinstance(node, ast.Constant) and isinstance(node.value, (bool, int, float, str)):
        return
    if isinstance(node, ast.BoolOp):
        children = node.values
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.USub, ast.UAdd)):
        children = [node.operand]
    elif isinstance(node, ast.Compare) and all(type(op) in _COMPARE for op in node.ops):
        children = [node.left, *node.comparators]
    elif isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        children = [node.left, node.right]
    elif isinstance(node, (ast.Tuple, ast.List)):
        children = node.elts
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS
          and not node.keywords):
        children = node.args
    else:
        raise CadError(SPEC_INVALID, f"unsupported syntax in condition {expr!r}")
    for child in children:
        _check_condition_syntax(child, expr)


def evaluate_condition(expr: str, env: Mapping[str, float | str | bool]) -> bool | None:
    """三值逻辑条件判断。缺少变量时为 None（未知），False and 未知 = False，True or 未知 = True。"""
    tree = _parse(expr)
    _check_condition_syntax(tree.body, expr)

    def bad(why: str) -> CadError:
        return CadError(SPEC_INVALID, f"{why} in condition {expr!r}")

    def truth(value):
        if value is not None and not isinstance(value, bool):
            raise bad("non-boolean operand")
        return value

    def number(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise bad("non-numeric operand")
        return value

    def ev(node: ast.AST):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            return _CONSTS.get(node.id)
        if isinstance(node, (ast.Tuple, ast.List)):
            items = [ev(e) for e in node.elts]
            return None if any(i is None for i in items) else tuple(items)
        if isinstance(node, ast.BoolOp):
            values = [truth(ev(v)) for v in node.values]
            decisive = isinstance(node.op, ast.Or)
            if decisive in values:
                return decisive
            return None if None in values else not decisive
        if isinstance(node, ast.UnaryOp):
            value = ev(node.operand)
            if isinstance(node.op, ast.Not):
                value = truth(value)
                return None if value is None else not value
            if value is None:
                return None
            return -number(value) if isinstance(node.op, ast.USub) else number(value)
        if isinstance(node, ast.BinOp):
            a, b = ev(node.left), ev(node.right)
            if a is None or b is None:
                return None
            return _BINOPS[type(node.op)](number(a), number(b))
        if isinstance(node, ast.Call):
            args = [ev(a) for a in node.args]
            if any(a is None for a in args):
                return None
            return _FUNCS[node.func.id](*[number(a) for a in args])
        values = [ev(node.left), *[ev(c) for c in node.comparators]]
        results = []
        for op, a, b in zip(node.ops, values, values[1:]):
            if a is None or b is None:
                results.append(None)
                continue
            if isinstance(op, (ast.In, ast.NotIn)):
                if not isinstance(b, (str, tuple)):
                    raise bad("'in' needs a string or a list")
            else:
                # 1 == True 之类的跨类型比较一律报错，不按 Python 规则蒙混
                kinds = {bool if isinstance(v, bool) else str if isinstance(v, str) else float for v in (a, b)}
                if len(kinds) != 1 or (not isinstance(op, (ast.Eq, ast.NotEq)) and bool in kinds):
                    raise bad("incompatible comparison")
            try:
                results.append(_COMPARE[type(op)](a, b))
            except TypeError:
                raise bad("incompatible comparison") from None
        if False in results:
            return False
        return None if None in results else True

    try:
        return truth(ev(tree.body))
    except (ZeroDivisionError, OverflowError, ValueError, TypeError):
        raise bad("arithmetic error") from None


def resolve_parameters(params: Mapping[str, float | int | str]) -> dict[str, float]:
    """Resolve parameters that may reference each other; detects cycles."""
    resolved: dict[str, float] = {}
    visiting: set[str] = set()

    def res(name: str) -> float:
        if name in resolved:
            return resolved[name]
        if name not in params:
            raise CadError(SPEC_INVALID, f"unknown parameter {name!r}")
        if name in visiting:
            raise CadError(SPEC_INVALID, f"circular parameter reference involving {name!r}")
        visiting.add(name)
        v = params[name]
        deps = names_in(v) if isinstance(v, str) else set()
        env = {d: res(d) for d in deps if d in params}
        resolved[name] = evaluate(v, env)
        visiting.discard(name)
        return resolved[name]

    for n in params:
        res(n)
    return resolved
