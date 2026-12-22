"""Bind cup duty to the as-registered product and the tested seat patterns."""
from itertools import combinations
import math

from ..ir.assembly_resolve import invert_rigid, matmul
from ..model_payload import combined, estimate
from ..pickup_vacuum import load_case, pressure_screen
from .bank_pickup import _rotate
from .step_pair import _mounted, shared_interior
from .translation import _distance
from .tripod import SupportVariant


def _payload(q, solids, frame):
    duty = q.vacuum
    head = q.source
    # Contact surface coordinates have +Y normal. For pickup loads +Z is up.
    process = [frame[0], [-v for v in frame[2]], frame[1], frame[3]]
    world = matmul(process, invert_rigid(head.contact.target_world_mm))
    if math.dist(_rotate(world, duty.up_world), (0., 0., 1.)) > 1e-7:
        raise ValueError("vacuum study requires a horizontal upper contact face")
    members, bodies = {}, {}
    for ref in [head.contact, *head.witnesses]:
        k = ref.name
        pose = matmul(world, ref.target_world_mm)
        transform = [pose[i][j] for j in range(3) for i in range(3)]
        transform.extend(row[3]/1000 for row in pose[:3])
        transform.extend([1., 0., 0., 0.])
        variant = SupportVariant(file=k, sha256=q.products[k].sha256, transform=transform)
        bodies[k] = _mounted(solids[k], pose[:3])
        item = estimate(duty.payloads[k], variant, bodies[k])
        if item.get("issue"):
            raise ValueError("native mass and registered STEP disagree: "+k)
        members[k] = item
    pairs = []
    for a, b in combinations(bodies, 2):
        gap, overlap = _distance(bodies[a], bodies[b], (0., 0., 0.))
        pairs.append(dict(pair=[a, b], gap_mm=gap, overlap_mm3=overlap))
    first, *others = members.values()
    return combined(first, others), members, pairs, world


def _archive(q, solids, alternate):
    from ..model_payload import _integrate

    ref = q.vacuum.total_reference
    other = ref.alternative
    volume, _, _ = _integrate(alternate)
    delta = abs(volume-other.reported_volume_mm3)
    volume_matches = delta <= other.volume_tolerance_mm3
    item = next(r for r in [q.source.contact, *q.source.witnesses] if r.name == other.counterpart)
    original = _mounted(solids[item.name], item.held_world_mm[:3])
    archived = _mounted(alternate, other.held_world_mm[:3])
    witness = shared_interior(original, archived, margin_mm=1e-5)
    active = math.fsum(m.frame.mass_kg for m in q.vacuum.payloads.values())
    total = active+other.reported_mass_kg
    matches = abs(total-ref.mass_kg) <= ref.rounding_kg/2+1e-12
    return dict(active_native_kg=active, with_alternative_kg=total, matches_rounded_reference=matches,
                step_volume_mm3=volume, volume_difference_mm3=delta, volume_matches=volume_matches,
                witness=witness, possible_double_count=matches and witness["status"] == "shared_interior",
                applied_to_payload=False, actual_mass_verified=False)


def review_vacuum(q, solids, frame, trials, *, alternate=None):
    duty = q.vacuum
    mass, members, pairs, world = _payload(q, solids, frame)
    issues = []
    audit = None
    if duty.total_reference and duty.total_reference.alternative:
        if alternate is None:
            raise ValueError("missing archived alternative solid")
        audit = _archive(q, solids, alternate)
        if not audit["volume_matches"]:
            issues.append("archive_alternative_volume_mismatch")
        if audit["possible_double_count"]:
            issues.append("possible_alternative_double_count")
    if duty.total_reference and duty.total_reference.mass_kg > mass["mass_upper_kg"]:
        issues.append("reference_mass_exceeds_model")
    if any(p["overlap_mm3"] > 1e-6 for p in pairs):
        issues.append("registered_product_overlap")
    # Model inputs supply upper bounds only. A simultaneous upper-mass case
    # is useful for sensitivity, but cannot replace the full centroid envelope.
    fixed = dict(mass, center_error_mm=mass["center_error_at_upper_masses_mm"])
    fixed["center_z_bounds_mm"] = [mass["center_mm"][2]+s*fixed["center_error_mm"][2] for s in (-1, 1)]
    error = duty.position_error_mm
    if error > q.radial_reserve_mm:
        issues.append("registration_exceeds_radial_reserve")
    rows = []
    for i, trial in enumerate(trials):
        pitch = trial["pitch_mm"]
        cases = {k: load_case(duty, v, mass, pitch, error) for k, v in duty.motions.items()}
        upper = {k: load_case(duty, v, fixed, pitch, error) for k, v in duty.motions.items()}
        options = {}
        for label, option in duty.options.items():
            checked = cases
            if option.capacity:
                checked = {k: load_case(duty, v, mass, pitch, error, option.capacity)
                           for k, v in duty.motions.items()}
            screen = pressure_screen(option, checked, q.radius_mm)
            if option.capacity:
                screen["joint_cases"] = checked
            options[label] = screen
        rows.append(dict(trial_index=i, pitch_mm=pitch, cases=cases, fixed_mass_diagnostic=upper,
                         contact_and_geometry_candidate=trial["geometry_candidate"] and
                         error <= q.radial_reserve_mm and not any(c["issues"] for c in cases.values()),
                         options=options))
    if not any(t["contact_and_geometry_candidate"] for t in rows):
        issues.append("no_common_footprint_and_load_case")
    if not any(t["contact_and_geometry_candidate"] and not option["issues"]
               for t in rows for option in t["options"].values()):
        issues.append("no_combined_vacuum_candidate")
    conditions = duty.model_dump(mode="json", exclude={"payloads": True,
        "total_reference": {"alternative": {"source": {"native", "step"}}}})
    extra = {}
    if duty.reselection:
        from ..pickup_reselection import search_cups

        extra["reselection"] = search_cups(q, trials, mass)
    return dict(**extra, status="hold", issues=issues, conditions=conditions, reference_audit=audit,
                scope="source_head_horizontal_translation_only", load_from_world_mm=world,
                components=members, pairs=pairs, mass=mass, trials=rows, preferred=None,
                assembly_retention_verified=False, seal_verified=False, lifting_verified=False,
                motion_authorized=False, purchase_authorized=False, production_release=False)
