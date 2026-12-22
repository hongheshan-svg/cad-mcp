"""Resolve a saved occurrence into world-space solid bounds and candidate contacts."""
from __future__ import annotations

import math
from itertools import combinations

from .interference_check import _kernel_result, component_solids, placed_solid
from .plate import _exact_box


def measure_solids(ex, components, *, internal=()):
    """Report solid pairs across occurrences and inside selected purchased parts.

    Use only resolved, active occurrences supplied by the caller. Preserve all
    positive regions, including embedded workpieces and same-part overlaps.
    """
    inventory, bodies, pairs = [], [], []
    internal = tuple(internal)
    recoverable = (ValueError, TypeError, IndexError, OSError, getattr(ex.pythoncom, "com_error", OSError))
    if not components or not set(internal).issubset(components):
        raise ValueError("expected resolved component paths")
    for path, component in components.items():
        if component.Name2 != path or component.IsSuppressed() or component.IsHidden(False):
            raise ValueError(f"unexpected or inactive occurrence: {path}")
        solids = component_solids(ex, component)
        if not solids:
            raise ValueError(f"no solids for {path}")
        for i, raw in enumerate(solids):
            body = placed_solid(ex, component, raw)
            box = [v*1000 for v in _exact_box(ex, body)]
            if not all(math.isfinite(x) for x in box) or any(box[n] >= box[n+3] for n in range(3)):
                raise ValueError("invalid native solid bounds")
            # Some vendor imports have a valid envelope but return no positive
            # volume. Preserve their pairs and flag the missing measurement.
            reason = None
            try:
                volume = body.GetMassProperties(1.)[3]*1e9
                if not math.isfinite(volume) or volume <= 0:
                    raise ValueError("invalid solid volume")
            except recoverable as exc:
                volume = None
                reason = str(exc)
            inventory.append(dict(instance=path, index=i, body=ex._qi(raw, "Body2").Name,
                                  volume_error=reason,
                                  configuration=component.ReferencedConfiguration, volume_mm3=volume,
                                  bounds_mm=[box[n] for n in (0, 3, 1, 4, 2, 5)]))
            bodies.append(body)
    modeler = ex._qi(ex.sw.GetModeler(), "Modeler")
    total = 0
    for i, j in combinations(range(len(inventory)), 2):
        a, b = inventory[i], inventory[j]
        if a["instance"] == b["instance"] and a["instance"] not in internal:
            continue
        total += 1
        x, y = a["bounds_mm"], b["bounds_mm"]
        if any(max(x[k], y[k])-min(x[k+1], y[k+1]) > 1e-6 for k in (0, 2, 4)):
            continue
        try:
            check = _kernel_result(ex, modeler, bodies[i], bodies[j], False)
            volume = math.fsum(r["volume_mm3"] for r in check["regions"])
            pairs.append(dict(left=i, right=j, status="positive_volume" if volume else "no_positive_volume",
                              volume_mm3=volume, **check))
        except recoverable as exc:
            pairs.append(dict(left=i, right=j, status="unmeasured", reason=str(exc)))
    return dict(status="hold", production_release=False, solids=inventory, internal=list(internal),
                unmeasured_volumes=[i for i, s in enumerate(inventory) if s["volume_mm3"] is None],
                total=total, separated_by_box=total-len(pairs), pairs=pairs)
