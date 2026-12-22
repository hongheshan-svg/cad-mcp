"""Locate smooth-shank overlaps in specified tap groups without waiving a collision."""
from itertools import combinations
import math

from pydantic import Field, model_validator

from ..drawing_delivery import Digest, Label
from ..drawing_set import ReviewFile, ReviewedSheet
from ..ir import PartSpec
from ..interference_evidence import confirmed_hits
from ..ir.assembly_resolve import apply
from ..ir.common import Strict
from ..ir.resolve import resolve_part
from .screw_routes import RegisteredScrews
from .screw_substitution import _bands, _measure
from .step_pair import _bounds, _common, _mounted, _overlap
from .step_scene import EPS, _StepSources, _enclosing_box, _near


class TapMember(Strict):
    native_sha256: Digest
    configuration: Label
    part: PartSpec
    groups: list[Label] = Field(min_length=1, max_length=16)
    drawing: ReviewedSheet | None = None
    revision: Label | None = Field(None, description="图签有版次时须填期望版次，未标版次的图纸保持待核")
    saved_notes: ReviewFile | None = None

    @model_validator(mode="after")
    def coherent(self):
        if len(set(self.groups)) != len(self.groups) or ((self.saved_notes or self.revision) and not self.drawing):
            raise ValueError("expected unique tap groups and a drawing for sheet evidence")
        return self


class TapAudit(RegisteredScrews):
    interference: ReviewFile
    receivers: list[TapMember] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique_receivers(self):
        keys = {(r.native_sha256, r.configuration) for r in self.receivers}
        if len(keys) != len(self.receivers) or not keys <= {(e.native_sha256, e.configuration) for e in self.exports}:
            raise ValueError("missing or repeated receiver file and configuration")
        return self


def _replay(shapes, hits):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    boxes = {n: _enclosing_box(s) for n, s in shapes.items()}
    intersections = {}
    checked = 0
    for pair in combinations(sorted(shapes), 2):
        a, b = pair
        if not _near(boxes[a], boxes[b]):
            continue
        checked += 1
        if checked > 512:
            raise ValueError("more than 512 potentially intersecting pairs")
        volume, solid = _overlap(shapes[a], shapes[b])
        if not volume:
            continue
        if pair not in hits:
            raise ValueError(f"STEP overlap absent from interference report: {pair}")
        row = hits[pair]
        props = GProp_GProps()
        BRepGProp.VolumeProperties_s(solid, props, True)
        low, high = _bounds(solid)
        if (abs(volume-row["volume_mm3"]) > EPS
                or not math.dist(props.CentreOfMass().Coord(), row["location"]["centroid_mm"]) <= EPS
                or not math.dist([*low, *high], row["location"]["body_box_mm"]) <= EPS):
            raise ValueError(f"STEP overlap measurements differ: {pair}")
        intersections[pair] = (solid, volume)
    if intersections.keys() != hits.keys():
        raise ValueError("interference report contains an unmatched pair")
    return intersections, checked


def _sites(study, parts, drawings):
    sites = []
    for member, drawing in zip(study.receivers, drawings, strict=True):
        export, = [e for e in study.exports if (e.native_sha256, e.configuration)
                   == (member.native_sha256, member.configuration)]
        resolved = resolve_part(member.part)
        for group in member.groups:
            hole, = [h for h in resolved.holes if h.name == group]
            if (hole.type != "tapped" or not 0 < hole.drill < hole.nominal
                    or not 0 < hole.thread_depth <= hole.depth or hole.csink):
                raise ValueError("expected a straight tap without an entry chamfer")
            for name, (file, config, pose) in parts.items():
                if (file, config) != (export.native, export.configuration):
                    continue
                if name in study.screws:
                    raise ValueError("receiver cannot also be a screw")
                for inst in hole.instances:
                    entry = apply(pose, inst.xyz)
                    inward = [-sum(a*b for a, b in zip(row[:3], inst.normal)) for row in pose[:3]]
                    site = dict(receiver=name, group=group, index=inst.index, entry_mm=entry, inward=inward,
                                part_no=member.part.part_no, callout=hole.callout, through_pilot=hole.through,
                                drawing=drawing[group] if drawing else None)
                    sites.append((site, hole))
                    if len(sites) > 512:
                        raise ValueError("more than 512 receiving holes")
    return sites


def tap_partition(entry, inward, radius, pilot, depth, intersection):
    """Measure the part of an intersection inside a finite, coaxial thread annulus."""
    from .step_access import _cylinder

    if not 0 < pilot < radius or depth < 0 or not math.isclose(math.hypot(*inward), 1., abs_tol=1e-9):
        raise ValueError("invalid tap annulus")
    expected = math.pi*(radius**2-pilot**2)*depth
    inside = volume = 0.
    if intersection:
        solid, volume = intersection
        if depth > EPS:
            def contained(r):
                return _common(solid, _cylinder(entry, inward, r, 0., depth))
            inside = contained(radius)-contained(pilot)
    outside, missing = volume-inside, expected-inside
    if min(inside, outside, missing) < -EPS:
        raise ValueError("invalid tap overlap partition")
    return dict(overlap_mm3=volume, expected_annulus_mm3=expected, inside_mm3=max(0., inside),
                outside_mm3=max(0., outside), missing_mm3=max(0., missing))


