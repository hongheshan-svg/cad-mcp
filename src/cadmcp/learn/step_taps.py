"""Bind independently located tap sites to STEP trim witnesses in one solid frame."""
from __future__ import annotations

from collections import defaultdict
import math

from pydantic import Field, model_validator

from ..ir.common import Strict
from ..pneumatic_screen import Source
from ..slot_layout import Allowance, Length, Position, _d
from ..tap_change import BlindDepthLimits, review_changes
from ..tap_process import TapProcess
from ..thread_fit import ThreadWall, screen_thread_wall
from .step_shoulders import _EPS


class TapSite(Strict):
    site: Source
    entry_mm: tuple[Position, Position, Position]
    inward: tuple[Position, Position, Position]
    pilot_diameter_mm: Length
    thread_depth_mm: Length | None = None
    pilot_shortfall_mm: Allowance | None = None
    thread_excess_mm: Allowance | None = None
    tap_process: TapProcess | None = None
    blind_limits: BlindDepthLimits | None = None

    @model_validator(mode="after")
    def check(self):
        if not self.site.strip() or self.site.strip() != self.site or abs(math.hypot(*self.inward)-1) > 1e-7:
            raise ValueError("provide a trimmed site ID and a unit inward direction")
        return self


class DrawingGroup(Strict):
    """Transcribed blind-depth callout with independently registered site IDs."""
    drawing_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    page: int = Field(strict=True, gt=0)
    revision: str = Field(pattern=r"\S")
    callout: str = Field(pattern=r"\S")
    nominal_mm: Length
    depth_mm: Length
    straight_pilot_mm: Length | None = Field(default=None, description="图纸明确标注的底孔直段深度，不含钻尖")
    quantity: int = Field(strict=True, gt=0)
    sites: list[Source] = Field(min_length=1, max_length=512)


class TapLocations(Strict):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    solid: int = Field(strict=True, gt=0)
    part_no: Source
    basis: Source
    sites: list[TapSite] = Field(min_length=1, max_length=512)
    drawing_groups: list[DrawingGroup] = Field(default_factory=list, max_length=512)

    @model_validator(mode="after")
    def check(self):
        if any(not s.strip() or s.strip() != s for s in (self.part_no, self.basis)):
            raise ValueError("provide trimmed part and placement evidence")
        if len(set(s.site for s in self.sites)) != len(self.sites):
            raise ValueError("duplicate site ID")
        by_id = {s.site: s for s in self.sites}
        used = set()
        for group in self.drawing_groups:
            for name in group.sites:
                if name not in by_id or name in used:
                    raise ValueError("drawing groups require unique known site IDs")
                site = by_id[name]
                if site.thread_depth_mm != group.depth_mm or site.pilot_diameter_mm >= group.nominal_mm:
                    raise ValueError("site depth or pilot inconsistent with drawing group")
                used.add(name)
        return self


def _drawing_review(group, by_id, sites):
    comparisons = []
    walls = set()
    for name in group.sites:
        item = by_id[name]
        row = dict(site=name, status=item["status"])
        if "rim" in item:
            row["rim_edges"] = item["rim"]["rim_edges"]
        comparisons.append(row)
        if "oblique_exit" in item:
            bore = item["oblique_exit"]
            walls.add(tuple(bore["wall_faces"]))
            row.update(kind="oblique_exit", inclination_deg=bore["inclination_deg"],
                       min_exit_minus_drawing_mm=item["min_exit_margin_mm"],
                       max_exit_minus_drawing_mm=item["max_exit_margin_mm"])
            continue
        bore = item.get("pilot") or item.get("plane_to_plane_bore")
        if bore is None:
            continue
        walls.add(tuple(bore["wall_faces"]))
        row.update(kind="blind" if "pilot" in item else "plane_to_plane",
                   straight_minus_drawing_mm=bore["straight_depth_mm"]-group.depth_mm)
        if group.straight_pilot_mm is not None:
            diff = bore["straight_depth_mm"]-group.straight_pilot_mm
            row.update(straight_minus_drawn_pilot_mm=diff, pilot_depth_agrees=abs(diff) <= _EPS)
        if "far_rim" in bore:
            row.update(entry_shoulder=bore["identified_shoulder"], far_shoulder=bore["far_rim"]["identified_shoulder"])
        sheet = item.get("surface_candidate")
        if sheet:
            depth = sheet["span_mm"]-group.depth_mm
            diameter = sheet["surface_diameter_mm"]-group.nominal_mm
            row.update(shell=sheet["shell"], surface_minus_drawing_mm=depth,
                       diameter_minus_nominal_mm=diameter,
                       surface_agrees=abs(depth) <= _EPS and abs(diameter) <= _EPS)
    agrees = len(walls) == len(group.sites) == group.quantity
    pilot_agrees = None if group.straight_pilot_mm is None else all(
        r.get("pilot_depth_agrees", False) for r in comparisons)
    return dict(drawing=group.model_dump(), comparisons=comparisons, distinct_bores=len(walls),
                quantity_agrees=agrees, pilot_depth_agrees=pilot_agrees,
                change_review=review_changes(group, by_id, sites, agrees, pilot_agrees),
                mixed_end_conditions=len({r["kind"] for r in comparisons if "kind" in r}) > 1,
                drawing_verified=False, thread_confirmed=False)


