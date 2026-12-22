"""Check model-to-model parameter links and expand one proposed project edit."""

import math
from graphlib import CycleError, TopologicalSorter

from .errors import SPEC_INVALID, CadError
from .expr import evaluate, names_in
from .ir.parameter_link import ParameterLink, ParameterRef

__all__ = ["ParameterLink", "ParameterRef", "expand_updates"]

_Key = tuple[str, str]


def _key(ref: ParameterRef) -> _Key:
    return ref.model, ref.parameter


def _label(key: _Key) -> str:
    return ".".join(key)


def _number(value, key: _Key) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise CadError(SPEC_INVALID, f"{_label(key)} requires a finite number")
    return float(value)


def _read(parameters: dict, key: _Key):
    model, name = key
    if not isinstance(parameters.get(model), dict) or name not in parameters[model]:
        raise CadError(SPEC_INVALID, f"unknown parameter {_label(key)}")
    return parameters[model][name]


def _resolve(parameters, drivers, edits, *, baseline):
    """Visit link and edit roots and only their dependencies, including local formulas."""
    dependencies: dict[_Key, dict[str, _Key]] = {}
    formulas = {}
    pending = list(dict.fromkeys([*drivers, *edits]))
    while pending:
        key = pending.pop()
        if key in dependencies:
            continue
        raw = _read(parameters, key)
        if key in drivers:
            link = drivers[key]
            value = link.expression
            refs = {name: _key(ref) for name, ref in link.inputs.items()}
        else:
            value = raw if baseline else edits.get(key, raw)
            refs = {name: (key[0], name) for name in sorted(names_in(value))} if isinstance(value, str) else {}
        formulas[key] = value
        dependencies[key] = refs
        pending.extend(refs.values())

    graph = TopologicalSorter({key: set(refs.values()) for key, refs in dependencies.items()})
    values, affected = {}, set(edits)
    try:
        order = list(graph.static_order())
    except CycleError as exc:
        path = " -> ".join(map(_label, exc.args[1]))
        raise CadError(SPEC_INVALID, f"circular parameter reference: {path}") from None
    for key in order:
        refs = dependencies[key]
        if any(source in affected for source in refs.values()):
            affected.add(key)
        env = {name: values[source] for name, source in refs.items()}
        value = formulas[key]
        result = _number(evaluate(value, env) if isinstance(value, str) else value, key)
        if key in drivers:
            old = _number(_read(parameters, key), key)
            if baseline and not math.isclose(result, old, rel_tol=1e-12, abs_tol=1e-9):
                raise CadError(SPEC_INVALID, f"parameter link mismatch at {_label(key)}: stored {old}, expected {result}")
            # Evaluate downstream formulas against stored values during validation.
            # An unrelated edit must never normalize a round-off discrepancy.
            if baseline or key not in affected:
                result = old
        values[key] = result
    return {key: values[key] for key in order if key in drivers and key in affected}


def expand_updates(parameters: dict[str, dict], updates: dict[str, dict],
                   links: list[ParameterLink]) -> tuple[dict, list[dict]]:
    """Return copied direct edits and driven numeric edits, plus a topological audit.

    An empty edit validates the baseline. Local expressions remain in their
    original model specs. Only explicit links can write across model boundaries.
    """
    if not isinstance(parameters, dict) or not isinstance(updates, dict) or not isinstance(links, list):
        raise CadError(SPEC_INVALID, "expected model parameters, updates, and a list of parameter links")
    try:
        edits, drivers = {}, {}
        for model, changes in updates.items():
            if not isinstance(changes, dict) or not changes:
                raise CadError(SPEC_INVALID, "expected at least one update per listed model")
            for name, value in changes.items():
                key = _key(ParameterRef(model=model, parameter=name))
                _read(parameters, key)
                edits[key] = value
        for raw in links:
            link = ParameterLink.model_validate(raw)
            key = _key(link.target)
            if key in drivers:
                raise CadError(SPEC_INVALID, f"multiple drivers for {_label(key)}")
            if key in edits:
                raise CadError(SPEC_INVALID, f"cannot directly edit linked target {_label(key)}")
            if isinstance(_read(parameters, key), str):
                raise CadError(SPEC_INVALID, f"linked target {_label(key)} already has a local expression")
            if names_in(link.expression) != link.inputs.keys():
                raise CadError(SPEC_INVALID, f"expression names must match declared inputs for {_label(key)}")
            drivers[key] = link
        before = _resolve(parameters, drivers, edits, baseline=True)
        after = _resolve(parameters, drivers, edits, baseline=False)
    except (ArithmeticError, TypeError, ValueError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, f"invalid parameter link or value: {exc}") from None

    expanded = {model: dict(values) for model, values in updates.items()}
    records = []
    for key, new in after.items():
        old = before[key]
        records.append({**drivers[key].model_dump(mode="json"), "old": old, "new": new})
        if new != old:
            model, name = key
            expanded.setdefault(model, {})[name] = new
    return expanded, records
