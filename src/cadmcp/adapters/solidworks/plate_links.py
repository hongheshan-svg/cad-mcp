"""Native equations for the positive distances in a controlled plate sketch."""
from __future__ import annotations

import math

from ...errors import CAPABILITY_UNSUPPORTED, CadError
from ...expr import evaluate, names_in
from ...ir.part import CircularPattern, GridPattern, Hole
from ..native import to_sw_equation
from .executor import MM, OpFailed


def _linked(value):
    return isinstance(value, str) and bool(names_in(value))


def planned(spec, part, datum):
    """Match resolve._positions order, including per-axis overrides indexed from one."""
    if datum is None:
        return {}
    sources = {f.name: f for f in spec.features if isinstance(f, Hole)}
    links = {}
    for group in part.holes:
        source = sources[group.name]
        sketch = f"@SK_{group.name}"
        if _linked(source.size):
            links["Hole1Diameter" + sketch] = source.size
        points = list(source.positions)
        grid = source.pattern
        if isinstance(grid, CircularPattern) and any(
                _linked(value) for value in (*grid.center, grid.radius, grid.count, grid.start_angle)):
            raise CadError(CAPABILITY_UNSUPPORTED,
                           f"{group.name}: use explicit positions for parameterized circular plate cuts")
        if isinstance(grid, GridPattern):
            if _linked(grid.nx) or _linked(grid.ny):
                raise CadError(CAPABILITY_UNSUPPORTED,
                               f"{group.name}: native plate circle sketches require fixed grid counts")
            nx = round(evaluate(grid.nx, {}))
            ny = round(evaluate(grid.ny, {}))
            points.extend((f"({grid.origin[0]})+{i}*({grid.dx})", f"({grid.origin[1]})+{j}*({grid.dy})")
                          for j in range(ny) for i in range(nx))
        for inst in group.instances:
            index = inst.index + 1
            base = points[inst.index] if inst.index < len(points) else (None, None)
            override = source.position_overrides.get(index, (None, None))
            for axis, suffix in enumerate("UV"):
                value = override[axis] if override[axis] is not None else base[axis]
                if _linked(value):
                    # U/V are model X/Y even on reversed or interchanged sketch axes.
                    links[f"Hole{index}{suffix}" + sketch] = f"({value})-({datum[axis]})"
    if links:
        for key in ("width", "height"):
            expr = getattr(spec.base.profile, key)
            if _linked(expr):
                links[key] = expr
    return links


def bind(ex, sketch, links, names):
    ex._close_sketch()  # Required before dimensions are addressable by their final sketch name.
    mgr = ex.model.GetEquationMgr()
    for name, expr in links.items():
        if name not in names:
            raise OpFailed(f"{sketch}: missing dimension for {name}")
        equation = f'"{name}@{sketch}" = {to_sw_equation(expr)}'
        if mgr.Add2(-1, equation, True) < 0:
            raise OpFailed(f"{sketch}: rejected {equation}")
    mgr.EvaluateAll()


def verify(model, links, bounds, tolerance):
    """Check linkage and numerical result separately, even after saving and reopening."""
    mgr = model.GetEquationMgr()
    env, equations = {}, {}
    for i in range(mgr.GetCount()):
        lhs, _, rhs = str(mgr.Equation(i)).partition("=")
        key = lhs.strip().strip('"')
        if mgr.GlobalVariable(i):
            env[key] = float(mgr.Value(i))
        elif key in links:
            if key in equations:
                raise OpFailed(f"Duplicate plate equation for {key}")
            equations[key] = "".join(rhs.split())
    for name, expr in links.items():
        target = evaluate(expr, env)
        if name in ("width", "height"):
            offset = 0 if name == "width" else 2
            actual = bounds[offset + 1] - bounds[offset]
        else:
            if equations.get(name) != "".join(to_sw_equation(expr).split()):
                raise OpFailed(f"Missing or changed plate equation for {name}")
            dim = model.Parameter(name)
            actual = abs(float(dim.SystemValue)) / MM if dim is not None else math.nan
        if target <= 0 or not math.isclose(actual, target, rel_tol=0, abs_tol=tolerance):
            raise OpFailed(f"Stale or invalid linked plate dimension {name}: {actual:g} vs {target:g} mm")