def _depth_floor(hit, rim):
    """Lower bound on the depth of any shared point of the two infinite cylinders."""
    pilot, = [w for w in hit["walls"] if w["face"] == rim["wall_face"]]
    cross, = [w for w in hit["walls"] if w["face"] != rim["wall_face"]]
    a, b = pilot["axis"], cross["axis"]
    u = rim["inward"]

    def dot(x, y):
        return math.fsum(i*j for i, j in zip(x, y))

    # Split inward into vectors perpendicular to the respective cylinder axes.
    # Each radial projection is bounded by radius times vector length, even for
    # a nearly perpendicular pair or a slightly tilted rim normal.
    scale = dot(a, b) / dot(a, a)
    v = [y-scale*x for x, y in zip(a, b)]
    factor = dot(u, b) / dot(v, b)
    v = [factor*x for x in v]
    n = [x-y for x, y in zip(u, v)]
    terms = []
    for wall, direction in ((pilot, v), (cross, n)):
        offset = [x-y for x, y in zip(wall["origin_mm"], rim["rim_center_mm"])]
        terms.append(dot(offset, direction) - wall["radius_mm"]*math.hypot(*direction))
    return math.fsum(terms)


def review_tap_locations(report, path):
    with path.open("rb") as stream:
        raw = stream.read(1024**2 + 1)
    if len(raw) > 1024**2:
        raise ValueError("thread site file exceeds 1 MiB")
    spec = TapLocations.model_validate_json(raw.decode("utf-8-sig"))
    return review_sites(report, spec)


