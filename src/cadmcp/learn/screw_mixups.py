"""One-at-a-time wrong fastener trials against a replayed tap audit."""
from collections import defaultdict
import math

from ..drawing_delivery import Digest, Label
from ..drawing_set import ReviewFile
from ..interference_evidence import confirmed_hits
from ..ir.assembly_resolve import same_frame
from ..ir.common import Strict
from .screw_routes import flat_parts
from .screw_substitution import _align, _measure
from .step_pair import _bounds, _common, _mounted, _overlap
from .step_scene import EPS, _enclosing_box, _near


class MixupReplay(Strict):
    target: Label
    candidate: Label
    assembly_sha256: Digest
    structure: ReviewFile
    interference: ReviewFile


def _axial(site, candidate):
    # A negative reach records the gap before the receiving face. It must not
    # become a positive thread margin or a negative amount of engagement.
    grip = site["dimensions"]["length_mm"] - site["insertion_mm"]
    reach = candidate["length_mm"] - grip
    issues = []
    if reach <= EPS:
        issues.append("does_not_enter")
    if reach > site["thread_depth_mm"] + EPS:
        issues.append("past_callout")
    elif reach > site["insertion_mm"] + site["thread_lower_reserve_mm"] + EPS:
        issues.append("past_lower_thread_limit")
    if reach >= site["pilot_depth_mm"] - EPS:
        issues.append("reaches_open_end" if site["through_pilot"] else "reaches_blind_pilot_end")
    elif not site["through_pilot"] and reach >= site["insertion_mm"] + site["pilot_lower_reserve_mm"] - EPS:
        issues.append("reaches_lower_pilot_limit")
    return dict(grip_mm=grip, signed_reach_mm=reach, gap_to_entry_mm=max(0., -reach),
                signed_thread_reserve_mm=site["thread_depth_mm"]-reach if reach > EPS else None,
                signed_pilot_reserve_mm=site["pilot_depth_mm"]-reach if reach > EPS else None,
                issues=issues)


def _trial(site, candidate, shapes, boxes, budget):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from .step_access import _cylinder

    name, receiver = site["screw"], site["receiver"]
    frame, dims, source = candidate
    pose = _align(frame, _measure(shapes[name])[0])
    placed = _mounted(source, pose)
    box = _enclosing_box(placed)
    row = _axial(site, dims)
    hits, locations, outside = {}, {}, 0.
    for other, shape in shapes.items():
        if other == name or not _near(box, boxes[other]):
            continue
        budget["checked_pairs"] += 1
        if budget["checked_pairs"] > 1024:
            raise ValueError("split screw mix-up study into smaller candidate sets")
        volume, solid = _overlap(placed, shape)
        if not volume:
            continue
        hits[other] = volume
        props = GProp_GProps()
        BRepGProp.VolumeProperties_s(solid, props, True)
        low, high = _bounds(solid)
        locations[other] = dict(centroid_mm=list(props.CentreOfMass().Coord()), body_box_mm=[*low, *high])
        if other == receiver:
            def inside(diameter):
                return _common(solid, _cylinder(site["entry_mm"], site["inward"], diameter/2,
                                                0., site["thread_depth_mm"]))
            outside = volume - (inside(site["dimensions"]["shank_mm"]) - inside(site["pilot_mm"]))
            if not -EPS <= outside <= volume+EPS:
                raise ValueError("invalid wrong-fastener intersection partition")
            if outside > EPS:
                row["issues"].append("outside_tap_annulus")
        else:
            row["issues"].append("other_solid_overlap")
    row["issues"] = sorted(set(row["issues"]))
    return dict(row, candidate_matrix_mm=pose, overlaps_mm3=hits, locations=locations,
                outside_receiver_annulus_mm3=max(0., outside),
                status="geometry_flag" if row["issues"] else "unresolved")


