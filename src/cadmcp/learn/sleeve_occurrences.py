"""Locate a measured sleeve in one STEP transfer, without treating solids as BOM rows."""
import hashlib
import io
from itertools import islice
import math

from .locator_walls import _items
from .round_sleeve import _EPS, _inspect
from .step_change import _difference
from .step_pair import _require_solid


_MAX_BYTES = 64 << 20
_MAX_SOLIDS = 4096
_MAX_FACES = 512
_MAX_CHECKS = 96
_SPEC = ("outer_mm", "inner_mm", "length_mm")


def _candidate(body, target):
    """Reject obvious nonmatches before spending full-body Boolean checks."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE

    found = set()
    for i, face in enumerate(_items(body, TopAbs_FACE, "Face")):
        if i >= _MAX_FACES:
            return None
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_Plane:
            continue
        if surface.GetType() != GeomAbs_Cylinder:
            return False
        d = 2*surface.Cylinder().Radius()
        # _inspect groups split walls to within one numerical radius tolerance.
        matches = [key for key in _SPEC[:2] if abs(d-target[key]) <= 3*_EPS]
        if not matches:
            return False
        found.update(matches)
    return len(found) == 2


def _same_position(a, b):
    # A plain annulus has no preferred angular phase or positive axis end.
    ends = ("origin_mm", "end_mm")
    return any(all(math.dist(a[i], b[j]) <= _EPS for i, j in zip(ends, order))
               for order in (ends, ends[::-1]))


def _group(index, row):
    return dict(solid_indices=[index], origin_mm=row["origin_mm"], end_mm=row["end_mm"],
                direction=row["direction"], coincidence_checks=[])


def _scan(bodies, target_index, target, truncated):
    groups = [_group(target_index, target)]
    issues = ["solid_budget"] if truncated else []
    unresolved = []
    checks = 0
    scanned = 1
    for index, body in enumerate(bodies):
        if index == target_index:
            continue
        try:
            candidate = _candidate(body, target)
            if candidate and checks >= _MAX_CHECKS:
                issues.append("candidate_budget")
                break
            scanned += 1
            if candidate is None:
                unresolved.append(index)
                continue
            if not candidate:
                continue
            checks += 1
            row = _inspect(_require_solid(body))
            if any(abs(row[key]-target[key]) > _EPS for key in _SPEC):
                continue
            for group in groups:
                if not _same_position(row, group):
                    continue
                reference = group["solid_indices"][0]
                diff = _difference(bodies[reference], body)
                if not diff["same_solid"]:
                    unresolved.append(index)
                    break
                group["solid_indices"].append(index)
                group["coincidence_checks"].append(dict(reference=reference, index=index,
                                                         common_mm3=diff["common_mm3"],
                                                         added_mm3=diff["added"]["volume_mm3"],
                                                         removed_mm3=diff["removed"]["volume_mm3"]))
                break
            else:
                groups.append(_group(index, row))
        except (ValueError, RuntimeError, ArithmeticError):
            # Failed candidate checks cannot establish that no duplicates exist.
            unresolved.append(index)
    if unresolved:
        issues.append("unresolved_candidates")
    for group in groups:
        group["solid_indices"].sort()
    duplicates = [i for i in groups[0]["solid_indices"] if i != target_index]
    elsewhere = sorted(i for group in groups[1:] for i in group["solid_indices"])
    return dict(complete=not issues, issues=issues, scanned_solids=scanned, candidate_checks=checks,
                unresolved_count=len(unresolved), unresolved_indices=unresolved[:32],
                same_spec_indices=sorted([target_index, *duplicates, *elsewhere]),
                coincident_indices=duplicates, other_position_indices=elsewhere, groups=groups,
                tolerance_mm=_EPS, scope="transferred_solid_geometry_only",
                bom_quantity=None, bom_verified=False)


def inspect_occurrences(data: bytes, sha256: str, solid_index: int) -> dict:
    """Inspect the selected sleeve and report bounded, zero-based geometric occurrences."""
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID

    if not isinstance(data, bytes) or not data or len(data) > _MAX_BYTES:
        raise ValueError("empty STEP or occurrence byte budget exceeded")
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("STEP content changed")
    if type(solid_index) is not int or not 0 <= solid_index < _MAX_SOLIDS:
        raise ValueError("invalid or out-of-budget STEP solid index")
    try:
        reader = STEPControl_Reader()
        if reader.ReadStream("sleeve.step", io.BytesIO(data)) != IFSelect_RetDone or reader.TransferRoots() < 1:
            raise ValueError("cannot transfer STEP geometry")
        bodies = list(islice(_items(reader.OneShape(), TopAbs_SOLID, "Solid"), _MAX_SOLIDS+1))
        if solid_index >= len(bodies):
            raise ValueError("STEP solid index out of range")
        body = bodies[solid_index]
        if next(islice(_items(body, TopAbs_FACE, "Face"), _MAX_FACES, None), None) is not None:
            raise ValueError("target sleeve face budget exceeded")
        target = _inspect(_require_solid(body))
        occurrences = _scan(bodies[:_MAX_SOLIDS], solid_index, target, len(bodies) > _MAX_SOLIDS)
    except (RuntimeError, ArithmeticError) as exc:
        raise ValueError("unable to establish sleeve occurrences") from exc
    return dict(step_sha256=sha256, solid_index=solid_index, **target, occurrences=occurrences)
