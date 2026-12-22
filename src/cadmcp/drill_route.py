"""Continuous clearance bounds for a stepped drill moving between parallel holes."""
import math
from decimal import ROUND_CEILING
from itertools import combinations, pairwise

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .drill_arm import GuidedArm
from .drill_fixture import ContactLayout, FixtureDrawing, FixtureLoads, fixture_trial, screen_fixture
from .drill_limits import DrillLimits, _screen_one
from .drill_unload import PlateUnload, unload_poses
from .ir import AssemblySpec, PartSpec
from .ir.common import Strict
from .ir.profile_clearance import segment_distance
from .ir.resolve import resolve_part
from .rules import check_part, summarize
from .selection_order import Priorities, shortlist
from .slot_layout import Allowance, Length, Position, _d


class FixtureBound(Strict):
    low_mm: tuple[Position, Position]
    high_mm: tuple[Position, Position]
    top_mm: Position = Field(description="相对进刀面的最高点，朝刀柄为正。矩形从该高度向内无限延伸")

    @model_validator(mode="after")
    def ordered(self):
        if any(a >= b for a, b in zip(self.low_mm, self.high_mm)):
            raise ValueError("expected a positive fixture footprint")
        return self

    def distance(self, a, b):
        x, y = self.low_mm
        u, v = self.high_mm
        if any(x <= i <= u and y <= j <= v for i, j in (a, b)):
            return 0.
        corners = [(x, y), (x, v), (u, v), (u, y), (x, y)]
        return min(segment_distance(a, b, c, d) for c, d in pairwise(corners))


class HolderStep(Strict):
    start_min_mm: Length = Field(description="从钻尖至该段最靠近工件端的保证最短距离")
    diameter_max_mm: Length


class DrillSetup(Strict):
    arm: GuidedArm | None = None
    unload: PlateUnload | None = None
    bounds: dict[Label, FixtureBound] = Field(min_length=1, max_length=64)
    contacts: ContactLayout | None = None
    residual_risk: int = Field(strict=True, ge=0)
    total_cost_minor: int | None = Field(default=None, strict=True, ge=0)
    manufacturing_difficulty: int = Field(strict=True, ge=0)
    installation_difficulty: int = Field(strict=True, ge=0)


class DrillRoute(Strict):
    basis: Label = Field(max_length=1024, description="固定装夹、刀具外形、误差、可用行程和各方案比较依据")
    limits: DrillLimits
    loads: FixtureLoads | None = None
    fixture_drawing: FixtureDrawing | None = None
    home_mm: tuple[Position, Position] = Field(description="共用抬刀高度上的起终点，沿零件剩余两坐标轴正向")
    holder: dict[Label, HolderStep] = Field(min_length=1, max_length=8)
    radial_error_mm: Allowance
    lift_error_mm: Allowance
    min_gap_mm: Length = Field(ge=1e-5)
    lift_increment_mm: Length = Field(ge=1e-6)
    max_lift_mm: Length = Field(description="含误差后允许的钻尖外移高度上限")
    setups: dict[Label, DrillSetup] = Field(min_length=1, max_length=16)
    trial_prefix: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,19}$",
                                     description="若主选方案降低抬刀高度，生成两段横移净空包络的试装规格")

    @model_validator(mode="after")
    def same_load_scope(self):
        if any(s.unload for s in self.setups.values()) and not all(
                s.arm and s.unload for s in self.setups.values()):
            raise ValueError("provide guided arms and unloading checks for every setup")
        if any(s.unload and s.unload.edge_release for s in self.setups.values()) and not all(
                s.unload.edge_release and s.contacts and s.contacts.edges for s in self.setups.values()):
            raise ValueError("provide side contacts and edge retractions for every setup")
        if self.fixture_drawing and not self.loads:
            raise ValueError("fixture drawing requires load screening")
        if any((self.loads is None) != (s.contacts is None) for s in self.setups.values()):
            raise ValueError("supply loads and contacts for every setup together")
        if self.loads and any((self.loads.side is None) != (s.contacts.edges is None) for s in self.setups.values()):
            raise ValueError("supply side loads and edges for every setup together")
        if any(s.arm for s in self.setups.values()):
            if not self.loads or not all(s.arm for s in self.setups.values()):
                raise ValueError("supply loads and guided arms for every setup together")
            mounts = [s.arm.mount is not None for s in self.setups.values()]
            if any(mounts) and not all(mounts):
                raise ValueError("compare arm attachments on all setups together")
            if self.fixture_drawing and any(s.arm.tip_height_mm != self.fixture_drawing.tip_height_mm
                                            for s in self.setups.values()):
                raise ValueError("match the screened tip height to the assembly")
        return self


