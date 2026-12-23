"""Rigid STEP assembly placements in the root representation frame.

Only explicit 3D frames in millimetre contexts are supported. No geometry,
materials, BOM exclusions or physical contact are inferred from these frames.
"""
from __future__ import annotations

from functools import lru_cache
import math
import re

from ..ir.assembly_resolve import identity, invert_rigid, matmul
from ..geom.step_text import _STEP_NUMBER
from .step_structure import _STRING, step_occurrences

_MAX_RECORDS = 600_000
_MAX_BYTES = 48 * 1024**2
_KEEP = {
    None, b"AXIS2_PLACEMENT_3D", b"CARTESIAN_POINT", b"DIRECTION",
    b"SHAPE_REPRESENTATION", b"ADVANCED_BREP_SHAPE_REPRESENTATION",
    b"PRODUCT_DEFINITION_SHAPE", b"SHAPE_DEFINITION_REPRESENTATION",
    b"ITEM_DEFINED_TRANSFORMATION", b"CONTEXT_DEPENDENT_SHAPE_REPRESENTATION",
    b"PROPERTY_DEFINITION", b"SHAPE_ASPECT", b"MANIFOLD_SOLID_BREP",
}
_REF = rb"#(\d{1,12})"
_REFS = rb"(#\d{1,12}(?:,#\d{1,12})*+)"
_PAIR = _REF + b"," + _REF
_SHAPE = re.compile(rb"PRODUCT_DEFINITION_SHAPE\('',(?:''|\$)," + _REF + rb"\)")
_PROPERTY = re.compile(rb"PROPERTY_DEFINITION\('',''," + _REF + rb"\)")
_ASPECT = re.compile(rb"SHAPE_ASPECT\('',''," + _REF + rb",\.F\.\)")
_SOLID_REP = re.compile(rb"SHAPE_REPRESENTATION\('',\(" + _REF + rb"\)," + _REF + rb"\)")
_SOLID = re.compile(rb"MANIFOLD_SOLID_BREP\(''," + _REF + rb"\)")
_REP = re.compile(rb"(?:ADVANCED_BREP_)?SHAPE_REPRESENTATION\('',\(" + _REFS + rb"\)," + _REF + rb"\)")
_CONTEXT = re.compile(
    rb"\(GEOMETRIC_REPRESENTATION_CONTEXT\(3\)"
    rb"(?:GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT\(\(#\d+(?:,#\d+)*+\)\))?"
    rb"GLOBAL_UNIT_ASSIGNED_CONTEXT\(\(" + _REFS + rb"\)\)REPRESENTATION_CONTEXT\('',''\)\)"
)
_MM = b"(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.))"
_ANGLE = re.compile(
    rb"\((?:CONVERSION_BASED_UNIT\('',#\d+\)NAMED_UNIT\(\*\)PLANE_ANGLE_UNIT\(\)"
    rb"|NAMED_UNIT\(\*\)PLANE_ANGLE_UNIT\(\)SI_UNIT\(\$,\.RADIAN\.\)"
    rb"|NAMED_UNIT\(\*\)SI_UNIT\(\$,\.STERADIAN\.\)SOLID_ANGLE_UNIT\(\))\)"
)
_REL = re.compile(
    rb"\(REPRESENTATION_RELATIONSHIP\('',(?:''|\$)," + _PAIR + rb"\)"
    rb"REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION\(" + _REF + rb"\)"
    rb"SHAPE_REPRESENTATION_RELATIONSHIP\(\)\)"
)
_TRANSFORM = re.compile(rb"ITEM_DEFINED_TRANSFORMATION\('',(?:''|\$)," + _PAIR + rb"\)")
_AXIS = re.compile(rb"AXIS2_PLACEMENT_3D\(''," + b",".join([_REF] * 3) + rb"\)")
_VECTOR = rb"\('',\(" + b",".join([_STEP_NUMBER] * 3) + rb"\)\)"
_XYZ = re.compile(b"CARTESIAN_POINT" + _VECTOR)
_DIRECTION = re.compile(b"DIRECTION" + _VECTOR)
_SDR = re.compile(rb"SHAPE_DEFINITION_REPRESENTATION\(" + _PAIR + rb"\)")
_CDSR = re.compile(rb"CONTEXT_DEPENDENT_SHAPE_REPRESENTATION\(" + _PAIR + rb"\)")


def _cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _unit(vector):
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm < 1e-12:
        raise ValueError("invalid STEP direction")
    return [x / norm for x in vector]


def _refs(raw):
    return [int(s[1:]) for s in raw.split(b",")]


