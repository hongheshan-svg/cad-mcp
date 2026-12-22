"""Measure saved assembly occurrences without opening or activating other configurations."""
from __future__ import annotations

import math
from pathlib import Path

from .learn import measure_small_solid


def read_loaded_support(ex, parts):
    components = ex._qi(ex.model, "AssemblyDoc").GetComponents(True) or ()
    if len(components) != 6:
        raise ValueError("expected exactly six top-level components")
    rows, measured = [], {}
    for raw in components:
        component = ex._qi(raw, "Component2")
        doc = ex._qi(component.GetModelDoc2(), "ModelDoc2")
        if doc is None or component.IsSuppressed() or component.GetSuppression2() != 2:
            raise ValueError("unresolved or suppressed component")
        loaded = Path(doc.GetPathName()).resolve()
        if loaded not in parts or Path(component.GetPathName()).resolve() != loaded:
            raise ValueError("unregistered or redirected component")
        config = component.ReferencedConfiguration
        if not config or doc.ConfigurationManager.ActiveConfiguration.Name != config:
            raise ValueError("incorrect active part configuration")
        transform = ex._qi(component.Transform2, "MathTransform").ArrayData
        if not math.isclose(transform[12], 1., rel_tol=1e-9):
            raise ValueError("scaled occurrence")
        matrix = [[transform[j * 3 + i] for j in range(3)] + [1000 * transform[9 + i]] for i in range(3)]
        matrix.append([0., 0., 0., 1.])
        rows.append(dict(instance=component.Name2, configuration=config, suppressed=False, suppression=2,
                         loaded=str(loaded), arm_from_part_mm=matrix))
        role, digest = parts[loaded]
        if role not in measured:
            if not (body := measure_small_solid(ex, doc)):
                raise ValueError(f"expected a single measurable solid for {role}")
            measured[role] = dict(body, file=str(loaded), hash=digest)
    if set(measured) != {"bottom", "top", "spacer"}:
        raise ValueError("missing support parts")
    return dict(**measured, occurrences=rows)
