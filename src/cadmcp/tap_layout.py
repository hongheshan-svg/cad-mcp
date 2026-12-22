"""Recover the modeled start of complete, single-diameter tapped walls."""
import math

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .hole_walls import WallSite, _EPS, _delta, _same_set, _unit
from .ir import PartSpec


class TapReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    configuration: str = Field(pattern=r"\S", description="原件活动构型")
    part: PartSpec = Field(description="同一零件坐标系的候选规格，仅比较普通螺纹孔直壁和起面")


class TapLayout(BaseModel):
    """Rim centres in part coordinates. Start is the positioning sketch side."""

    model_config = ConfigDict(extra="forbid")
    bore_mm: float = Field(strict=True, gt=0, allow_inf_nan=False, description="直孔壁实测目标直径，不填螺纹公称直径")
    sites: list[WallSite] = Field(min_length=1, max_length=512, description="同一特征全部孔，start_mm 为定位草图侧")

    @model_validator(mode="after")
    def validate_sites(self):
        for i, site in enumerate(self.sites):
            site.validate_shape(None, None, None)
            if any(math.dist(site.start_mm, s.start_mm) <= _EPS for s in self.sites[:i]):
                raise ValueError("重复的建模起点")
        return self


def _vector(v):
    if len(v) != 3 or not all(math.isfinite(x) for x in v):
        raise ValueError("invalid coordinates")
    return v


def _parallel(v, axis):
    return min(math.dist(_vector(v), sign) for sign in (axis, [-x for x in axis])) <= 1e-7


def _ends(wall, diameter):
    a, b = wall["rims"]
    p, q = (_vector(r["center_mm"]) for r in (a, b))
    span = math.dist(p, q)
    if not math.isfinite(span) or span <= _EPS or not math.isfinite(diameter) or diameter <= _EPS:
        raise ValueError("invalid extent")
    axis = _unit(_delta(p, q))
    if not (abs(wall["diameter_mm"] - diameter) <= _EPS
            and math.isclose(wall["area_mm2"], math.pi * diameter * span, abs_tol=1e-5, rel_tol=1e-6)
            and all(abs(2*r["radius_mm"] - diameter) <= _EPS and _parallel(r["axis"], axis) for r in (a, b))):
        raise ValueError("inconsistent wall")
    return p, q, axis


def _locate(sketch, ends):
    sites = []
    for p, q, axis in ends:
        if not _parallel(sketch["normal"], axis):
            return None
        # Several SW sketch entities may share one physical point. Count walls,
        # but reject a sketch reaching both ends of a wall.
        matches = [(a, b) for a, b in ((p, q), (q, p))
                   if any(math.dist(a, _vector(point)) <= _EPS for point in sketch["points"])]
        if len(matches) != 1:
            return None
        start, end = matches[0]
        if sites and abs(sum(x*y for x, y in zip(_delta(start, sites[0]["start_mm"]), axis))) > _EPS:
            return None
        if any(math.dist(s["start_mm"], start) <= _EPS for s in sites):
            return None
        sites.append(dict(start_mm=start, end_mm=end))
    return sites


def _aligned(tip, site, radius):
    end = site["end_mm"]
    axis = _unit(_delta(end, site["start_mm"]))
    angle = tip["half_angle_rad"]
    if not (math.dist(axis, _vector(tip["axis"])) <= 1e-7 and 0 < angle < math.pi/2
            and math.isfinite(tip["area_mm2"]) and tip["area_mm2"] > 0):
        return False
    center = _vector(tip["center_mm"])
    if tip["radius_mm"] == 0:
        # A revolved drill point can report the apex rather than the base
        # circle. Require the predicted apex AND a full independently read rim.
        height = radius / math.tan(angle)
        apex = [x + height*u for x, u in zip(end, axis, strict=True)]
        return (len(tip["rims"]) == 1 and bool(tip["rims"][0])
                and math.isfinite(height) and math.dist(center, apex) <= _EPS)
    return math.dist(center, end) <= _EPS and abs(tip["radius_mm"]-radius) <= _EPS


def _full_cone(tip, site, radius):
    """After axis and base alignment, check the rim and uncut lateral area."""
    rims = tip["rims"]
    if len(rims) != 1 or not rims[0]:
        return False
    end = site["end_mm"]
    axis = _unit(_delta(end, site["start_mm"]))
    angle = tip["half_angle_rad"]
    return (math.dist(_vector(rims[0]["center_mm"]), end) <= _EPS and abs(rims[0]["radius_mm"]-radius) <= _EPS
            and _parallel(rims[0]["axis"], axis)
            and math.isclose(tip["area_mm2"], math.pi*radius**2/math.sin(angle), abs_tol=1e-5, rel_tol=1e-6))