def _index(data):
    records = {}
    representations, placements = [], []
    total = 0

    def visit(key, kind, statement):
        nonlocal total
        if kind not in _KEEP:
            return
        raw = statement.partition(b"=")[2]
        total += len(raw)
        if total > _MAX_BYTES or len(records) >= _MAX_RECORDS or len(raw) > 1024**2:
            raise ValueError("STEP placement index too large")
        records[key] = raw
        if kind == b"SHAPE_DEFINITION_REPRESENTATION":
            representations.append(key)
        elif kind == b"CONTEXT_DEPENDENT_SHAPE_REPRESENTATION":
            placements.append(key)

    rows = step_occurrences(data, _visit=visit)
    return rows, records, representations, placements


def step_placements(data: bytes) -> list[dict]:
    """Return path, product name, definition and row-major matrix_mm per occurrence.

    The last column is translation in mm. Each matrix acts on column vectors.
    Reject ambiguous ownership, unsupported frames or incomplete chains.
    """
    rows, records, representations, placements = _index(data)

    @lru_cache(maxsize=4096)
    def normalized(key):
        # Remove quoted labels before stripping whitespace. Reject split numbers.
        raw = re.sub(_STRING, b"''", records.get(key, b""))
        if re.search(rb"[\w.+#-]\s+[\w.+-]", raw):
            raise ValueError(f"split STEP token at #{key}")
        return b"".join(raw.split())

    def fields(key, pattern):
        match = pattern.fullmatch(normalized(key))
        if not match:
            raise ValueError(f"missing or unsupported STEP placement record #{key}")
        return match.groups()

    def ids(key, pattern):
        return tuple(map(int, fields(key, pattern)))

    @lru_cache(maxsize=4096)
    def frame(key):
        origin, z_id, x_id = ids(key, _AXIS)
        p = list(map(float, fields(origin, _XYZ)))
        z, x = [_unit(list(map(float, fields(i, _DIRECTION)))) for i in (z_id, x_id)]
        if not all(map(math.isfinite, p)) or abs(sum(a * b for a, b in zip(z, x))) > 1e-8:
            raise ValueError(f"invalid STEP frame #{key}")
        y = _unit(_cross(z, x))
        return [list(row) for row in zip(_cross(y, z), y, z, p)] + [[0., 0., 0., 1.]]

    owner, items, products, properties = {}, {}, {}, {}
    for key in representations:
        shape, rep = ids(key, _SDR)
        if prop := _PROPERTY.fullmatch(normalized(shape)):
            # Creo may describe a solid's properties via an extra representation.
            # Resolve this only after indexing the actual product representations.
            aspect_shape, = ids(int(prop[1]), _ASPECT)
            if rep in properties:
                raise ValueError("ambiguous STEP solid property representation")
            properties[rep] = aspect_shape
            continue
        definition, = ids(shape, _SHAPE)
        if definition in owner or rep in items:
            raise ValueError("ambiguous STEP shape representation")
        member_list, context = fields(rep, _REP)
        units, = fields(int(context), _CONTEXT)
        resolved = [normalized(u) for u in _refs(units)]
        if resolved.count(_MM) != 1 or any(u != _MM and not _ANGLE.fullmatch(u) for u in resolved):
            raise ValueError("STEP representation lacks an unambiguous mm length unit")
        owner[definition] = rep
        items[rep] = set(_refs(member_list))
        products[shape] = rep, int(context)

    for rep, shape in properties.items():
        solid, context = ids(rep, _SOLID_REP)
        fields(solid, _SOLID)
        if rep in items or shape not in products:
            raise ValueError("unbound STEP solid property representation")
        primary, product_context = products[shape]
        if context != product_context or solid not in items[primary]:
            raise ValueError("STEP solid property ownership mismatch")

    by_link = {}
    for key in placements:
        relation, shape = ids(key, _CDSR)
        link, = ids(shape, _SHAPE)
        if link in by_link:
            raise ValueError(f"ambiguous STEP placement of #{link}")
        by_link[link] = relation

    definitions = {tuple(r["path"]): int(r["definition"][1:]) for r in rows}
    if set(definitions.values()) != owner.keys() or {int(p[-1][1:]) for p in definitions if p} != by_link.keys():
        raise ValueError("incomplete or unrelated STEP placement coverage")

    @lru_cache(maxsize=8192)
    def local(link, parent, child):
        first, second, transform = ids(by_link[link], _REL)
        a, b = ids(transform, _TRANSFORM)
        if {first, second} != {parent, child} or a not in items[first] or b not in items[second]:
            raise ValueError(f"STEP frame ownership mismatch at #{link}")
        # Creo and SolidWorks may serialize the representation pair in opposite orders.
        parent_axis, child_axis = (a, b) if first == parent else (b, a)
        return matmul(frame(parent_axis), invert_rigid(frame(child_axis)))

    world = {}
    for row in rows:
        path = tuple(row["path"])
        m = identity()
        if path:
            parent = path[:-1]
            link = int(path[-1][1:])
            m = matmul(world[parent], local(link, owner[definitions[parent]], owner[definitions[path]]))
            if not all(math.isfinite(v) for r in m for v in r):
                raise ValueError("non-finite STEP transform")
        world[path] = row["matrix_mm"] = m
    return rows