def _tree(points, edges):
    """Prim tree minimises the largest required lift. Return via tested edges if necessary."""
    pending = set(range(1, len(points)))
    parents = {i: 0 for i in pending}
    branches = [[] for _ in points]
    threshold = 0.

    def weight(i, j):
        return edges[min(i, j), max(i, j)]["lift_mm"], math.dist(points[i], points[j]), i, j

    while pending:
        lift, _, parent, node = min(weight(parents[j], j) for j in pending)
        threshold = max(threshold, lift)
        branches[parent].append(node)
        pending.remove(node)
        for j in pending:
            if weight(node, j) < weight(parents[j], j):
                parents[j] = node

    def walk(i):
        yield i
        for child in branches[i]:
            yield from walk(child)
            yield i

    # Skip return legs only when the replacement segment has also been checked.
    route = []
    for node in walk(0):
        while len(route) >= 2 and route[-1] in route[:-1] and route[-2] != node and (
                weight(route[-2], node)[0] <= threshold):
            route.pop()
        route.append(node)
    return route


def _trial(points, depth, request, setup):
    gap = request.min_gap_mm
    sections = [(None, 0., request.limits.cutter_mm[1]/2)]
    sections.extend((name, s.start_min_mm, s.diameter_max_mm/2) for name, s in request.holder.items())
    radius = max(s[2] for s in sections) + request.radial_error_mm + gap
    stock_limit = max((_d(gap)-_d(start), name) for name, start, _ in sections if name)

    def requirement(a, b, feed):
        # A section is clear if separated by the required gap on either axis.
        # Each cylinder extends towards the spindle, so checking its lowest
        # position covers every intermediate feed and withdrawal position.
        height, section = stock_limit if feed else (_d(gap), None)
        obstacle = None
        for label, bound in setup.bounds.items():
            if any(max(p, q)+radius < lo or min(p, q)-radius > hi
                   for p, q, lo, hi in zip(a, b, bound.low_mm, bound.high_mm)):
                continue
            distance = bound.distance(a, b)
            for name, start, r in sections:
                if distance-r-request.radial_error_mm >= gap+1e-9:
                    continue
                needed = _d(bound.top_mm)+_d(gap)-_d(start)
                if needed > height:
                    height, section, obstacle = needed, name, label
        return height, dict(obstacle=obstacle, holder=section, min_tip_height_mm=float(height))

    conflicts = []
    for index, point in enumerate(points[1:], 1):
        height, limit = requirement(point, point, True)
        if -depth < height:
            conflicts.append(dict(hole=index, shortfall_mm=float(height+depth), **limit))
    if conflicts:
        return dict(status="feed_conflict", conflicts=conflicts)
    edges = {}
    step, error = map(_d, (request.lift_increment_mm, request.lift_error_mm))
    for i, j in combinations(range(len(points)), 2):
        height, limit = requirement(points[i], points[j], False)
        setting = ((height+error)/step).to_integral_value(rounding=ROUND_CEILING)*step
        edges[i, j] = dict(lift_mm=float(setting), **limit)

    def summarize_route(nodes):
        rows = [dict(start=i, end=j, **edges[min(i, j), max(i, j)]) for i, j in pairwise(nodes)]
        worst = max(rows, key=lambda row: row["lift_mm"])
        high = _d(worst["lift_mm"])+error
        return dict(lift_mm=worst["lift_mm"], limiting_leg=worst,
                    within_travel=high <= _d(request.max_lift_mm),
                    travel_margin_mm=float(_d(request.max_lift_mm)-high))

    original = [*range(len(points)), 0]
    direct = summarize_route(original)
    nodes = _tree(points, edges)
    best = summarize_route(nodes)
    if not best["within_travel"]:
        return dict(status="lift_conflict", input_order=direct, minimum_lift=best)
    transfer = {}
    if setup.unload:
        # At home, raise to the park-leg setting before traversing with clamps closed.
        height, limit = requirement(points[0], setup.unload.park_mm, False)
        setting = max(_d(best["lift_mm"]), ((height+error)/step).to_integral_value(rounding=ROUND_CEILING)*step)
        transfer["parking"] = dict(**limit, from_mm=points[0], to_mm=setup.unload.park_mm,
                                   lift_mm=float(setting), travel_margin_mm=float(_d(request.max_lift_mm)-setting-error))
        if setting+error > _d(request.max_lift_mm):
            return dict(status="park_leg_conflict", minimum_lift=best, **transfer)
    visited = set()
    visits = []
    for node in nodes:
        visits.append(dict(node=node, drill=node != 0 and node not in visited))
        visited.add(node)
    return dict(status="route_found", input_order=direct, minimum_lift=best, visits=visits, **transfer,
                legs=[dict(start=i, end=j, **edges[min(i, j), max(i, j)]) for i, j in pairwise(nodes)],
                horizontal_travel_mm=sum(math.dist(points[i], points[j]) for i, j in pairwise(nodes)))


