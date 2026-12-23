"""Bind STEP usage labels to placed leaf definitions, without assuming native IDs."""
import hashlib
import io
import re

from ..geom.step_text import _STEP_ENTITY, _step_statements
from .step_leaf import PlacementOnly, _Index
from .step_structure import _OPT, _REF, _STRING, _USE, _entities, _fields, _name

_LABELS = _fields(b"(" + _STRING + b")", b"(" + _OPT + b")", _OPT, _REF, _REF, b"(" + _OPT + b")")
_TOKEN = re.compile(_STRING + rb"|#(\d{1,12})")
_MAX_BYTES = 16 * 1024**2


def _solid_digest(data):
    """Exact serialization of one solid's dependency graph, modulo file-local IDs.

    This is a trace of copied entities. Different fingerprints can also arise
    from equivalent re-exports and require geometric comparison.
    """
    records, solids = {}, []
    for statement in _step_statements(io.BytesIO(data), len(data), strict=True):
        if match := _STEP_ENTITY.match(statement):
            key = int(match["id"])
            if key in records:
                raise ValueError("duplicate solid dependency")
            records[key] = statement.partition(b"=")[2].strip()
            if match["name"] in (b"MANIFOLD_SOLID_BREP", b"BREP_WITH_VOIDS"):
                solids.append(key)
    if len(solids) != 1:
        raise ValueError("expected one traceable STEP solid")
    order, indices = [solids[0]], {solids[0]: 1}

    def remap(match):
        if match[1] is None:  # Preserve quoted text, even a literal '#123'.
            return match[0]
        key = int(match[1])
        if key not in indices:
            order.append(key)
            indices[key] = len(order)
        return b"#" + str(indices[key]).encode()

    digest = hashlib.sha256()
    for key in order:
        if key not in records:
            raise ValueError("missing solid dependency")
        digest.update(_TOKEN.sub(remap, records[key]) + b";\n")
    return digest.hexdigest()


def _label(raw):
    return None if raw == b"$" or not raw[1:-1].strip() else _name(raw, raw)


def _bindings(data, placements):
    if len(data) > _MAX_BYTES or len(placements) > 4096:
        raise ValueError("STEP identity review budget exceeded")
    index = _Index(io.BytesIO())
    usages = {}

    def visit(key, kind, statement):
        if key > 2_000_000:
            raise ValueError("STEP identity index too sparse")
        index.add(key, kind, statement)
        if kind == _USE:
            match = _LABELS.fullmatch(statement, _STEP_ENTITY.match(statement).end())
            if not match or not (label := _label(match[1])):
                raise ValueError(f"missing STEP usage identifier at #{key}")
            usages[f"#{key}"] = (label, _label(match[2]), _label(match[5]))

    for _ in _entities(data, _visit=visit):
        pass
    parents = {tuple(r["path"][:-1]) for r in placements if r["path"]}
    seen, hashes, rows, unresolved = set(), {}, [], []
    spool = index.spool.getvalue()
    label_chars = extracted_bytes = 0
    for row in placements:
        path = row["path"]
        identifiers = tuple(usages[k][0] for k in path)
        if identifiers in seen:
            raise ValueError("duplicate STEP usage identifier under one parent")
        seen.add(identifiers)
        if tuple(path) in parents:
            continue
        definition = row["definition"]
        if definition not in hashes:
            if len(hashes) >= 128:
                raise ValueError("too many STEP definitions for identity review")
            trace = {}
            try:
                count, extracted = index.extract(spool, int(definition[1:]), identity_trace=trace)
            except PlacementOnly:
                # A placement-only skeleton has no solid identity. Keep its
                # path visible without losing evidence for independent leaves.
                hashes[definition] = None
            else:
                extracted_bytes += len(extracted)
                if extracted_bytes > 2 * _MAX_BYTES:
                    raise ValueError("STEP solid identity review budget exceeded")
                if count != 1:
                    raise ValueError("multiple solids in STEP definition")
                hashes[definition] = dict(trace, brep_sha256=_solid_digest(extracted))
        _, name, designator = usages[path[-1]]
        label_chars += sum(map(len, identifiers)) + len(name or "") + len(designator or "")
        if label_chars > 1_000_000:
            raise ValueError("expanded STEP usage labels too large")
        leaf = dict(**row, identifiers=list(identifiers), usage_name=name, reference_designator=designator)
        if hashes[definition] is None:
            unresolved.append(dict(leaf, reason="placement only without a bound solid"))
        else:
            rows.append(dict(leaf, **hashes[definition]))
    return rows, unresolved


def occurrence_identity(data, placements):
    """Optional exchange-only evidence. Leave the existing pose review usable."""
    result = dict(scope="step_usage_and_single_solid", native_verified=False, geometry_verified=False)
    try:
        rows, unresolved = _bindings(data, placements)
    except ValueError as exc:
        return dict(result, status="unresolved", reason=str(exc))
    if not rows:
        return dict(result, status="unresolved", reason="no bound STEP solids", unresolved=unresolved)
    if unresolved:
        return dict(result, status="partial", leaves=rows, unresolved=unresolved)
    return dict(result, status="bound", leaves=rows)
