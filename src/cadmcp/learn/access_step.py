"""Reopen drilled plates strictly, retaining the source's STEP precision if needed."""
import math
import re

from ..traverse_trial import _walls
from .arc_slot import _body
from .step_change import _difference
from .step_pair import _bounds, _read, _require_solid, _write_step
from .step_preserve import _binding, _records
from .step_shoulders import _NUM, _millimetre_binding, _parse


def _precision(rows, solid):
    owner, context = _binding(rows, solid)
    binding = _millimetre_binding(rows, [(owner, context)])
    assigned = re.findall(rb"GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT\(\(#(\d+)\)\)", rows[context][2])
    if len(assigned) != 1 or int(assigned[0]) not in rows:
        raise ValueError("expected one registered STEP uncertainty")
    key = int(assigned[0])
    match = re.fullmatch(rb"UNCERTAINTY_MEASURE_WITH_UNIT\(LENGTH_MEASURE\((" + _NUM.pattern
                         + rb")\),#(\d+),,\)", rows[key][2])
    if not match or int(match[2]) != binding["si_mm"] or not 0 < float(match[1]) <= .1:
        raise ValueError("unsupported STEP length uncertainty in mm")
    return owner, context, key, match[1]


def restore_first_precision(source: bytes, data: bytes) -> bytes:
    """Copy only the registered mm length uncertainty into the first OCCT component.

    Keep the new geometry and its angular units. Refuse a representation covering
    multiple solids or occurrences. Callers must verify every reopened component.
    """
    origin, originals = _parse(source)
    rows, bodies = _parse(data)
    if (len(originals) != 1 or not bodies
            or any(b"AUTOMOTIVE_DESIGN" not in d.partition(b"ENDSEC;")[0] for d in (source, data))):
        raise ValueError("expected one AP214 plate and an AP214 export")
    _, _, _, number = _precision(origin, originals[0])
    owner, context, measure, old = _precision(rows, bodies[0])
    if (any(rows[k][0] != b"AXIS2_PLACEMENT_3D" for k in rows[owner][1][:-1] if k != bodies[0])
            or sum(owner in refs and kind is None for kind, refs, _ in rows.values()) > 1):
        raise ValueError("shared first STEP representation")
    if number == old:
        return data
    # Clone both records so even a shared context cannot change the precision
    # of a second component. Never splice source text, geometry or labels.
    records = _records(data)
    new_context, new_measure = max(rows)+1, max(rows)+2

    def replace(statement, pattern, replacement):
        value, count = re.subn(pattern, replacement, statement)
        if count != 1:
            raise ValueError("unexpected OCCT STEP context syntax")
        return value

    records[owner] = replace(records[owner], rb"#%d\s*\)\s*$" % context, b"#%d)" % new_context)
    ctx = replace(records[context], rb"^#%d\b" % context, b"#%d" % new_context)
    records[new_context] = replace(ctx, rb"GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT\s*\(\s*\(\s*#%d\s*\)\s*\)" % measure,
                                   b"GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#%d))" % new_measure)
    uncertainty = replace(records[measure], rb"^#%d\b" % measure, b"#%d" % new_measure)
    records[new_measure] = replace(uncertainty, rb"LENGTH_MEASURE\s*\(\s*" + re.escape(old) + rb"\s*\)",
                                   b"LENGTH_MEASURE("+number+b")")
    header, separator, _ = data.partition(b"\nDATA;")
    if not separator:
        raise ValueError("expected generated STEP header")
    return header+separator+b"\n"+b";\n".join(records[k] for k in sorted(records))+b";\nENDSEC;\nEND-ISO-10303-21;\n"


def _check_holes(before, after, centers, diameter):
    # Confirm the requested full-height circular removals, not just lost mass.
    delta = _difference(before, after)
    removed = delta["removed"]
    if (not centers or removed["truncated"] or removed["count"] != len(centers)
            or delta["added"]["count"] or not math.isfinite(diameter) or diameter <= 0):
        raise ValueError("expected only separate access holes")
    walls = _walls(after, 2)
    lo, hi = [p[2] for p in _bounds(before)]
    remaining = list(removed["regions"])
    for point in centers:
        if len(point) != 2 or not all(map(math.isfinite, point)):
            raise ValueError("invalid access center")
        if sum(math.dist(w, (*point, diameter, lo, hi)) <= 1e-5 for w in walls) != 1:
            raise ValueError("missing complete access wall")
        center = (*point, (lo+hi)/2)
        matches = [item for item in remaining if math.dist(item["centroid_mm"], center) <= 1e-5]
        if len(matches) != 1:
            raise ValueError("missing or ambiguous access removal region")
        region, = matches
        if not math.isclose(region["volume_mm3"], math.pi*(diameter/2)**2*(hi-lo), rel_tol=1e-7, abs_tol=1e-6):
            raise ValueError("unexpected access hole removal volume")
        remaining.remove(region)


def write_access_step(source: bytes, before, after, centers_mm, diameter_mm) -> bytes:
    """Emit one drilled solid. Context recovery never changes geometric acceptance."""
    _require_solid(before)
    _require_solid(after)
    original, _ = _body(source, "Z")
    if not _difference(original, before)["same_solid"]:
        raise ValueError("registered STEP differs from access stock")
    _check_holes(before, after, centers_mm, diameter_mm)
    raw = _write_step(after)
    try:
        if _difference(after, _read(raw))["same_solid"]:
            return raw
    except (ValueError, RuntimeError):
        pass
    restored = restore_first_precision(source, raw)
    if not _difference(after, _read(restored))["same_solid"]:
        raise ValueError("drilled STEP changed after preserving the source precision")
    return restored