def _axial_radius(point, origin, axis):
    v = _delta(_vector(point), _vector(origin))
    along = sum(x*y for x, y in zip(v, axis, strict=True))
    return along, math.hypot(*(x-along*y for x, y in zip(v, axis, strict=True)))


def _outer_trim(tip, site, radius):
    """Describe a partial cone only when the two boundary curves agree with both surfaces."""
    if tip["rims"] != [None, None] or len(tip.get("trims", ())) != 2:
        return None
    edges = {t["kind"]: t for t in tip["trims"]}
    if set(edges) != {"circle", "curve"}:
        return None
    arc, cut = edges["circle"], edges["curve"]
    if any(t["closed"] or len(t["points_mm"]) < 3 or len(t["neighbors"]) != 2 for t in (arc, cut)):
        return None
    if any({n["kind"] for n in edge["neighbors"]} != {"other", kind}
           for edge, kind in ((arc, "plane"), (cut, "cylinder"))):
        return None
    plane, = [n for n in arc["neighbors"] if n["kind"] == "plane"]
    cylinder, = [n for n in cut["neighbors"] if n["kind"] == "cylinder"]
    end = site["end_mm"]
    axis = _unit(_delta(end, site["start_mm"]))
    angle = tip["half_angle_rad"]
    other = cylinder["radius_mm"]
    if (cylinder["internal"] is not False or not math.isfinite(other) or other <= 0
            or not _parallel(cylinder["axis"], axis) or math.dist(_vector(plane["normal"]), [-x for x in axis]) > 1e-7
            or not tip["area_mm2"] < math.pi*radius**2/math.sin(angle)-_EPS):
        return None
    a, b = arc["points_mm"], cut["points_mm"]
    if math.dist(a[0], a[-1]) <= _EPS or not _same_set([a[0], a[-1]], [b[0], b[-1]],
                                                       lambda p, q: math.dist(p, q) <= _EPS):
        return None
    for point in a:
        z, r = _axial_radius(point, end, axis)
        _, neighbor_r = _axial_radius(point, cylinder["point_mm"], cylinder["axis"])
        if abs(z) > _EPS or abs(radius-r) > _EPS or neighbor_r > other+_EPS:
            return None
    depths = []
    for point in b:
        z, r = _axial_radius(point, end, axis)
        _, neighbor_r = _axial_radius(point, cylinder["point_mm"], cylinder["axis"])
        if z < -_EPS or abs(r+z*math.tan(angle)-radius) > _EPS or abs(neighbor_r-other) > _EPS:
            return None
        depths.append(z)
    if max(depths) <= _EPS:
        return None
    return dict(kind="external_cylinder", radius_mm=other, axis_point_mm=cylinder["point_mm"],
                boundary_samples=len(b), max_sampled_boundary_depth_mm=max(depths))


def _tip_ownership(tips, walls, sites, radius):
    if len(tips) != len(sites):
        return None
    remaining = list(tips)
    checks = []
    for site, wall in zip(sites, walls, strict=True):
        found = [i for i, tip in enumerate(remaining) if _aligned(tip, site, radius)]
        if len(found) != 1:
            return None
        tip = remaining.pop(found[0])
        if not tip.get("body") or not wall.get("body"):
            return None
        complete = _full_cone(tip, site, radius)
        detail = None if complete else _outer_trim(tip, site, radius)
        if not complete and not detail:
            return None
        checks.append(dict(**site, wall_body=wall["body"], tip_body=tip["body"],
                           different_body=wall["body"] != tip["body"], full_cone=complete,
                           cone_area_mm2=tip["area_mm2"], nominal_tip_height_mm=radius/math.tan(tip["half_angle_rad"]),
                           trim=detail))
    return checks