def _witness(request, points, key, row):
    """Finite truncations preserve the overlap of one pair of semi-infinite envelopes."""
    leg = row["input_order"]["limiting_leg"]
    lift = row["minimum_lift"]["lift_mm"]
    if lift >= leg["lift_mm"]:
        return None
    bound = request.setups[key].bounds[leg["obstacle"]]
    step = request.holder.get(leg["holder"])
    diameter = step.diameter_max_mm if step else request.limits.cutter_mm[1]
    width = diameter + 2*(request.radial_error_mm+request.min_gap_mm)
    base = lift-request.lift_error_mm+(step.start_min_mm if step else 0.)-request.min_gap_mm
    cx, cy = [(u+v)/2 for u, v in zip(bound.low_mm, bound.high_mm)]
    bottom, top = min(bound.top_mm, base)-1, max(bound.top_mm, base)+1
    prefix = request.trial_prefix

    def solid(name, title, height, profile):
        # Material is only a CAD placeholder. These bodies are clearance volumes.
        return PartSpec(name=prefix+name, part_no=prefix+"-"+name, title=title, material="AL6061",
                        base=dict(type="extrude", thickness=height, profile=profile))

    fixture = solid("Limit", "夹具占位包络", bound.top_mm-bottom,
                    dict(shape="rect", width=bound.high_mm[0]-bound.low_mm[0],
                         height=bound.high_mm[1]-bound.low_mm[1]))
    segments = [(a["node"], b["node"]) for a, b in pairwise(row["visits"])]
    nearest = min(segments, key=lambda ij: bound.distance(points[ij[0]], points[ij[1]]))
    trials = {}
    for name, (i, j) in [("Original", (leg["start"], leg["end"])), ("Bypass", nearest)]:
        a, b = points[i], points[j]
        dist = math.dist(a, b)
        angle = math.degrees(math.atan2(b[1]-a[1], b[0]-a[0]))
        profile = (dict(shape="slot", width=width, length=dist+width, angle=angle)
                   if dist else dict(shape="circle", diameter=width))
        swept = solid(name+"Sweep", "刀具净空包络", top-base, profile)
        offset = [(a[0]+b[0])/2-cx, (a[1]+b[1])/2-cy, base-bottom]
        assembly = AssemblySpec(name=prefix+name, part_no=prefix+"-"+name, title="横移净空试验",
                                components=[dict(id="Fixture", source="part:"+fixture.name, place=dict(mode="fixed")),
                                            dict(id="Sweep", source="part:"+swept.name,
                                                 place=dict(mode="offset_csys", offset=offset))])
        trials[name] = dict(start=i, end=j, radial_gap_mm=bound.distance(a, b)-width/2,
                            axial_gap_mm=base-bound.top_mm, swept=swept.model_dump(mode="json"),
                            assembly=assembly.model_dump(mode="json"))
    return dict(setup=key, obstacle=leg["obstacle"], holder=leg["holder"], lift_mm=lift,
                fixture=fixture.model_dump(mode="json"), trials=trials, origin_mm=[cx, cy, bottom],
                clearance_volumes_only=True, production_release=False)


