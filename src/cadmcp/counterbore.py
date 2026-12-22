"""Compare an independent mounting schedule with planar shoulders and bore walls."""
from __future__ import annotations

import math
from collections import defaultdict

from .ir.assembly import MountingSite
from .ir.assembly_resolve import apply
from .stepped_joint import _numbers, _unit, check


def plan_access(required, diameter_mm, reach_mm, start_mm=0.0, *, neighbors=None):
    """Plan straight cylindrical test volumes, from the shoulder towards the tool."""
    from .ir import PartSpec
    from .ir.assembly import ComponentSpec

    diameter, reach, start = _numbers([diameter_mm, reach_mm, start_mm], 3)
    if diameter <= 0 or not 0 <= start < reach:
        raise ValueError("require a positive diameter and 0 <= start_mm < reach_mm")
    sites = [MountingSite.model_validate(site) for site in required]
    if not sites or any(s.hole_type != "counterbore" for s in sites):
        raise ValueError("provide a nonempty list of counterbores")
    part = PartSpec(name="AccessProbe", part_no="REVIEW-PROBE", title="轴向空间探规", material="Q235",
                    parameters={"DIA": diameter, "Reach": reach, "Start": start},
                    base=dict(type="shaft", steps=[dict(diameter="DIA", length="Reach-Start")]),
                    properties={"ReviewStatus": "仅作空间包络，材料为占位值，禁止计入产品 BOM。"})
    probes = []
    for i, site in enumerate(sites, 1):
        # Local shaft +Z becomes -inward using Ry(polar) then Rz(azimuth).
        x, y, z = (-v for v in site.inward)
        angles = (0., math.degrees(math.atan2(math.hypot(x, y), z)), math.degrees(math.atan2(y, x)))
        origin = [p - (site.web_mm + start) * d for p, d in zip(site.entry_mm, site.inward, strict=True)]
        probe = ComponentSpec(id=f"Probe{i}", source="part:AccessProbe",
                              place=dict(mode="fixed", offset=origin, rotate=angles))
        probes.append(probe.model_dump(mode="json"))
    extra = {}
    if neighbors is not None:
        from .axial_neighbors import check_neighbors

        extra["neighbors"] = check_neighbors(neighbors, sites, [(start, reach, diameter)])
    return dict(status="planned", production_release=False, probe=part.model_dump(mode="json"), **extra,
                components=probes, required=[s.model_dump(mode="json") for s in sites])


def _annuli(part):
    # The wall check validates the rigid transform for every part first.
    matrix = part["transform_mm"]
    for index, face in enumerate(part["annuli"]):
        center = apply(matrix, _numbers(face["center_mm"], 3))
        normal = _unit(face["normal"])
        outward = [sum(s * x for s, x in zip(row[:3], normal, strict=True)) for row in matrix[:3]]
        inner, outer, area = _numbers([face["inner_diameter_mm"], face["outer_diameter_mm"], face["area_mm2"]], 3)
        if (not 0 < inner < outer or area <= 0
                or not math.isclose(area, math.pi / 4 * (outer - inner) * (outer + inner), rel_tol=1e-6)):
            raise ValueError("invalid annular face dimensions or area")
        yield dict(face=index, center_mm=center, normal=outward, inner_diameter_mm=inner,
                   outer_diameter_mm=outer, area_mm2=area)


def matching_shoulders(site, rings, tol):
    center = [p - site.web_mm * d for p, d in zip(site.entry_mm, site.inward, strict=True)]
    outward = [-d for d in site.inward]
    return center, [f for f in rings
                    if math.dist(f["center_mm"], center) <= tol and math.dist(f["normal"], outward) <= 1e-7
                    and abs(f["inner_diameter_mm"] - site.clearance_diameter_mm) <= tol
                    and abs(f["outer_diameter_mm"] - site.seat_diameter_mm) <= tol]


def check_shoulders(required, parts):
    """Report ring geometry independently. Never waive an interrupted wall."""
    sites = [MountingSite.model_validate(site) for site in required]
    if not sites or any(s.hole_type != "counterbore" for s in sites):
        raise ValueError("provide a nonempty list of counterbores")
    schedule = [s.model_dump(mode="json") for s in sites]
    walls = check(dict(parts=parts, sites=schedule))
    tol = walls["tolerance_mm"]
    rings = {key: list(_annuli(parts[key])) for key in {site.plate for site in sites}}
    uses = defaultdict(list)
    rows = []
    for site, spec, wall in zip(sites, schedule, walls["sites"], strict=True):
        center, hits = matching_shoulders(site, rings[site.plate], tol)
        issues = [] if len(hits) == 1 else ["ambiguous_annulus" if hits else "annulus_not_verified"]
        rows.append(dict(required=spec, expected_center_mm=center, annuli=hits, shoulder_issues=issues, walls=wall))
        for face in hits:
            uses[site.plate, face["face"]].append(issues)
    for refs in uses.values():
        if len(refs) > 1:
            for issues in refs:
                if "reused_annulus" not in issues:
                    issues.append("reused_annulus")
    shoulders = sum(not row["shoulder_issues"] for row in rows)
    matched = sum(not row["shoulder_issues"] and not row["walls"]["issues"] for row in rows)
    return dict(status="review_only" if matched == len(rows) else "hold", production_release=False,
                total=len(rows), shoulders_matched=shoulders, walls_matched=walls["matched"],
                matched=matched, tolerance_mm=tol, sites=rows)
