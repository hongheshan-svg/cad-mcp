"""Compare explicitly registered roles across repeated stations in one STEP file."""
from collections import Counter, defaultdict
import math

from ..ir.assembly_resolve import invert_rigid, matmul
from ..occurrence_poses import LocatedOccurrence, _angle, _pairs
from ..step_group_manifest import StepGroupManifest
from ..stepped_joint import _rigid_matrix


def _register(identity, groups, reference, anchor):
    if (not isinstance(groups, dict) or len(groups) < 2 or reference not in groups
            or not isinstance(groups[reference], dict) or not 2 <= len(groups[reference]) <= 64
            or anchor not in groups[reference]):
        raise ValueError("expected repeated groups, a reference and an anchor role")
    roles = groups[reference].keys()
    lookup = {tuple(r["identifiers"]): r for r in identity.get("leaves", ())}
    selected = {}
    for name, group in groups.items():
        if not isinstance(group, dict) or group.keys() != roles:
            raise ValueError("every STEP group must have the same roles")
        selected[name] = {}
        for role, path in group.items():
            if (not isinstance(path, (list, tuple)) or not path
                    or not all(isinstance(x, str) and x for x in path)):
                raise ValueError("use complete STEP usage identifier paths")
            member = lookup.pop(tuple(path), None)
            if member is None:
                raise ValueError(f"missing, unresolved or reused STEP usage in {name}/{role}")
            selected[name][role] = member
    definitions = {r["definition"] for group in selected.values() for r in group.values()}
    omitted = [r["identifiers"] for r in lookup.values() if r["definition"] in definitions]
    return selected, omitted


def _delta(expected, actual):
    distance = math.dist([r[3] for r in expected[:3]], [r[3] for r in actual[:3]])
    return distance, _angle(expected, actual)


def _check_plan(selected, expected_poses):
    if not isinstance(expected_poses, dict) or expected_poses.keys() != selected.keys():
        raise ValueError("absolute registration must cover exactly the declared STEP groups")
    for name, roles in selected.items():
        plan = expected_poses[name]
        if not isinstance(plan, dict) or plan.keys() != roles.keys():
            raise ValueError(f"incomplete absolute registration for STEP group {name}")
        for role, matrix in plan.items():
            if not isinstance(matrix, (list, tuple)):
                raise ValueError(f"expected a 4x4 pose for {name}/{role}")
            _rigid_matrix(matrix)
            if any(abs(row[3]) > 1e9 for row in matrix[:3]):
                raise ValueError(f"absolute pose outside supported range for {name}/{role}")


def _exchange_candidates(misplaced, distance, angle):
    """Annotate only unique reciprocal matches. Never repair a registration."""
    locations = []
    for key, (row, expected, actual) in misplaced.items():
        for side, pose in (("expected", expected), ("actual", actual)):
            locations.append((side, LocatedOccurrence(path=list(key), name=row["definition"],
                                                       definition=row["definition"], matrix_mm=pose)))
    candidates = defaultdict(list)
    for _, a, b, *_ in _pairs(locations, {}, distance, angle):
        if a[0] != b[0]:
            predicted, observed = (a, b) if a[0] == "expected" else (b, a)
            candidates[observed[1]].append(predicted[1])
    for key, others in candidates.items():
        if len(others) == 1 and candidates.get(others[0]) == [key]:
            group, role = others[0]
            misplaced[key][0].update(exchange_group=group, exchange_candidate=role)


