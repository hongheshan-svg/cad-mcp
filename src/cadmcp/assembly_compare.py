"""Compare installed and exchanged product trees without equating file-local IDs."""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Annotated

from pydantic import Field

from .drawing_delivery import Label
from .ir.common import Strict


class Occurrence(Strict):
    path: list[Label] = Field(max_length=128)
    name: Label
    definition: Label


Rows = Annotated[list[Occurrence], Field(min_length=2, max_length=100_000)]


class StructureCheck(Strict):
    native: Rows
    exchange: Rows
    aliases: dict[Label, Label] = Field(default_factory=dict)


def _identities(rows, aliases):
    names, labels = {}, {}
    for r in rows:
        name = aliases.get(r.name, r.name)
        # An alias cannot hide a second configuration, definition or raw label.
        if (labels.setdefault(name, (r.definition, r.name)) != (r.definition, r.name)
                or names.setdefault(r.definition, name) != name):
            raise ValueError(f"ambiguous product identity: {name}")
    return labels


def _check_aliases(aliases, exchange, native_labels):
    if (aliases.keys() - {r.name for r in exchange}
            or set(aliases.values()) - native_labels.keys()):
        raise ValueError("aliases must reference actual exchange and native names")


class _Tree:
    """Index actual paths separately from routes of product names."""

    def __init__(self, rows, aliases):
        if sum(len(r.path) for r in rows) > 1_000_000:
            raise ValueError("excessive occurrence paths")
        self.by_route = defaultdict(list)
        self.groups = defaultdict(Counter)
        self.totals = Counter()
        self.labels = _identities(rows, aliases)
        self.parts = Counter()
        routes, children = {}, defaultdict(list)
        for r in sorted(rows, key=lambda r: len(r.path)):
            path = tuple(r.path)
            if path in routes or (path and path[:-1] not in routes):
                raise ValueError(f"duplicate path or missing parent: {path}")
            name = aliases.get(r.name, r.name)
            parent = routes[path[:-1]] if path else ()
            if name in parent:
                raise ValueError(f"recursive product identity: {name}")
            route = routes[path] = (*parent, name)
            if path:
                children[path[:-1]].append(path)
                self.groups[route][path[:-1]] += 1
            self.by_route[route].append(path)
            self.totals[name] += 1

        self.root = routes[()][0]
        self.signatures = {}
        # Compare unordered trees, preserving the distribution within repeated subassemblies.
        for path, route in reversed(routes.items()):
            if path not in children:
                self.parts[route[-1]] += 1
            self.signatures[path] = (
                route[-1], tuple(sorted(self.signatures[c] for c in children.get(path, ())))
            )

    def per_parent(self, route):
        counts = self.groups.get(route, {})
        hist = Counter(counts.values())
        omitted = len(self.by_route.get(route[:-1], ())) - len(counts)
        if omitted:
            hist[0] = omitted
        return sorted(hist.items())


def compare_structures(request: StructureCheck) -> dict:
    """Explain quantity changes. Scope is names, active instances and containment only."""
    left = _Tree(request.native, {})
    right = _Tree(request.exchange, request.aliases)
    _check_aliases(request.aliases, request.exchange, left.labels)
    if left.root != right.root:
        raise ValueError("different assembly roots; establish scope and supply an explicit alias")

    routes = left.by_route.keys() | right.by_route.keys()
    changes, causes = [], {}
    for route in sorted(routes, key=lambda r: (len(r), r)):
        if len(route) < 2:
            continue
        a, b = left.by_route.get(route, []), right.by_route.get(route, [])
        h1, h2 = left.per_parent(route), right.per_parent(route)
        # Propagate a parent difference only for a uniform child count or a whole absent branch.
        units = {count for count, _ in h1 + h2}
        if h1 == h2:
            continue
        inherited = route[:-1] in causes and (len(units) == 1 or not h1 or not h2)
        causes[route] = causes[route[:-1]] if inherited else route
        changes.append({
            "route": list(route), "origin": list(causes[route]), "inherited": inherited,
            "native": len(a), "exchange": len(b), "delta": len(a) - len(b),
            "native_units": h1, "exchange_units": h2,
            "native_paths": sorted(a), "exchange_paths": sorted(b),
        })

    # With mixed builds the same route totals and histograms can hide changed combinations.
    # Report differing groups without pretending to pair anonymous instances.
    mixed = []
    for route in sorted(routes):
        a, b = left.by_route.get(route, []), right.by_route.get(route, [])
        if len(a) != len(b) or len(a) < 2:
            continue
        if Counter(left.signatures[p] for p in a) != Counter(right.signatures[p] for p in b):
            mixed.append(list(route))

    def differences(x, y):
        return [dict(name=k, native=x[k], exchange=y[k], delta=x[k] - y[k])
                for k in sorted(x.keys() | y.keys()) if x[k] != y[k]]

    return {
        "ok": True, "passed": left.signatures[()] == right.signatures[()],
        "production_release": False, "scope": "named_occurrence_tree_only",
        "root": left.root, "aliases": request.aliases,
        "native_nodes": len(request.native), "exchange_nodes": len(request.exchange),
        "native_leaves": left.parts.total(), "exchange_leaves": right.parts.total(),
        "quantity_changes": differences(left.totals, right.totals),
        "leaf_changes": differences(left.parts, right.parts),
        "branch_changes": changes, "changed_repeated_groups": mixed,
    }
