"""Transfer two radial elbows between retracted cylinders, keeping the rod tip fixed."""
import math
from itertools import product

from pydantic import Field, model_validator

from .coupled_axis import _housing_profile
from .cylinder_tools import RetractedCylinder
from .cylinder_trial import recognize
from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .guided_axis import _Input
from .ir.assembly_resolve import apply, invert_rigid, matmul, translate
from .learn.fitting_index import _rings, _rotation
from .learn.step_pair import ConflictingZero, _bounds, _common, _cross, _mounted
from .learn.translation import _box_gap, _distance, _gap, check_translation
from .metering import AirDevice, AirLine
from .slot_layout import Allowance, Length
from .stepped_joint import _rigid_matrix

EPS = 1e-5
ZERO = (0., 0., 0.)


class PortNeighbor(_Input):
    source: RouteExport
    reference_from_part_mm: list[list[float]] = Field(description="固定邻件到原缸 STEP 坐标的刚体变换")

    @model_validator(mode="after")
    def rigid(self):
        _rigid_matrix(self.reference_from_part_mm)
        return self


class ElbowTrial(_Input):
    port: Label
    step: str = Field(min_length=1, max_length=2048)
    sha256: Digest
    mouth_mm: Length


class InlineProbe(_Input):
    line: AirLine
    device: AirDevice
    radius_mm: Length = Field(description="包住直通件全部调节状态的管轴同心半径，非管半径")

    @model_validator(mode="after")
    def check_envelope(self):
        if self.line.inline is None or self.device.inline_length_mm is None:
            raise ValueError("an inline line and a device face distance are required")
        if self.line.tube_od_mm != self.device.tube_od_mm or self.radius_mm < self.line.tube_od_mm/2:
            raise ValueError("incompatible inline envelope or tubing")
        return self


class PortTransfer(_Input):
    basis: Label
    reference: RetractedCylinder
    replacement: RetractedCylinder
    fitting: RouteExport
    reference_from_fittings_mm: dict[Label, list[list[float]]] = Field(min_length=2, max_length=2)
    pilot_mm: Length
    stem_mm: Length
    mouth_mm: Length
    tube_od_mm: Length
    straight_mm: Length
    min_gap_mm: Length
    position_error_mm: Allowance
    angle_error_deg: float = Field(ge=0, le=90)
    angles_deg: list[float] = Field(min_length=1, max_length=12)
    neighbors: dict[Label, PortNeighbor] = Field(default_factory=dict, max_length=16)
    substitute: ElbowTrial | None = None
    inline_probes: dict[Label, InlineProbe] = Field(default_factory=dict, max_length=2)
    rod_travel_mm: Length | None = Field(default=None, description="从候选缸缩回位沿伸出方向复查的行程")
    rod_gap_mm: Length | None = Field(default=None, description="另行指定的杆件最小实体距离，依据记入 basis")

    @model_validator(mode="after")
    def limits(self):
        if not self.pilot_mm < self.stem_mm or self.tube_od_mm > self.mouth_mm:
            raise ValueError("expect pilot smaller than stem and tube no larger than mouth")
        if self.substitute and (self.substitute.port not in self.reference_from_fittings_mm
                                or self.tube_od_mm > self.substitute.mouth_mm):
            raise ValueError("require a known port and a substitute mouth at least as large as the tube")
        for name, probe in self.inline_probes.items():
            if name not in self.reference_from_fittings_mm or probe.line.tube_od_mm != self.tube_od_mm:
                raise ValueError("inline probe must match an installed port and its tube OD")
        if (self.rod_gap_mm is None) != (self.rod_travel_mm is None):
            raise ValueError("supply rod travel and independent rod gap together")
        if self.rod_travel_mm is not None and self.rod_travel_mm > self.replacement.stroke_mm:
            raise ValueError("rod travel exceeds replacement stroke")
        values = self.angles_deg
        if (0 not in values or any(not -180 < d <= 180 for d in values)
                or len(set(values)) != len(values)):
            raise ValueError("supply distinct angles in (-180,180] including the installed zero")
        for matrix in self.reference_from_fittings_mm.values():
            _rigid_matrix(matrix)
        return self