def _check_manifest(manifest, identity, results, omitted):
    """Count occurrences, including repeats and leaves outside the selected stations."""
    plan = StepGroupManifest.model_validate(manifest)
    issues = []
    if len(results) != plan.group_count:
        issues.append("group_count_mismatch")
    missing_groups, extra_groups = [], []
    if plan.group_ids is not None:
        missing_groups = sorted(set(plan.group_ids) - results.keys())
        extra_groups = sorted(results.keys() - set(plan.group_ids))
        if missing_groups or extra_groups:
            issues.append("group_ids_mismatch")

    roles = next(iter(results.values()))["roles"].keys()
    products, digests = plan.role_products or {}, plan.role_brep_sha256 or {}
    missing_roles = sorted((products.keys() | digests.keys()) - roles)
    extra_roles = sorted(roles - products.keys()) if products else []
    if missing_roles or extra_roles:
        issues.append("role_set_mismatch")
    selected = Counter()
    product_errors = digest_errors = checked = 0
    for group in results.values():
        for role, row in group["roles"].items():
            selected[row["name"]] += 1
            if role in products and row["name"] != products[role]:
                row["issues"].append("manifest_product_mismatch")
                product_errors += 1
            if role in digests:
                checked += 1
                if row["brep_sha256"] != digests[role].lower():
                    row["issues"].append("manifest_brep_mismatch")
                    digest_errors += 1
    if product_errors:
        issues.append("role_product_mismatch")
    if digest_errors:
        issues.append("role_brep_mismatch")

    actual = Counter(row["name"] for row in identity["leaves"])
    actual.update(row["name"] for row in identity.get("unresolved", ()))
    unassigned = actual - selected
    if omitted:
        issues.append("unassigned_same_definitions")
    deltas = []
    if plan.product_counts is not None:
        for name in sorted(actual.keys() | plan.product_counts.keys()):
            expected = plan.product_counts.get(name, 0)
            if actual[name] != expected:
                deltas.append(dict(product=name, expected=expected, actual=actual[name], delta=actual[name]-expected))
        if deltas:
            issues.append("product_count_mismatch")
    elif unassigned:
        # A complete group export must account for any independent leaf products.
        issues.append("unassigned_products")
    return dict(passed=not issues, issues=issues, expected_group_count=plan.group_count,
                actual_group_count=len(results), missing_groups=missing_groups, unexpected_groups=extra_groups,
                missing_roles=missing_roles, unexpected_roles=extra_roles, product_counts=dict(actual),
                unassigned_product_counts=dict(unassigned), product_deltas=deltas,
                role_product_mismatches=product_errors, brep_checked=checked, brep_mismatches=digest_errors,
                geometry_verified=False)


def compare_groups(report, groups, *, reference, anchor, expected_poses=None, manifest: StepGroupManifest | None = None):
    """Use declared role paths, never assign a part to its nearest expected slot."""
    identity, poses = report["occurrence_identity"], report["pose_check"]
    selected, omitted = _register(identity, groups, reference, anchor)
    absolute = expected_poses is not None
    if absolute:
        _check_plan(selected, expected_poses)
    template = selected[reference]
    distance, angle = poses["distance_mm"], poses["angle_deg"]
    ambiguous = {tuple(p) for pair in poses["coincident"] for p in pair["paths"]}
    results, misplaced = {}, {}
    absolute_failed = 0
    for name, group in selected.items():
        transform = matmul(group[anchor]["matrix_mm"], invert_rigid(template[anchor]["matrix_mm"]))
        expected = {k: matmul(transform, r["matrix_mm"]) for k, r in template.items()}
        rows = {}
        for role, member in group.items():
            issues = []
            if tuple(member["path"]) in ambiguous:
                issues.append("coincident")
            if any(member[k] != template[role][k] for k in ("definition", "name", "brep_sha256")):
                issues.append("different_definition")
            offset, turn = _delta(expected[role], member["matrix_mm"])
            if offset > distance or turn > angle:
                issues.append("unexpected_pose")
            rows[role] = dict(identifiers=member["identifiers"], path=member["path"],
                              name=member["name"], definition=member["definition"],
                              brep_sha256=member["brep_sha256"], unverified_surface=member.get("unverified_surface"),
                              distance_mm=offset, angle_deg=turn, issues=issues)
            if absolute:
                # Never adjust the registration using a measured anchor. Even
                # the reference station itself can be displaced or rotated.
                plan, actual = expected_poses[name][role], member["matrix_mm"]
                error, rotation = _delta(plan, actual)
                rows[role].update(absolute_distance_mm=error, absolute_angle_deg=rotation,
                                  absolute_delta_mm=[actual[i][3]-plan[i][3] for i in range(3)])
                if error > distance or rotation > angle:
                    if not issues or issues == ["unexpected_pose"]:
                        misplaced[name, role] = rows[role], plan, actual
                    issues.append("unexpected_absolute_pose")
                    absolute_failed += 1
            elif issues == ["unexpected_pose"]:
                misplaced[name, role] = rows[role], expected[role], member["matrix_mm"]
        results[name] = dict(from_reference_mm=transform, roles=rows)
    _exchange_candidates(misplaced, distance, angle)
    check = _check_manifest(manifest, identity, results, omitted) if manifest is not None else None
    failed = sum(bool(row["issues"]) for group in results.values() for row in group["roles"].values())
    manifest_ok = check is None or check["passed"]
    return dict(scope="registered_step_group_poses", sha256=report["sha256"]["step"],
                reference=reference, anchor=anchor, distance_mm=distance, angle_deg=angle,
                groups=results, checked=len(selected)*len(template), failed=failed,
                absolute_checked=absolute, absolute_failed=absolute_failed, coverage_complete=not omitted and manifest_ok,
                passed=not failed and (not absolute or not omitted) and manifest_ok,
                unassigned_same_definitions=omitted, unresolved_leaves=identity.get("unresolved", []),
                native_verified=False, geometry_verified=False, production_release=False,
                **({"manifest_check": check} if check is not None else {}))
