"""Compare declared occurrences to STEP solids without relying on STEP entity order."""
from collections import Counter
import math

from ..assembly_step import MAX_PARTS
from ..ir.assembly_resolve import matmul, rotate_xyz, translate
from .step_leaf import _measure
from .step_pair import _bounds, _mounted, _read
from .stepped_flange import compare


def _pose(body):
    lo, hi = _bounds(body)
    return [(a+b)/2 for a, b in zip(lo, hi)], [b-a for a, b in zip(lo, hi)]


def _half_turns(pairs, expected, observed, check):
    """Probe principal-axis reversals of equal-volume, coincident-box mismatches only."""
    found, unresolved = [], []
    limit = 12
    for name, i in pairs[:limit]:
        center, _ = _pose(expected[name])
        to_origin = translate(*(-v for v in center))
        for axis, angles in (("Z", (0, 0, 180)), ("X", (180, 0, 0)), ("Y", (0, 180, 0))):
            rot = matmul(translate(*center), matmul(rotate_xyz(*angles), to_origin))
            row = dict(instance=name, body_index=i, axis=axis, center_mm=center)
            try:
                proof = check(_mounted(expected[name], rot[:3]), observed[i])
            except (ValueError, RuntimeError):
                unresolved.append(row)
                continue
            if proof["matched"]:
                found.append(dict(row, comparison=proof))
    return dict(candidates=found, unresolved=unresolved, truncated=len(pairs)>limit)


def compare_occurrences(rows, sources, verified, data, transform, sweep=None, *, capture=None):
    exported = []
    _measure(None, data, max_count=MAX_PARTS, _capture=exported)
    observed = {n: _mounted(s, transform) for n, s in enumerate(exported, 1)}
    local = {}
    for src in sources.values():
        if src.sha256 not in local:
            local[src.sha256] = _read(verified(src))
        else:
            verified(src)  # Preserve the path and content checks for equivalent files.
    expected = {name: _mounted(local[sources[c.source].sha256], m[:3]) for name, c, m in rows}
    poses = {i: _pose(g) for i, g in observed.items()}
    candidates = {}
    details = {}
    moves = {}
    comparisons = 0

    def check(left, right):
        nonlocal comparisons
        comparisons += 1
        if comparisons > 4*MAX_PARTS:
            raise ValueError("too many overlapping candidates; split the assembly into verified stations")
        return compare(left, right)

    # Bounds prune candidates. Even a single exact box still requires both solid differences.
    for name, shape in expected.items():
        center, span = _pose(shape)
        candidates[name] = valid = []
        for i, (point, extent) in poses.items():
            if math.dist(center, point) <= 1e-4 and math.dist(span, extent) <= 1e-4:
                proof = check(shape, observed[i])
                details[name, i] = proof
                if proof["matched"]:
                    valid.append(i)
    claims = Counter(i for valid in candidates.values() for i in valid)
    bound = {name: valid[0] for name, valid in candidates.items() if len(valid) == 1 and claims[valid[0]] == 1}
    extra = [i for i in observed if not claims[i]]
    unmatched = [name for name, valid in candidates.items() if not valid]
    ambiguous = {name: valid for name, valid in candidates.items() if valid and name not in bound}
    # Never repair a misplaced member by fitting it before comparison. Translation
    # evidence is diagnostic only and must itself be checked against the full solid.
    checks = 0
    truncated = False
    for name in unmatched:
        center, span = _pose(expected[name])
        for i in extra:
            point, extent = poses[i]
            if math.dist(span, extent) > 1e-4 or math.dist(center, point) <= 1e-7:
                continue
            if checks >= MAX_PARTS or comparisons >= 4*MAX_PARTS:
                truncated = True
                break
            checks += 1
            delta = [b-a for a, b in zip(center, point)]
            moved = _mounted(expected[name], translate(*delta)[:3])
            if check(moved, observed[i])["matched"]:
                moves.setdefault(name, []).append(dict(body_index=i, delta_mm=delta))
    shift = None
    if not bound and not ambiguous and len(unmatched) == len(extra) and not truncated and moves:
        # Repeated parts can have several candidate deltas. Only a single vector
        # taking every occurrence to a distinct body indicates a whole-export shift.
        for proposal in min(moves.values(), key=len):
            delta = proposal["delta_mm"]
            matching = [[v["body_index"] for v in moves.get(name, []) if math.dist(v["delta_mm"], delta) <= 1e-6]
                        for name in unmatched]
            if all(len(indices) == 1 for indices in matching) and len({v[0] for v in matching}) == len(extra):
                shift = delta
                break
    issues = []
    if len(expected) != len(observed):
        issues.append("body_count")
    if ambiguous:
        issues.append("ambiguous_geometry")
    if unmatched:
        issues.append("unmatched_occurrences")
    if extra:
        issues.append("unassigned_solids")
    if shift is not None:
        issues.append("common_translation")
    flips = _half_turns([(name, i) for (name, i), proof in details.items()
                         if name in unmatched and i in extra and proof["volume_match"]],
                        expected, observed, check)
    motion = {}
    if sweep:
        from ..linear_sweep import sweep_report
        from .translation import check_translation

        motion["sweep"] = (dict(status="not_run", reason="unverified_geometry", motion_authorized=False)
                           if issues else sweep_report(sweep, {k: observed[i] for k, i in bound.items()},
                                                       check_translation))
    if capture is not None and not issues:
        capture.update({k: observed[i] for k, i in bound.items()})
    return dict(matched=not issues, issues=issues, expected_count=len(rows), observed_count=len(exported), **motion,
                half_turns=flips,
                bound={k: dict(body_index=i, comparison=details[k, i]) for k, i in bound.items()},
                ambiguous=ambiguous, unmatched=unmatched, unassigned=extra,
                rejected_box_matches=[dict(instance=k, body_index=i, comparison=v)
                                      for (k, i), v in details.items() if not v["matched"]],
                translation_candidates=moves, translation_search_truncated=truncated,
                common_translation_mm=shift, body_index_basis="one_based_ascending_volume")
