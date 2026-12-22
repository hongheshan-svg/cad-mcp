"""Compare an independent mounting schedule with declarations and measured walls."""

from collections import defaultdict
from collections.abc import Sequence

from .ir.assembly import MountingSite
from .stepped_joint import check


def _validated(sites):
    if not isinstance(sites, (list, tuple)):
        raise ValueError("expected a list or tuple of mounting sites")
    # Revalidate even typed inputs before serialization can coerce an invalid
    # mutation or drop data. MountingSite and both optional profiles opt in.
    return [MountingSite.model_validate(s) for s in sites]


def _key(site):
    # Nominal IDs and coordinates must agree exactly. Measurement tolerance
    # applies to physical walls only, never to changes in design intent.
    return site.tap, site.plate, site.entry_mm


def check_mounting_coverage(required: Sequence[MountingSite | dict], declared: Sequence[MountingSite | dict],
                            parts: dict) -> dict:
    """Recheck the required holes against raw occurrence bore measurements.

    Supply a separately maintained requirement list, AssemblySpec.mounting_sites
    and the same parts mapping used by stepped_joint.check, all in one pose.
    A declaration-based summary cannot establish coverage. This function does
    not authenticate the pose, source files or completeness of the baseline.
    """
    targets, candidates = _validated(required), _validated(declared)
    keys = {_key(s) for s in targets}
    if not targets or len(keys) != len(targets):
        raise ValueError("expected a nonempty schedule with unique mounting locations")
    if not isinstance(parts, dict):
        raise ValueError("expected raw occurrence bore measurements")

    by_key = defaultdict(list)
    unexpected = []
    for i, candidate in enumerate(candidates):
        key = _key(candidate)
        if key not in keys:
            unexpected.append(dict(index=i, declaration=candidate.model_dump(mode="json")))
        by_key[key].append(i)

    # One joint check for all observable requirements retains cross-site
    # detection of reused faces. Never drop a requirement with missing parts.
    expected = [s.model_dump(mode="json") for s in targets]
    visible = [i for i, site in enumerate(targets) if site.tap in parts and site.plate in parts]
    measured = {}
    if visible:
        ids = {key for i in visible for key in (targets[i].tap, targets[i].plate)}
        result = check(dict(parts={k: parts[k] for k in ids}, sites=[expected[i] for i in visible],
                            tolerance_mm=0.01))
        measured = dict(zip(visible, result["sites"], strict=True))

    rows = []
    for i, site in enumerate(targets):
        indices = by_key[_key(site)]
        issues = []
        row = dict(required=expected[i], declared_indices=indices, measured=measured.get(i), issues=issues)
        if not indices:
            issues.append("missing_declaration")
        elif len(indices) > 1:
            issues.append("duplicate_declaration")
        else:
            candidate = candidates[indices[0]].model_dump(mode="json")
            # Compare each whole nested declaration, including its evidence
            # basis and signed offset. Missing and added fields both matter.
            differences = {k: candidate.get(k) for k in sorted(expected[i].keys() | candidate.keys())
                           if k not in candidate or k not in expected[i] or candidate[k] != expected[i][k]}
            if differences:
                issues.append("declaration_mismatch")
                row["declared_differences"] = differences
        if i not in measured:
            issues.append("missing_measurement")
            row["missing_parts"] = [k for k in (site.tap, site.plate) if k not in parts]
        elif measured[i]["issues"]:
            issues.append("measurement_failed")
        rows.append(row)

    matched = sum(not row["issues"] for row in rows)
    return dict(passed=matched == len(targets) and not unexpected, total=len(targets), declared=len(candidates),
                measured=len(measured), measured_matched=sum(not m["issues"] for m in measured.values()),
                matched=matched, tolerance_mm=0.01, unexpected_declarations=unexpected, sites=rows)
