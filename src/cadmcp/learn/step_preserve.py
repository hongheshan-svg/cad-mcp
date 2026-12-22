"""Carry one registered AP214 B-rep into a generated assembly without refitting its trims."""
import re

from .step_shoulders import _millimetre_binding, _parse
from .step_structure import _entities, _STRING


def _closure(rows, root):
    found, pending = set(), [root]
    while pending:
        key = pending.pop()
        if key not in rows:
            raise ValueError("missing entity in solid graph")
        if key not in found:
            found.add(key)
            pending.extend(rows[key][1])
    return found


def _records(data):
    out = {}
    for _ in _entities(data, _visit=lambda key, kind, s: out.update({key: s})):
        pass
    return out


def _binding(rows, solid):
    reps = [(key, refs[-1]) for key, (kind, refs, _) in rows.items()
            if kind == b"ADVANCED_BREP_SHAPE_REPRESENTATION" and solid in refs[:-1]]
    _millimetre_binding(rows, reps)
    return reps[0]


def preserve_first_solid(data, source):
    """Retain the generated component placement. Caller must compare every reopened solid."""
    local, targets = _parse(data)
    foreign, originals = _parse(source)
    if (not targets or len(originals) != 1 or foreign[originals[0]][0] != b"MANIFOLD_SOLID_BREP"
            or b"AUTOMOTIVE_DESIGN" not in source.split(b"ENDSEC;", 1)[0]
            or b"AUTOMOTIVE_DESIGN" not in data.split(b"ENDSEC;", 1)[0]):
        raise ValueError("expected a single AP214 source B-rep")
    old, new = targets[0], originals[0]
    owner, context = _binding(local, old)
    _, source_context = _binding(foreign, new)
    discard = _closure(local, old)
    if any(r in discard and (n, r) != (owner, old)
           for n, (_, refs, _) in local.items() if n not in discard for r in refs):
        raise ValueError("generated solid shares geometry with another component")
    shape, units = _closure(foreign, new), _closure(foreign, source_context)
    if any(foreign[k][0] == b"SURFACE_CURVE" for k in shape):
        # For a re-export of an already drilled part the parametric edge
        # curves belong to the new B-rep. Preserve only its local precision.
        from .access_step import restore_first_precision

        return restore_first_precision(source, data)
    # Limit this path to analytic trimmed faces and ordinary edge curves.
    # Discard appearance, annotations, ancillary surfaces and source names.
    allowed = set(b"""MANIFOLD_SOLID_BREP CLOSED_SHELL ADVANCED_FACE FACE_OUTER_BOUND FACE_BOUND
                      EDGE_LOOP ORIENTED_EDGE EDGE_CURVE VERTEX_POINT CARTESIAN_POINT DIRECTION
                      AXIS2_PLACEMENT_3D CIRCLE LINE VECTOR CYLINDRICAL_SURFACE PLANE CONICAL_SURFACE
                      B_SPLINE_CURVE_WITH_KNOTS TOROIDAL_SURFACE SPHERICAL_SURFACE ELLIPSE""".split())
    if (any(foreign[k][0] not in allowed for k in shape) or len(units) > 32
            or any(foreign[k][0] not in (None, b"UNCERTAINTY_MEASURE_WITH_UNIT",
                                         b"PLANE_ANGLE_MEASURE_WITH_UNIT") for k in units)):
        raise ValueError("unsupported embedded solid or unit context")
    records = _records(data)
    original = _records(source)
    for key in discard:
        del records[key]
    offset = max(local)
    ids = {k: i for i, k in enumerate(sorted(shape | units), offset+1)}
    ids[new] = old
    for k, mapped in ids.items():
        # Quoted strings may themselves contain references. Keep only the
        # conversion label needed for interpreting angular units.
        def label(match):
            return b"'DEGREE'" if k in units and match[0].upper() == b"'DEGREE'" else b"''"

        statement = re.sub(_STRING, label, original[k])
        records[mapped] = re.sub(rb"#(\d+)", lambda m: b"#%d" % ids[int(m[1])], statement)
    suffix = rb"#%d\s*\)\s*$" % context
    records[owner], changed = re.subn(suffix, b"#%d)" % ids[source_context], records[owner])
    if changed != 1:
        raise ValueError("generated context binding changed")
    header, separator, _ = data.partition(b"\nDATA;")
    if not separator:
        raise ValueError("unknown generated STEP header")
    return header+separator+b"\n"+b";\n".join(records[k] for k in sorted(records))+b";\nENDSEC;\nEND-ISO-10303-21;\n"
