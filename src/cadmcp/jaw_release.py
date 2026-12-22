"""Trial relief in a shared carrier. All motions start in the registered seated pose."""
import base64
from hashlib import sha256
import math

from pydantic import Field

from .drawing_delivery import Label
from .ir.assembly_resolve import invert_rigid, translate
from .ir.common import Strict
from .jaw_motion import mount_bodies
from .jaw_pickup import Length
from .learn.step_pair import _bounds, _common, _mounted
from .learn.translation import check_translation

_ZERO = (0., 0., 0.)


class CarrierRelease(Strict):
    basis: Label = Field(description="以登记姿态放件、张开到登记行程终点、沿气爪 +X 撤指的假设和改载具依据")
    carrier: Label = Field(description="所有路径中同一版本的单实体固定载具键。仅生成开槽副本")
    withdraw_mm: Length
    extra_mm: Length = Field(description="相对每条路径净距和误差总和另加的开槽留量")
    grid_mm: Length = Field(description="在载具零件坐标系向外取整的步距")

    def bind(self, routes, products):
        if not routes or routes.keys() != products.keys():
            raise ValueError("release needs one route for every product")
        refs = set()
        for route in routes.values():
            fixture = route.obstacles.get(self.carrier)
            if not fixture or fixture.bodies != 1:
                raise ValueError("register a single solid carrier in every scene")
            ref = fixture.source
            refs.add((ref.native_sha256, ref.configuration, ref.sha256))
        if len(refs) != 1:
            raise ValueError("release trials must use the same carrier revision and configuration")


def capture_head(moving, proof, request):
    from .jaw_fit import _interface

    seats, _ = _interface([moving[f"Drive[{i}]"] for i in range(3)], request["mouth_mm"])
    opening = request["pickup"]["travel_mm"]-proof["contact_at_mm"]
    if opening <= 0:
        raise ValueError("no outward travel at the seated position")
    product = request["pickup"]["products"][proof["product"]]
    return dict(moving=dict(moving), sliders=[f"Drive[{s[0]}]" for s in seats],
                patches=proof["patches"], minimum_mm2=product["min_area_mm2"],
                opening=opening, sha256=proof["sha256"])


def _shift(shape, v):
    return _mounted(shape, translate(*v)[:3], copy=False)


def _sides(head):
    for sign, name, slider in zip((-1, 1), ("Minus", "Plus"), head["sliders"], strict=True):
        yield name, slider, (0., sign*head["opening"], 0.)


def _boxes(study, heads):
    """Bound both the opening and the retraction in the same part coordinates."""
    q = study.release
    envelopes = {"Minus": [], "Plus": []}
    for key, head in heads.items():
        route = study.routes[key]
        pose = invert_rigid(route.obstacles[q.carrier].drive_from_obstacle_mm)
        pad = route.clearance_mm+route.error_mm+q.extra_mm
        for name, _, delta in _sides(head):
            for v in (_ZERO, delta, (q.withdraw_mm, delta[1], 0.)):
                shape = _mounted(_shift(head["moving"][name], v), pose[:3], copy=False)
                lo, hi = _bounds(shape)
                envelopes[name].append(([x-pad for x in lo], [x+pad for x in hi]))
    boxes = []
    for rows in envelopes.values():
        grid = q.grid_mm
        lower, upper = zip(*rows)
        boxes.append([[grid*math.floor(min(axis)/grid) for axis in zip(*lower)],
                      [grid*math.ceil(max(axis)/grid) for axis in zip(*upper)]])
    return boxes


def _support(carrier, work):
    """Nominal coplanar support against -X. No strength or restraint credit."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    from .jaw_fit import _area, _each

    def planes(shape, direction):
        for obj in _each(shape, TopAbs_FACE):
            face = TopoDS.Face(obj)
            adaptor = BRepAdaptor_Surface(face)
            if adaptor.GetType() == GeomAbs_Plane:
                plane = adaptor.Plane()
                sign = -1 if face.Orientation() == TopAbs_REVERSED else 1
                if math.dist(plane.Axis().Direction().Coord(), (direction*sign, 0., 0.)) <= 1e-9:
                    yield face, plane.Location().X()

    pads = list(planes(carrier, 1))
    return math.fsum(_area(a, b) for b, y in planes(work, -1) for a, x in pads if abs(x-y) <= 1e-6)


def _scene(route, items):
    fixed = {}
    for key, item in route.obstacles.items():
        for label, body in mount_bodies(key, items[key], item.bodies, item.drive_from_obstacle_mm):
            if label in fixed:
                raise ValueError("ambiguous obstacle name")
            fixed[label] = body
    return fixed


def _obstruction(head, obstacles):
    """An obstructed portion cannot also act as usable finger contact."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    from .jaw_fit import _area
    from .jaw_pickup import _planes

    moving = head["moving"]
    result = {}
    for sign, name, patch in zip((-1, 1), ("Minus", "Plus"), head["patches"], strict=True):
        y = patch["center_mm"][1]
        occupied = {}
        for face in _planes(moving["Product"], sign, y):
            for pad in _planes(moving[name], -sign, y):
                op = BRepAlgoAPI_Common(face, pad)
                if not op.IsDone() or op.Shape().IsNull():
                    raise ValueError("failed to recover contact faces")
                region = op.Shape()
                if not _area(face, pad):
                    continue
                for key, shape in obstacles.items():
                    area = _area(region, shape)
                    if area:
                        occupied[key] = occupied.get(key, 0.)+area
        # Different solids may occlude the same area. The largest individual
        # obstruction gives an upper bound without double-counting overlaps.
        ceiling = patch["area_mm2"]-max(occupied.values(), default=0.)
        if ceiling < -1e-6:
            raise ValueError("obstruction exceeds nominal contact")
        result[name] = dict(occupied_mm2=occupied, remaining_upper_mm2=max(0., ceiling),
                            minimum_mm2=head["minimum_mm2"], insufficient=ceiling+1e-6 < head["minimum_mm2"])
    return result