def check_mixups(study, parts, source, paths, shapes, sites, candidates):
    """Use actual seated parts as possible lookalikes, never procurement identifiers."""
    if not candidates or len(candidates) > 32 or len(set(candidates)) != len(candidates):
        raise ValueError("expected 1 to 32 distinct candidate occurrences")
    if not set(candidates) <= parts.keys():
        raise ValueError("missing candidate occurrence")
    if any(site["issues"] for site in sites):
        raise ValueError("resolve baseline screw geometry before simulating mix-ups")
    groups = defaultdict(list)
    for name in candidates:
        groups[parts[name][:2]].append(name)
    digests = {(e.native, e.configuration): e.native_sha256 for e in study.exports}
    boxes = {name: _enclosing_box(body) for name, body in shapes.items()}
    budget = dict(checked_pairs=0)
    rows, excluded = [], []
    for key, occurrences in groups.items():
        shape = source[paths[key]]
        frame, _, dims = _measure(shape)
        info = dict(candidate_occurrences=sorted(occurrences), native_sha256=digests[key],
                    configuration=key[1], dimensions=dims)
        for site in sites:
            name = site["screw"]
            target = site["dimensions"]
            if parts[name][:2] == key:
                excluded.append(dict(screw=name, candidate=info, reason="same_source"))
                continue
            if not math.isclose(dims["shank_mm"], target["shank_mm"], abs_tol=EPS, rel_tol=0):
                excluded.append(dict(screw=name, candidate=info, reason="other_shank_diameter"))
                continue
            result = _trial(site, (frame, dims, shape), shapes, boxes, budget)
            rows.append(dict(screw=name, receiver=site["receiver"], group=site["group"], index=site["index"],
                             original_length_mm=target["length_mm"], candidate=info, **result))
    return dict(**budget, trials=rows, excluded=excluded, independent_trials=True, geometry_only=True,
                all_fasteners_covered=False, purchase_authorized=False, production_release=False,
                status="hold", pending=["material_identity", "actual_thread_fit", "bearing_contact",
                                        "assembly_path", "prevention_method"])


def verify_mixup(study, parts, result, replay, snapshot, report):
    """Match by file content, configuration and pose, even when SW renumbers instances."""
    target = replay.target
    trial, = [t for t in result["mixups"]["trials"] if t["screw"] == target
              and replay.candidate in t["candidate"]["candidate_occurrences"]]
    assembly, actual = flat_parts(snapshot, study.configuration, replay.assembly_sha256)
    if (report["file"] != assembly or replay.assembly_sha256 == study.assembly_sha256
            or len(actual) != len(parts)):
        raise ValueError("expected a new single-substitution assembly")
    hashes = snapshot["native_sha256"]
    digests = {e.native: e.native_sha256 for e in study.exports}
    rename = {}
    for old, (file, config, pose) in parts.items():
        if old == target:
            file, config, _ = parts[replay.candidate]
            pose = trial["candidate_matrix_mm"]
        matches = [key for key, (path, c, m) in actual.items()
                   if hashes[path] == digests[file] and c == config and same_frame(m, pose)]
        if len(matches) != 1 or matches[0] in rename:
            raise ValueError(f"wrong or ambiguous trial pose for {old}")
        rename[matches[0]] = old
    observed = confirmed_hits(report, actual, replay.assembly_sha256, study.configuration,
                              {k: v for k, v in hashes.items() if k != assembly})
    expected = {tuple(sorted(h["components"])): h for h in result["retained_hits"] if target not in h["components"]}
    for name, volume in trial["overlaps_mm3"].items():
        expected[tuple(sorted((target, name)))] = dict(volume_mm3=volume, location=trial["locations"][name])
    errors = []
    for names, hit in observed.items():
        pair = tuple(sorted(rename[n] for n in names))
        predicted = expected.pop(pair, None)
        if predicted is None:
            raise ValueError(f"unexpected trial interference: {pair}")
        delta = abs(hit["volume_mm3"]-predicted["volume_mm3"])
        if not delta <= EPS or not all(math.dist(hit["location"][field], predicted["location"][field]) <= EPS
                                      for field in ("centroid_mm", "body_box_mm")):
            raise ValueError(f"trial interference differs: {pair}")
        errors.append(delta)
    if expected:
        raise ValueError("missing expected trial interference")
    return dict(**replay.model_dump(), status="geometry_replayed", matched_positions=len(rename),
                native_to_original=rename, count=len(observed), max_volume_error_mm3=max(errors, default=0.),
                total_volume_mm3=sum(row["volume_mm3"] for row in observed.values()), production_release=False)