def _compare(screw, frame, dims, shapes, site, hole, intersection):
    receiver = site["receiver"]
    start = apply(frame, site["entry_mm"])[2]
    length = dims["length_mm"]-start
    radius, pilot = hole.nominal/2, hole.drill/2
    issues = []
    walls = _bands(_mounted(shapes[receiver], frame), True)
    if (len(walls) != 1 or math.dist(walls[0], (start, start+hole.depth, pilot)) > EPS):
        issues.append("pilot_geometry")
    if abs(dims["shank_mm"]-hole.nominal) > EPS:
        issues.append("shank_diameter")
    if start < -EPS or start < dims["straight_mm"][0]-EPS or dims["length_mm"] > dims["straight_mm"][1]+EPS:
        issues.append("not_plain_shank")
    if length <= EPS:
        issues.append("no_insertion")
    if length > hole.thread_depth+EPS:
        issues.append("past_thread_depth")
    if length >= hole.depth-EPS:
        issues.append("through_end_or_protrusion" if hole.through else "blind_pilot_end")
    depth = max(0., min(length, hole.thread_depth))
    if not intersection:
        issues.append("missing_overlap")
    band = tap_partition(site["entry_mm"], site["inward"], radius, pilot, depth, intersection)
    volume, expected = band["overlap_mm3"], band["expected_annulus_mm3"]
    outside, missing = band["outside_mm3"], band["missing_mm3"]
    if outside > EPS:
        issues.append("outside_tap_annulus")
    if missing > EPS:
        issues.append("incomplete_annulus")
    thread_min = hole.thread_depth + (hole.thread_depth_tolerance or (0.,))[0]
    if length > thread_min+EPS and "past_thread_depth" not in issues:
        issues.append("past_lower_thread_limit")
    pilot_min = hole.depth + (hole.pilot_depth_tolerance or (0.,))[0]
    if not hole.through and length >= pilot_min-EPS and "blind_pilot_end" not in issues:
        issues.append("blind_pilot_lower_limit")
    return dict(site, screw=screw, dimensions=dims, insertion_mm=length, thread_depth_mm=hole.thread_depth,
                thread_reserve_mm=hole.thread_depth-length, thread_lower_reserve_mm=thread_min-length,
                pilot_mm=hole.drill, pilot_depth_mm=hole.depth, pilot_reserve_mm=hole.depth-length,
                pilot_lower_reserve_mm=pilot_min-length,
                overlap_mm3=volume, expected_annulus_mm3=expected, outside_mm3=max(0., outside),
                missing_mm3=max(0., missing), issues=issues)


def audit_taps(study, parts, paths, *, report, drawings, mixup_candidates=None):
    hits = confirmed_hits(report, parts, study.assembly_sha256, study.configuration,
                          {e.native: e.native_sha256 for e in study.exports})
    source = _StepSources()
    shapes = {n: _mounted(source[paths[file, config]], pose[:3], copy=False)
              for n, (file, config, pose) in parts.items()}
    intersections, checked = _replay(shapes, hits)
    sites = _sites(study, parts, drawings)
    rows, used, assigned = [], set(), set()
    for screw in study.screws:
        frame, _, dims = _measure(shapes[screw])
        matches = [(i, site, h) for i, (site, h) in enumerate(sites)
                   if math.hypot(*apply(frame, site["entry_mm"])[:2]) <= EPS
                   and math.dist(frame[2][:3], site["inward"]) <= EPS]
        if len(matches) != 1 or matches[0][0] in used:
            raise ValueError(f"missing, reused or ambiguous tapped hole for {screw}")
        index, site, hole = matches[0]
        used.add(index)
        pair = tuple(sorted([screw, site["receiver"]]))
        assigned.add(pair)
        rows.append(_compare(screw, frame, dims, shapes, site, hole, intersections.get(pair)))
    extra = {}
    if mixup_candidates is not None:
        from .screw_mixups import check_mixups

        extra["mixups"] = check_mixups(study, parts, source, paths, shapes, rows, mixup_candidates)
    return dict(**extra, basis=study.basis, status="hold", geometry_only=True, production_release=False,
                interference_waived=False, thread_fit_verified=False, export_correspondence_verified=False,
                configuration_on_part_sheet_verified=False, full_spec_equivalence_verified=False,
                assembly_sha256=study.assembly_sha256, interference_sha256=study.interference.sha256,
                structure_sha256=study.structure_sha256, configuration=study.configuration,
                occurrences=len(parts), checked_pairs=checked, sites=rows, retained_hits=list(hits.values()),
                other_hits=[row for pair, row in hits.items() if pair not in assigned],
                unassigned_holes=[site for i, (site, _) in enumerate(sites) if i not in used],
                pending=["thread_specification", "full_form_engagement", "tolerances", "preload", "locking"])