def _check(head, route, q, fixed, saved):
    from .learn.contact_sweep import contact_sweep

    limit = route.clearance_mm+route.error_mm
    opened = dict(head["moving"])
    product = opened.pop("Product")
    carrier = q.carrier
    original = fixed[carrier]
    revised = _mounted(saved, route.obstacles[carrier].drive_from_obstacle_mm[:3])
    after = {**fixed, carrier: revised}
    support = {}
    for key, part in [("released", product), *(("fixed:"+k, v) for k, v in fixed.items() if k != carrier)]:
        before, now = _support(original, part), _support(revised, part)
        support[key] = dict(before_mm2=before, after_mm2=now, lost_mm2=max(0., before-now))
    overlap = {k: _common(product, v) for k, v in after.items()}
    contacts = _obstruction(head, after)
    opening, sweep = {}, {}
    for name, slider, delta in _sides(head):
        group = {k: opened[k] for k in (name, slider)}
        opening[name] = {stage: check_translation(group, obstacles, [_ZERO, delta], limit, route.checks_per_path)
                         for stage, obstacles in (("original", fixed), ("revised", after))}
        sweep[name] = contact_sweep(group[name], product, delta)
        opened.update({k: _shift(v, delta) for k, v in group.items()})
    withdrawal = check_translation(opened, after, [_ZERO, (q.withdraw_mm, 0., 0.)], limit, route.checks_per_path)
    exit_gap = check_translation(opened, {"released": product}, [_ZERO, (q.withdraw_mm, 0., 0.)],
                                 limit, route.checks_per_path)
    stages = [withdrawal, exit_gap, *(v["revised"] for v in opening.values())]
    issues = []
    if any(v["insufficient"] for v in contacts.values()):
        issues.append("obstructed_contact")
    if any(overlap.values()):
        issues.append("seated_product_interference")
    if any(s["lost_mm2"] > 1e-6 for s in support.values()):
        issues.append("support_area_reduced")
    if any(s["status"] == "overlap" for s in sweep.values()):
        issues.append("finger_product_interference")
    if any(s["status"] == "blocked" for s in stages):
        issues.append("clearance")
    pending = any(s["status"] == "unresolved" for s in [*stages, *sweep.values()])
    return dict(status="blocked" if issues else "unresolved" if pending else "geometry_only",
                issues=issues, contact_step_sha256=head["sha256"], opening_mm=head["opening"],
                required_gap_mm=limit, support=support, seated_overlap_mm3=overlap, opening=opening,
                contact_access=contacts, separating_from_product=sweep, withdrawal=withdrawal,
                withdrawal_from_product=exit_gap)


def review_release(study, heads, load_scene, *, load_proxy=None):
    from .learn.jaw_pocket import pocket_trial

    q = study.release
    if heads.keys() != study.routes.keys():
        raise ValueError("incomplete release head capture")
    boxes = _boxes(study, heads)
    report = dict(scope="seated_release_fixed_obstacles_only", basis=q.model_dump(mode="json"),
                  boxes_mm=boxes, products={}, native_verified=False, production_release=False,
                  purchase_authorized=False, motion_authorized=False, selection_credit=False,
                  pending=["support_and_location", "fixture_strength", "fasteners", "stage_motion", "process_review"])
    saved = None
    for key, route in study.routes.items():
        items, _ = load_scene(route)
        if saved is None:
            try:
                saved, raw, proof = pocket_trial(items[q.carrier], boxes)
            except ValueError as exc:
                return dict(report, status="unresolved", reason=str(exc))
            if not proof["passed"] or sha256(raw).hexdigest() != proof["sha256"]:
                raise ValueError("carrier relief trial failed round-trip")
            if study.export_step:
                proof["step_base64"] = base64.b64encode(raw).decode("ascii")
            report["carrier"] = proof
        fixed = _scene(route, items)
        side = report["products"][key] = _check(heads[key], route, q, fixed, saved)
        if top := (study.top_pickup or {}).get(key):
            from .top_pickup import compare_top

            fixed[q.carrier] = _mounted(saved, route.obstacles[q.carrier].drive_from_obstacle_mm[:3])
            if top.feed_turn and top.feed_turn.station:
                from .top_station import proxy_scene

                fixed = proxy_scene(top.feed_turn.station, fixed, load_proxy)
            side["top_pickup"] = compare_top(top, key, study.grip.products[key], heads[key],
                                             fixed, route, q.withdraw_mm, side, study.export_step)
    states = {row["status"] for row in report["products"].values()}
    return dict(report, status=next(s for s in ("blocked", "unresolved", "geometry_only") if s in states))
