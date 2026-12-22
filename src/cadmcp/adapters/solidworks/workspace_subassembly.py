"""Measure and verify the native occurrences of a reused SolidWorks subassembly."""
from __future__ import annotations

import math
from pathlib import Path

from ...ir.assembly_resolve import identity, invert_rigid, matmul
from .design_references import require_self_contained
from .executor import MM, OpFailed
from .interference_check import component_solids, placed_solid
from .plate import _exact_box


def _frame(component):
    transform = component.Transform2
    data = transform.ArrayData if transform is not None else ()
    if (len(data) < 13 or not all(math.isfinite(float(value)) for value in data[:13])
            or not math.isclose(data[12], 1., rel_tol=0., abs_tol=1e-6)):
        raise OpFailed(f"invalid SolidWorks occurrence transform for {component.Name2}")
    return [[data[j * 3 + i] for j in range(3)] + [data[9 + i] / MM] for i in range(3)] + [[0., 0., 0., 1.]]


def read_members(ex, root_path, children, references=None, *, frame=None):
    """Return occurrences relative to the reused root, including suppressed member identities."""
    basis = frame if frame is not None else identity()
    members, leaves, checked = {}, [], set()
    stack = [(root_path, "", children)]
    while stack:
        owner, prefix, entries = stack.pop()
        for raw in entries or ():
            component = ex._qi(raw, "Component2")
            name = prefix + str(component.Name2).rsplit("/", 1)[-1]
            suppressed = component.GetSuppression2() == ex._k("swComponentSuppressed", 0)
            doc = None if suppressed else ex._qi(component.GetModelDoc2(), "ModelDoc2")
            reported = component.GetPathName() if suppressed else doc.GetPathName() if doc is not None else ""
            path = Path(reported)
            if not path.is_absolute() or not path.is_file():
                raise OpFailed(f"could not load the saved SolidWorks occurrence {name}")
            path = path.resolve()
            config = str(component.ReferencedConfiguration or "")
            if (name in members or not config or path.suffix.casefold() not in {".sldasm", ".sldprt"}
                    or (references is not None and path not in references.get(owner, set()))):
                raise OpFailed(f"unexpected SolidWorks occurrence in {owner.name}: {name} [{config}] {path}")
            members[name] = {"name": name, "file": str(path), "configuration": config, "suppressed": suppressed,
                             "transform_mm": None if suppressed else matmul(basis, _frame(component))}
            if suppressed:
                continue
            if references is not None and path not in checked:
                require_self_contained(ex, doc, path)
                checked.add(path)
            if path.suffix.casefold() == ".sldasm":
                stack.append((path, name + "/", component.GetChildren()))
            else:
                leaves.append(component)
    return [members[name] for name in sorted(members)], leaves


def verify_members(ex, root_path, component, expected):
    actual, _ = read_members(ex, root_path, component.GetChildren(), frame=invert_rigid(_frame(component)))
    if len(actual) != len(expected):
        raise OpFailed(f"workspace subassembly {component.Name2} has a different native occurrence count")
    for old, new in zip(expected, actual, strict=True):
        if not same_member_identity(old, new):
            raise OpFailed(f"workspace subassembly {component.Name2} changed native occurrence {old['name']}")
        if not same_member_placement(old, new):
            raise OpFailed(f"workspace subassembly {component.Name2} moved internal occurrence {old['name']}")


def same_member_identity(old, new):
    return all(old[key] == new[key] for key in ("name", "file", "configuration", "suppressed"))


def same_member_placement(old, new):
    before, after = old["transform_mm"], new["transform_mm"]
    if before is None or after is None:
        return before is after
    return (all(abs(before[i][j] - after[i][j]) <= 1e-5 for i in range(3) for j in range(3))
            and math.dist([row[3] for row in before[:3]], [row[3] for row in after[:3]]) <= .01)


def solid_bounds(ex, leaves):
    bounds = []
    for component in leaves:
        if component.IsHidden(False):
            continue
        bodies = component_solids(ex, component)
        if not bodies:
            raise OpFailed(f"cannot measure a visible component without solids: {component.Name2}")
        for body in bodies:
            box = _exact_box(ex, placed_solid(ex, component, body))
            if (not all(math.isfinite(value) for value in box)
                    or any(box[i] >= box[i + 3] for i in range(3))):
                raise OpFailed(f"invalid solid bounds for {component.Name2}")
            bounds.append(box)
    if not bounds:
        raise OpFailed("SolidWorks assembly contains no visible solid geometry")
    return [(min(box[i] for box in bounds) / MM, max(box[i + 3] for box in bounds) / MM) for i in range(3)]