def plan_drill_route(part, group, request):
    model = resolve_part(part)
    holes = [h for h in model.holes if h.name == group]
    if (len(holes) != 1 or model.base_type != "extrude" or model.profile.shape != "rect"
            or model.profile.data.get("corner_radius") or any(f.feature != "hole" for f in part.features)
            or not summarize(check_part(model))["passed"]):
        raise ValueError("expected a checked rectangular workpiece with a unique hole group")
    h, = holes
    if request.loads and (h.face != "top" or any(f.chamfer is not None for f in part.features)):
        raise ValueError("direct fixture screening requires top entry without hole chamfers")
    limits = request.limits
    if h.at is not None or limits.opposed or limits.side_trial or not 1 <= len(h.instances) <= 128:
        raise ValueError("use 1 to 128 parallel holes on one stock face without auxiliary trials")
    normal = h.instances[0].normal
    axis, = [i for i, n in enumerate(normal) if n]
    if (any(inst.normal != normal for inst in h.instances)
            or not limits.stock_mm[0] <= model.bbox.size[axis] <= limits.stock_mm[1]):
        raise ValueError("check the common drilling face and nominal stock thickness")
    axes = [i for i in range(3) if i != axis]
    points = [request.home_mm, *(tuple(inst.xyz[i] for i in axes) for inst in h.instances)]
    if math.comb(len(points), 2)*sum(len(s.bounds) for s in request.setups.values()) > 500000:
        raise ValueError("split large fixture comparisons into batches")
    drill = _screen_one(part, h, limits)
    result = dict(basis=request.basis, group=group, face=h.face, normal=normal,
                  axes=["xyz"[i] for i in axes], nodes_mm=points, drill=drill, setups={},
                  production_release=False, purchase_authorized=False,
                  pending=["fixture_loads", "chip_removal", "machine_limits", "entry_exit", "process_review"])
    if drill["status"] != "axial_screen_passed":
        return dict(result, status="axial_review_required")
    if limits.point_feed:
        depth = _d(drill["point_feed"]["trial"]["tip_depth_mm"])+_d(limits.point_feed.tip_error_mm)
    else:
        tip = limits.cutter_mm[1]/(2*math.tan(math.radians(limits.included_angle_deg[0]/2)))
        depth = _d(drill["straight_depth_mm"][1])+_d(tip)
    result["max_tip_depth_mm"] = float(depth)
    if request.loads:
        result["pending"].extend(["in_plane_restraint", "drilling_torque", "plate_deflection",
                                  "clamp_sequence", "contact_verification"])
        if any(s.arm for s in request.setups.values()):
            result["pending"].extend(["drive_envelope", "mount_joint", "tip_retention", "pressure_loss",
                                      "dynamic_loads", "arm_torsion", "lift_clearance", "guide_compliance"])
        if any(s.unload for s in request.setups.values()):
            result["pending"].extend(["edge_release", "gripper_sweep", "park_travel_limits",
                                      "hold_open_interlock", "transfer_validation"])
            if any(s.unload.edge_release for s in request.setups.values()):
                result["pending"].extend(["edge_drive_housings", "release_sequence", "stock_retention"])
    scores = {}
    for name, setup in request.setups.items():
        row = result["setups"][name] = _trial(points, depth, request, setup)
        if request.loads and row["status"] == "route_found":
            check = row["fixture"] = screen_fixture(model, points[1:], request, setup)
            if check["status"] != "vertical_screen_passed":
                row["status"] = "fixture_conflict"
                row.pop("visits")
                row.pop("legs")
        if row["status"] == "route_found":
            scores[name] = Priorities(setup.residual_risk, setup.total_cost_minor,
                                      setup.manufacturing_difficulty, setup.installation_difficulty)
    rank = shortlist(scores, cost_field="total_cost_minor")
    if request.trial_prefix and len(rank["preferred"]) == 1:
        key, = rank["preferred"]
        result["sweep_trial"] = _witness(request, points, key, result["setups"][key])
    if request.fixture_drawing and len(rank["preferred"]) == 1:
        key, = rank["preferred"]
        trial = result["fixture_trial"] = fixture_trial(model, request, key)
        setup = request.setups[key]
        if setup.unload and setup.unload.edge_release:
            trial["unload_poses"] = unload_poses(trial, setup, result["setups"][key]["fixture"]["arm"])
    return dict(result, status=rank["status"], comparison=rank)