def review_sites(report, spec: TapLocations):
    if spec.sha256 != report["sha256"] or spec.solid != report["solid"]:
        raise ValueError("thread sites require the same STEP hash and solid")

    # Opposite rims of a through hole and coplanar neighbouring holes must stay distinct.
    floors = defaultdict(list)
    groups = defaultdict(list)
    for hit in report["cross_drill_edges"]:
        diameters = {w["face"]: 2*w["radius_mm"] for w in hit["walls"]}
        for rim in hit["rim_depths"]:
            key = (rim["plane_face"], *rim["rim_edges"])
            floors[key].append(_depth_floor(hit, rim))
            groups[key].append((hit["edge"], diameters[rim["wall_face"]], rim))

    pilots = {}
    for rim in report["blind_pilots"]:
        key = (rim["plane_face"], *rim["rim_edges"])
        pilots[key] = rim
        groups[key].append((None, rim["pilot_diameter_mm"], rim))

    through = {}
    for ends in report.get("plane_to_plane_bores", []):
        for rim in ends:
            key = (rim["plane_face"], *rim["rim_edges"])
            through[key] = dict(rim, far_rim=next(other for other in ends if other is not rim))
            groups[key].append((None, rim["pilot_diameter_mm"], rim))
    oblique = {}
    for rim in report.get("oblique_exits", []):
        key = (rim["plane_face"], *rim["rim_edges"])
        oblique[key] = rim
        groups[key].append((None, rim["pilot_diameter_mm"], rim))
    rim_only = {}
    for rim in report.get("planar_rims", []):
        key = (rim["plane_face"], *rim["rim_edges"])
        if key not in groups:
            rim_only[key] = rim
            groups[key].append((None, rim["pilot_diameter_mm"], rim))
    sheets = {tuple(s["rim_edges"]): s for s in report.get("pilot_surface_candidates", [])}
    assignments = defaultdict(list)
    results = []
    for site in spec.sites:
        matches = [key for key, records in groups.items()
                   if all(math.dist(site.entry_mm, rim["rim_center_mm"]) <= _EPS
                          and math.dist(site.inward, rim["inward"]) <= 1e-7
                          and abs(site.pilot_diameter_mm-diameter) <= _EPS
                          for _, diameter, rim in records)]
        item = dict(site=site.site, status="ambiguous" if matches else "no_matching_witness",
                    matching_rims=matches)
        results.append(item)
        for key in matches:
            assignments[key].append((site, item))

    for key, assigned in assignments.items():
        if len(assigned) != 1:
            for _, item in assigned:
                item["status"] = "shared_rim"
            continue
        site, item = assigned[0]
        if len(item["matching_rims"]) != 1:
            continue
        records = groups[key]
        if key in oblique:
            if len(records) != 1:
                item["status"] = "contradictory_rim"
                continue
            bore = oblique[key]
            item.update(oblique_exit=bore, process_pending=["verify_sloping_exit_and_thread_definition"])
            if site.thread_depth_mm is None:
                item["status"] = "missing_thread_depth"
                continue
            low = bore["min_depth_mm"]-site.thread_depth_mm
            high = bore["max_depth_mm"]-site.thread_depth_mm
            item.update(thread_depth_mm=site.thread_depth_mm, min_exit_margin_mm=low, max_exit_margin_mm=high)
            item["status"] = ("thread_beyond_oblique_exit" if high < -_EPS else
                              "thread_reaches_oblique_exit" if low <= _EPS else "oblique_exit")
            continue
        if key in rim_only:
            item.update(status="rim_only", rim=rim_only[key], process_pending=["verify_wall_and_end"])
            continue
        if key in through:
            if len(records) != 1:
                item["status"] = "contradictory_rim"
                continue
            bore = through[key]
            item.update(status="plane_to_plane_bore", plane_to_plane_bore=bore, process_pending=["verify_both_openings"])
            if site.thread_depth_mm is None:
                item["status"] = "missing_thread_depth"
            else:
                margin = bore["straight_depth_mm"]-site.thread_depth_mm
                item.update(thread_depth_mm=site.thread_depth_mm, straight_margin_mm=margin)
                if margin < -_EPS:
                    item["status"] = "thread_past_far_rim"
                elif margin <= _EPS:
                    item["status"] = "thread_at_far_rim"
            continue
        if key in pilots:
            if len(records) != 1:
                item["status"] = "contradictory_rim"
                continue
            pilot = pilots[key]
            if key[1:] in sheets:
                item["surface_candidate"] = sheets[key[1:]]
            missing = [field for field in ("thread_depth_mm", "pilot_shortfall_mm", "thread_excess_mm", "tap_process")
                       if getattr(site, field) is None]
            item.update(status="blind_pilot", pilot=pilot, process_pending=missing)
            if site.thread_depth_mm is None:
                item["status"] = "missing_thread_depth"
            else:
                margin = pilot["straight_depth_mm"] - site.thread_depth_mm
                item.update(thread_depth_mm=site.thread_depth_mm, straight_margin_mm=margin)
                if margin < -_EPS:
                    item["status"] = "thread_past_straight_wall"
                elif margin <= _EPS:
                    item["status"] = "thread_at_cone_boundary"
                if site.pilot_shortfall_mm is not None and site.thread_excess_mm is not None:
                    shallow = _d(pilot["straight_depth_mm"]) - _d(site.pilot_shortfall_mm)
                    if shallow <= 0:
                        raise ValueError("pilot depth must remain positive")
                    available = shallow - _d(site.thread_depth_mm) - _d(site.thread_excess_mm)
                    item.update(pilot_shortfall_mm=site.pilot_shortfall_mm,
                                thread_excess_mm=site.thread_excess_mm, tap_reserve_min_mm=float(available))
                    if site.tap_process:
                        budget = site.tap_process.budget(available)
                        item["tap_budget"] = budget
                        remaining = budget["margin_mm"]
                        item["process_status"] = ("shortfall" if remaining < -_EPS else
                                                  "boundary" if remaining <= _EPS else "positive_axial_margin")
            continue
        edges = sorted({edge for edge, _, _ in records})
        points = sorted({x for _, _, rim in records for x in rim["endpoint_depths_mm"]})
        item.update(edges=edges, break_depths_mm=points, process_pending=["interrupted_wall"])
        lower = min(floors[key])
        if not math.isfinite(lower) or lower > points[0] + _EPS:
            item["status"] = "inconsistent_projection"
            continue
        item["observed_pairs_depth_floor_mm"] = lower
        if site.thread_depth_mm is None:
            item["status"] = "missing_thread_depth"
            continue
        item["observed_pairs_floor_margin_mm"] = lower - site.thread_depth_mm
        if len(points) > 1024:
            item["status"] = "too_many_witnesses"
            continue
        basis = (f"{spec.basis} | STEP {spec.sha256} solid {spec.solid} site {site.site} "
                 f"plane {key[0]} rim {key[1:]} edges {edges}")
        request = ThreadWall(part_no=spec.part_no, basis=basis, thread_depth_mm=site.thread_depth_mm,
                             break_depths_mm=points)
        item.update(status="screened", internal_wall=request.model_dump(), screening=screen_thread_wall(request))
    by_id = {r["site"]: r for r in results}
    sites = {s.site: s for s in spec.sites}
    return dict(part_no=spec.part_no, basis=spec.basis, sites=results, production_release=False,
                drawing_reviews=[_drawing_review(g, by_id, sites) for g in spec.drawing_groups])