def _host(member, solids, diameter):
    c = recognize(member, solids)
    profile = _housing_profile(solids[c["housing"]], c)
    ports = [r for r in profile["transverse_surfaces"] if abs(r["diameter_mm"]-diameter) < EPS]
    if len(ports) != 2 or ports[1]["from_tip_mm"]-ports[0]["from_tip_mm"] <= EPS:
        raise ValueError("require exactly two axially distinct matching transverse bores")
    return c, ports


def _outward(row):
    lo, hi = row["patch_span_mm"]
    if lo <= 0 <= hi:
        raise ValueError("a through surface cannot identify the port side")
    return [d if lo > 0 else -d for d in row["direction"]]


def _shift(a, b):
    if (math.dist(_outward(a), _outward(b)) > EPS
            or math.dist(a["patch_span_mm"], b["patch_span_mm"]) > EPS):
        raise ValueError("changed radial port side or wall span")
    return [v-u for u, v in zip(a["line_point_mm"], b["line_point_mm"])]


def _normal(pose, ring):
    return [sum(a*b for a, b in zip(r, ring["outward"])) for r in pose[:3]]


def _match(ports, pose, shoulder):
    center = apply(pose, shoulder["point_mm"])
    normal = _normal(pose, shoulder)
    matches = []
    for i, row in enumerate(ports):
        axis = _outward(row)
        offset = [a-b for a, b in zip(center, row["line_point_mm"])]
        radius = sum(x*y for x, y in zip(offset, axis))
        if (math.dist(normal, [-x for x in axis]) <= EPS
                and math.dist(offset, [radius*x for x in axis]) <= EPS
                and radius >= max(map(abs, row["patch_span_mm"]))-EPS):
            matches.append(i)
    if len(matches) != 1:
        raise ValueError("unmatched fitting shoulder axis, direction or depth")
    return matches[0]


def _overlap_report(fitting, housing):
    # A tangent shoulder may yield a spurious zero in one operand order.
    # Preserve both answers and any independently classified interior point.
    readings = []
    for a, b in ((fitting, housing), (housing, fitting)):
        try:
            readings.append(dict(volume_mm3=_common(a, b)))
        except ConflictingZero as exc:
            readings.append(dict(volume_mm3=None, witness=exc.witness))
    a, b = [s["volume_mm3"] for s in readings]
    return dict(readings=readings, consistent_positive=bool(a and b and math.isclose(a, b, rel_tol=1e-6)),
                seat_verified=False, thread_verified=False)


