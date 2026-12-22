"""Trace same-product occurrences by their measured common-frame transforms."""
from __future__ import annotations

from collections import defaultdict
from itertools import product
import math
from typing import Annotated

from pydantic import Field

from .assembly_compare import Occurrence, _check_aliases, _identities
from .drawing_delivery import Label
from .ir.assembly_resolve import identity, matmul
from .ir.common import Strict
from .stepped_joint import _rigid_matrix

_Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
_Vector = Annotated[list[_Number], Field(min_length=4, max_length=4)]


class LocatedOccurrence(Occurrence):
    matrix_mm: list[_Vector] = Field(min_length=4, max_length=4)


_Locations = Annotated[list[LocatedOccurrence], Field(min_length=1, max_length=100_000)]


class PoseCheck(Strict):
    exchange: _Locations
    native: _Locations | None = None
    aliases: dict[Label, Label] = Field(default_factory=dict)
    distance_mm: _Number = Field(default=1e-4, ge=1e-9, le=1)
    angle_deg: _Number = Field(default=1e-5, ge=1e-9, le=1)


def _angle(a, b):
    # Frobenius distance of two proper rotations = 2 sqrt(2) sin(angle / 2).
    squared = sum((a[i][j] - b[i][j])**2 for i in range(3) for j in range(3))
    return math.degrees(2 * math.asin(min(1, math.sqrt(squared / 8))))


def _pairs(rows, aliases, distance, angle):
    cells = defaultdict(list)
    seen = set()
    tested = hits = 0
    for side, row in rows:
        key = (side, tuple(row.path))
        if not row.path or key in seen:
            raise ValueError("expected unique non-root component paths")
        seen.add(key)
        name = aliases.get(row.name, row.name) if side == "exchange" else row.name
        m = _rigid_matrix(row.matrix_mm)
        point = tuple(r[3] for r in m[:3])
        if max(map(abs, point)) > 1e9:
            raise ValueError("component origin outside supported range")
        cell = tuple(math.floor(c / (2 * distance)) for c in point)
        for neighbor in product(*(range(i - 1, i + 2) for i in cell)):
            for other, origin, pose in cells.get((name, neighbor), ()):
                tested += 1
                if tested > 2_000_000:
                    raise ValueError("too many potential matches, narrow the assembly scope")
                delta = math.dist(point, origin)
                if delta <= distance and (turn := _angle(m, pose)) <= angle:
                    hits += 1
                    if hits > 100_000:
                        raise ValueError("too many coincident pairs, narrow the assembly scope")
                    yield name, other, key, delta, turn
        cells[name, cell].append((key, point, m))


def resolved_coincidences(root):
    """Inspect placed IR occurrences, including parents and repeated nested branches."""
    count = items = 0
    sources = {}
    identities = []

    def visit(instances, matrix, path):
        nonlocal count, items
        for inst in instances:
            at = [*path, inst.id]
            count += 1
            items += len(at)
            if count > 100_000 or len(at) > 128 or items > 1_000_000:
                raise ValueError("assembly occurrence limit exceeded")
            world = matmul(matrix, inst.transform)
            src = inst.source
            key = (src.source, src.native_configuration)
            if key not in sources:
                sources[key] = str(len(identities))
                identities.append(key)
            token = sources[key]
            yield "ir", LocatedOccurrence(path=at, name=token, definition=token, matrix_mm=world)
            if src.kind == "assembly":
                yield from visit(src.children, world, at)

    for token, a, b, d, angle in _pairs(visit(root.instances, identity(), []), {}, 1e-4, 1e-5):
        source, config = identities[int(token)]
        yield {"paths": [list(a[1]), list(b[1])], "source": source, "configuration": config,
               "distance_mm": d, "angle_deg": angle}


def check_occurrence_poses(request: PoseCheck) -> dict:
    """Check same-definition coincidences and optional cross-source correspondence."""
    native = request.native or []
    _check_aliases(request.aliases, request.exchange, _identities(native, {}))
    _identities(request.exchange, request.aliases)
    rows = [(side, row) for side, items in (("native", native), ("exchange", request.exchange))
            for row in items]
    edges, conflicts, pairs = defaultdict(list), set(), []
    overlaps = []
    for name, a, b, distance, angle in _pairs(rows, request.aliases, request.distance_mm, request.angle_deg):
        record = {"name": name, "distance_mm": distance, "angle_deg": angle}
        if a[0] == b[0]:
            conflicts.update((a, b))
            pairs.append((a, b))
            overlaps.append(dict(record, side=a[0], paths=[a[1], b[1]]))
        else:
            edges[a].append((b, record))
            edges[b].append((a, record))

    # Repeating a parent also repeats every corresponding child. Keep all pairs.
    coincident = set(pairs)
    for (a, b), report in zip(pairs, overlaps):
        parents = ((a[0], a[1][:-1]), (b[0], b[1][:-1]))
        report["parent_pair_coincident"] = (parents in coincident or parents[::-1] in coincident)

    matches, unresolved = [], []
    if native:
        for side, row in rows:
            key = (side, tuple(row.path))
            candidates = edges.get(key, [])
            if (key not in conflicts and len(candidates) == 1
                    and (target := candidates[0][0]) not in conflicts and len(edges[target]) == 1):
                if side == "native":
                    matches.append(dict(candidates[0][1], native_path=row.path, exchange_path=target[1]))
            else:
                unresolved.append({"side": side, "path": row.path, "name": row.name,
                                   "reason": "ambiguous" if candidates else "unmatched",
                                   "candidates": [k[1] for k, _ in candidates]})
    return {
        "ok": True, "passed": not overlaps and not unresolved, "production_release": False,
        "scope": "common_frame_poses" if native else "same_product_coincidences_only",
        "native_count": len(native), "exchange_count": len(request.exchange),
        "distance_mm": request.distance_mm, "angle_deg": request.angle_deg,
        "aliases": request.aliases, "coincident": overlaps, "matches": matches, "unresolved": unresolved,
    }