def resolve_layout(raw):
    """Never infer the entry from cylinder parameter origin, axis sign or rim order."""
    result = dict(status="unverified", machining_direction_verified=False, engagement_verified=False,
                  scope="straight_walls_and_sketch_start")
    if not raw or raw.get("status") != "read" or not raw.get("walls"):
        return dict(result, reason="no_complete_walls", error_type=(raw or {}).get("error_type"))
    try:
        diameter = raw["walls"][0]["diameter_mm"]
        ends = [_ends(w, diameter) for w in raw["walls"]]
        matches = [(s["name"], sites) for s in raw["sketches"] if (sites := _locate(s, ends))]
        if len(matches) != 1:
            return dict(result, reason="ambiguous_sketch" if matches else "no_matching_sketch")
        name, sites = matches[0]
        tips = raw.get("tips", [])
        if tips:
            checks = _tip_ownership(tips, raw["walls"], sites, diameter/2)
            if not checks:
                return dict(result, reason="incomplete_or_unmatched_tip", straight_wall_count=len(sites),
                            cone_count=len(tips))
            if any(c["different_body"] or not c["full_cone"] for c in checks):
                reason = "cross_body_tip" if any(c["different_body"] for c in checks) else "trimmed_tip"
                return dict(result, reason=reason, straight_wall_count=len(sites), cone_count=len(tips),
                            sketch=name, bore_mm=diameter, tip_checks=checks, production_release=False)
        return dict(result, status="located", sketch=name, bore_mm=diameter, sites=sites,
                    verified_tip_count=len(tips))
    except (KeyError, ValueError, TypeError, OverflowError):
        return dict(result, reason="invalid_geometry")


def check_layout(actual, expected):
    if not actual or actual.get("status") != "located":
        return dict(ok=False, status="unverified", actual=actual)

    def matches(row, site):
        return math.dist(row["start_mm"], site.start_mm) <= _EPS and math.dist(row["end_mm"], site.end_mm) <= _EPS

    ok = (abs(actual["bore_mm"] - expected.bore_mm) <= _EPS
          and _same_set(actual["sites"], expected.sites, matches))
    return dict(ok=ok, status="matched" if ok else "mismatch", actual=actual)


def compare_spec(info, configuration, part):
    """Match by two measured centres, then compare side, diameter and designation.

    A rebuild may split a native group into several features or rename the groups.
    Never pair merely by name, axis, proximity to one end, or displayed hole count.
    """
    report = dict(ok=False, status="unverified", configuration=configuration,
                  active_configuration=info.get("configuration"), part=part.name,
                  scope="wizard_tap_designation_straight_walls_and_sketch_start",
                  machining_direction_verified=False, engagement_verified=False, production_release=False)
    if info.get("kind") != "part" or info.get("configuration") != configuration:
        return dict(report, reason="wrong_part_or_configuration")
    actual, pending, planned = [], [], []
    for feature in info["features"]:
        if feature["type"] != "HoleWzd" or feature.get("suppressed"):
            continue
        definition = feature.get("hole_definition", {})
        layout = feature.get("tap_layout", {})
        name = feature["name"]
        if definition.get("status") != "read":
            pending.append(name)
        elif definition.get("type") == "tapped":
            if layout.get("status") != "located":
                pending.append(name)
                continue
            for site in layout["sites"]:
                actual.append(dict(**site, name=name, bore_mm=layout["bore_mm"], size=definition["size"]))
    for group in part.holes:
        if group.type != "tapped":
            continue
        for instance in group.instances:
            start = instance.xyz
            end = [a - b*group.depth for a, b in zip(start, instance.normal, strict=True)]
            planned.append(dict(start_mm=list(start), end_mm=end, name=group.name, index=instance.index,
                                bore_mm=group.drill, size=group.size_label))
    if not (actual or planned):
        return dict(report, reason="no_comparable_taps", unresolved_features=pending)
    if max(len(actual), len(planned)) > 1024:
        return dict(report, reason="too_many_sites", unresolved_features=pending)
    used, comparisons = set(), []
    for hole in planned:
        candidates = []
        for i, observed in enumerate(actual):
            for first, last in (("start_mm", "end_mm"), ("end_mm", "start_mm")):
                if (math.dist(hole["start_mm"], observed[first]) <= _EPS
                        and math.dist(hole["end_mm"], observed[last]) <= _EPS):
                    candidates.append((i, first))
        if not candidates:
            comparisons.append(dict(planned=hole, status="unpaired"))
            continue
        if len(candidates) > 1 or candidates[0][0] in used:
            return dict(report, reason="ambiguous_sites", unresolved_features=pending)
        index, first = candidates[0]
        used.add(index)
        measured = actual[index]
        differences = []
        if first != "start_mm":
            differences.append("start_side")
        if abs(measured["bore_mm"] - hole["bore_mm"]) > _EPS:
            differences.append("bore_mm")
        if measured["size"] != hole["size"]:
            differences.append("size")
        comparisons.append(dict(planned=hole, measured=measured, different_fields=differences,
                                status="mismatch" if differences else "matched"))
    extra = [a for i, a in enumerate(actual) if i not in used]
    report.update(comparisons=comparisons, unmatched_native=extra, unresolved_features=pending)
    if not pending:
        ok = not extra and all(c["status"] == "matched" for c in comparisons)
        report.update(ok=ok, status="matched" if ok else "mismatch")
    return report