def _seat_samples(pose, shoulder, cylinder, housing):
    """Nearest housing distances at the shoulder mid-circle, starting along the cylinder."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.gp import gp_Pnt

    center = apply(pose, shoulder["point_mm"])
    radius = (shoulder["inner_mm"]+shoulder["outer_mm"])/4
    u = [float(i == cylinder["axis"]) for i in range(3)]
    v = _cross(_normal(pose, shoulder), u)
    gaps = []
    for i in range(8):
        t = math.tau*i/8
        point = [c+radius*(a*math.cos(t)+b*math.sin(t)) for c, a, b in zip(center, u, v)]
        gaps.append(_gap(BRepBuilderAPI_MakeVertex(gp_Pnt(*point)).Vertex(), housing))
    return dict(center_mm=list(center), sample_radius_mm=radius, distances_mm=gaps,
                separated_samples=sum(g > EPS for g in gaps), seal_verified=False)


def _rotation_limits(pose, shoulder, neighbors, gap):
    """An outer edge of a complete annulus stays put under every coaxial turn.

    Distance from this subset to any obstacle is an upper bound on the
    clearance attainable by the entire fitting, even between angular samples.
    """
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir, gp_Pnt

    center = apply(pose, shoulder["point_mm"])
    axis = gp_Ax2(gp_Pnt(*center), gp_Dir(*_normal(pose, shoulder)))
    circle = BRepBuilderAPI_MakeEdge(gp_Circ(axis, shoulder["outer_mm"]/2)).Edge()
    limits = {}
    for name, solid in neighbors.items():
        distance = BRepExtrema_DistShapeShape(circle, solid)
        if not distance.IsDone() or not distance.NbSolution():
            raise ValueError("cannot bound the fitting shoulder clearance")
        a, b = distance.PointOnShape1(1).Coord(), distance.PointOnShape2(1).Coord()
        bound = math.dist(a, b)
        if not math.isfinite(bound):
            raise ValueError("invalid clearance witness")
        limits[name] = dict(shoulder_mm=list(a), obstacle_mm=list(b), clearance_upper_mm=bound,
                            all_angles_below_nominal_gap=bound+EPS < gap)
    return limits


def _clearance(one, other, required):
    lower = _box_gap(_bounds(one), _bounds(other), ZERO, ZERO)
    if lower > required+EPS:
        return lower, True, None
    gap, volume = _distance(one, other, ZERO)
    return (0. if volume else gap), False, volume


def _option(q, pose, part, shoulder, mouth, angle, fixed, probe=None):
    from .learn.step_access import _cylinder

    axis = [-x for x in _normal(pose, shoulder)]
    center = apply(pose, shoulder["point_mm"])
    turn = _rotation(center, axis, angle)+[[0., 0., 0., 1.]]
    matrix = matmul(turn, pose)
    body = _mounted(part, matrix[:3])
    start, direction = apply(matrix, mouth["point_mm"]), _normal(matrix, mouth)
    lead = probe.line.before_mm if probe else q.straight_mm
    end = [a+lead*b for a, b in zip(start, direction)]
    tube = _cylinder(start, direction, q.tube_od_mm/2, 0., lead)
    errors, objects, gaps, failures = {}, dict(fitting=body, tube=tube), [], []
    if _common(body, tube) > EPS:
        failures.append("tube_inside_fitting")
    envelope = None
    if probe:
        back = lead + probe.device.inline_length_mm
        last = back + probe.line.after_mm
        objects["inline"] = _cylinder(start, direction, probe.radius_mm, lead, back)
        objects["tail"] = _cylinder(start, direction, q.tube_od_mm/2, back, last)
        required_span = math.fsum((lead, probe.device.inline_length_mm, probe.line.after_mm,
                                   probe.line.allowance_mm))
        if probe.line.available_mm is not None and probe.line.available_mm < required_span:
            failures.append("straight_space")
        envelope = dict(model=probe.line.inline, near_mm=end, radius_mm=probe.radius_mm,
                        far_mm=[a+back*b for a, b in zip(start, direction)],
                        tail_end_mm=[a+last*b for a, b in zip(start, direction)],
                        required_span_mm=required_span, available_mm=probe.line.available_mm)
    for name, obj in objects.items():
        radius = max(math.hypot(*_cross(axis, [x-y for x, y in zip(pt, center)]))
                     for pt in product(*zip(*_bounds(obj))))
        loss = q.position_error_mm + 2*radius*math.sin(math.radians(q.angle_error_deg)/2)
        errors[name] = loss
        required = q.min_gap_mm+loss
        # Only the lead-to-mouth and adjacent tube-to-probe faces intentionally meet.
        # All segments on this branch share the same rigid placement error.
        if name in ("inline", "tail"):
            gap, bound, overlap = _clearance(obj, body, q.min_gap_mm)
            gaps.append(dict(pair=[name, "fitting"], gap_mm=gap, box_bound=bound,
                             overlap_mm3=overlap, required_mm=q.min_gap_mm))
            if gap < q.min_gap_mm:
                failures.append(name+":fitting")
        for i, other in fixed.items():
            if i == "housing" and name == "fitting":
                continue
            gap, bound, overlap = _clearance(obj, other, required)
            gaps.append(dict(pair=[name, i], gap_mm=gap, box_bound=bound,
                             overlap_mm3=overlap, required_mm=required))
            if gap < required:
                failures.append(name+":"+i)
    return (dict(angle_deg=angle, pose_mm=matrix, outlet_mm=start, tube_end_mm=end, losses_mm=errors,
                 inline_envelope=envelope, checks=gaps, failures=failures), objects)


def _pair(a, b, gap):
    failures, checks = [], []
    for ka, sa in a[1].items():
        for kb, sb in b[1].items():
            required = gap+a[0]["losses_mm"][ka]+b[0]["losses_mm"][kb]
            distance, bound, overlap = _clearance(sa, sb, required)
            checks.append(dict(pair=[ka, kb], required_mm=required, gap_mm=distance,
                               box_bound=bound, overlap_mm3=overlap))
            if distance < required:
                failures.append(ka+":"+kb)
    return dict(angles_deg=[a[0]["angle_deg"], b[0]["angle_deg"]], checks=checks, failures=failures)


def _interfaces(part, stem_mm, mouth_mm):
    rings = list(_rings(part))
    seats = [r for r in rings if abs(r["inner_mm"]-stem_mm) <= EPS]
    if len(seats) != 1:
        raise ValueError("expected one matching annular shoulder")
    shoulder, = seats
    mouths = [r for r in rings if abs(r["inner_mm"]-mouth_mm) <= EPS
              and abs(sum(x*y for x, y in zip(r["outward"], shoulder["outward"]))) < EPS]
    if len(mouths) != 1:
        raise ValueError("expected one matching perpendicular mouth")
    return shoulder, mouths[0]


def _elbow_frame(part, shoulder, mouth):
    # Local +Z points into the cylinder, +X follows the outlet. STEP origins
    # and the distance from the shoulder to the outlet can both change.
    z = shoulder["outward"]
    y = _cross(z, mouth["outward"])
    y = [a/math.hypot(*y) for a in y]
    x = _cross(y, z)
    frame = [list(row) for row in zip(x, y, z, shoulder["point_mm"])] + [[0., 0., 0., 1.]]
    inv = invert_rigid(frame)
    depth = _bounds(_mounted(part, inv[:3]))[1][2]
    if depth <= EPS or apply(inv, mouth["point_mm"])[0] <= EPS:
        raise ValueError("cannot establish projecting stem and outward outlet")
    return frame, depth


def _rod_trials(q, new, rod, options, feasible):
    travel = q.rod_travel_mm
    if travel > new["stroke_mm"] + EPS:
        raise ValueError("rod travel exceeds measured stroke")
    end = tuple(new["sign"]*travel if i == new["axis"] else 0. for i in range(3))
    # Reuse one sweep per angle and port, independent of the opposite port.
    passed = set()
    for i, rows in enumerate(options.values()):
        angles = {pair["angles_deg"][i] for pair in feasible}
        for row, shapes in rows:
            angle = row["angle_deg"]
            if angle not in angles:
                continue
            checks = row["rod_checks"] = {}
            for name, body in shapes.items():
                required = q.rod_gap_mm+row["losses_mm"][name]
                result = check_translation({"rod": rod}, {name: body}, [ZERO, end], required, 128)
                checks[name] = dict(required_mm=required, **result)
            if all(s["status"] == "clear" for s in checks.values()):
                passed.add((i, angle))
    for pair in feasible:
        pair["rod_clear"] = all(item in passed for item in enumerate(pair["angles_deg"]))
    return [row for row in feasible if row["rod_clear"]]


def plan_port_transfer(request, original, replacement, part, *, neighbors=None, substitute=None):
    q = PortTransfer.model_validate(request)
    old, before = _host(q.reference, original, q.pilot_mm)
    new, after = _host(q.replacement, replacement, q.pilot_mm)
    if (old["axis"], old["sign"]) != (new["axis"], new["sign"]):
        raise ValueError("align both cylinder axes and signs before comparison")
    alignment = [0., 0., 0.]
    alignment[old["axis"]] = old["tip_mm"]-new["tip_mm"]
    shoulder, mouth = _interfaces(part, q.stem_mm, q.mouth_mm)
    if (substitute is None) != (q.substitute is None):
        raise ValueError("require the declared substitute solid")
    comparison = None
    if q.substitute:
        alt_seat, alt_mouth = _interfaces(substitute, q.stem_mm, q.substitute.mouth_mm)
        original_frame, depth = _elbow_frame(part, shoulder, mouth)
        alt_frame, alt_depth = _elbow_frame(substitute, alt_seat, alt_mouth)
        if abs(depth-alt_depth) > EPS:
            raise ValueError("changed insertion depth requires a separate port review")
        registration = matmul(original_frame, invert_rigid(alt_frame))
        comparison = dict(port=q.substitute.port, step_sha256=q.substitute.sha256,
                          fitting_from_substitute_mm=registration, evidence="step_only",
                          original_shoulder_od_mm=shoulder["outer_mm"], shoulder_od_mm=alt_seat["outer_mm"],
                          original_depth_mm=depth, depth_mm=alt_depth, function_verified=False)
    fixed = {"housing" if i == new["housing"] else f"body{i}": obj
             for i, obj in enumerate(replacement) if i not in (new["rod"], new["nut"])}
    if set(neighbors or {}) != set(q.neighbors):
        raise ValueError("require the exact declared set of fixed neighbor solids")
    neighbor_refs = {}
    for name, ref in q.neighbors.items():
        pose = matmul(translate(*[-d for d in alignment]), ref.reference_from_part_mm)
        fixed["neighbor:"+name] = _mounted(neighbors[name], pose[:3])
        neighbor_refs[name] = dict(pose_mm=pose, native_sha256=ref.source.native_sha256,
                                   step_sha256=ref.source.sha256, configuration=ref.source.configuration)
    placements, options, used = {}, {}, set()
    for name, pose in q.reference_from_fittings_mm.items():
        i = _match(before, pose, shoulder)
        if i in used:
            raise ValueError("both fittings refer to the same port")
        used.add(i)
        delta = _shift(before[i], after[i])
        shifted = matmul(translate(*delta), pose)
        active, seat, outlet = part, shoulder, mouth
        if q.substitute and name == q.substitute.port:
            shifted = matmul(shifted, registration)
            active, seat, outlet = substitute, alt_seat, alt_mouth
        if _match(after, shifted, seat) != i:
            raise ValueError("replacement port mismatch")
        rows = [_option(q, shifted, active, seat, outlet, d, fixed, q.inline_probes.get(name))
                for d in q.angles_deg]
        installed = next(bodies["fitting"] for row, bodies in rows if row["angle_deg"] == 0)
        placements[name] = dict(old=before[i], new=after[i],
                                rotation_limits=_rotation_limits(shifted, seat, {
                                    k: fixed["neighbor:"+k] for k in neighbor_refs}, q.min_gap_mm),
                                original_seat=_seat_samples(pose, shoulder, old, original[old["housing"]]),
                                new_seat=_seat_samples(shifted, seat, new, fixed["housing"]),
                                change_at_fixed_tip_mm=[x+y for x, y in zip(delta, alignment)],
                                original_overlap=_overlap_report(_mounted(part, pose[:3]), original[old["housing"]]),
                                transferred_overlap=_overlap_report(installed, fixed["housing"]),
                                options=[row for row, _ in rows])
        options[name] = [v for v in rows if not v[0]["failures"]]
    pairs = [_pair(a, b, q.min_gap_mm) for a, b in product(*options.values())]
    feasible = [row for row in pairs if not row["failures"]]
    external_count = len(feasible)
    rod_count = None
    if q.rod_travel_mm is not None:
        feasible = _rod_trials(q, new, replacement[new["rod"]], options, feasible)
        rod_count = len(feasible)
    trial = None
    if feasible:
        chosen = min(feasible, key=lambda row: (sum(map(abs, row["angles_deg"])), row["angles_deg"]))
        trial = dict(zip(options, chosen["angles_deg"]))
        for name, angle in trial.items():
            row, solids = next(v for v in options[name] if v[0]["angle_deg"] == angle)
            placements[name]["trial_overlap"] = (_overlap_report(solids["fitting"], fixed["housing"])
                                                 if angle else placements[name]["transferred_overlap"])
    return dict(status="hold", motion_authorized=False, production_release=False, purchase_authorized=False,
                basis=q.basis, replacement_to_reference_mm=translate(*alignment),
                inputs=q.model_dump(mode="json", exclude={"reference", "replacement", "fitting", "neighbors", "substitute"}),
                substitute=comparison,
                fixed_neighbors=neighbor_refs, external_scope="declared_neighbors" if neighbor_refs else "cylinder_only",
                sources={k: dict(step_sha256=r.sha256, native_sha256=r.native_sha256, configuration=r.configuration)
                         for k, r in (("reference", q.reference.source), ("replacement", q.replacement.source),
                                      ("fitting", q.fitting))},
                reference=old, replacement=new, placements=placements, pair_order=list(options), pairs=pairs,
                external_clearance_trials=external_count, rod_clearance_trials=rod_count, trial_angles_deg=trial,
                pending=["curved_seat_and_seal", "thread_and_stem_overlap", "port_identity_and_flow",
                         "moving_rod_and_nut", "external_neighbors", "bend_and_hose_route", "installation_turn"]
                + (["substitute_identity_and_rating", "flow_control_and_dynamic_response"] if comparison else [])
                + (["inline_body_mount_and_adjustment", "inline_direction_and_flow"] if q.inline_probes else []))
