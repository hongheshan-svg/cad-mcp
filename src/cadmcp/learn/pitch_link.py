"""Read a pin pair, a thread envelope and a seat pattern from mounted STEP solids."""
from itertools import combinations
import math

from ..ir.assembly_resolve import translate
from ..pitch_link import engaged, pose, reach
from ..pivot_sweep import transform
from .arc_slot import _body
from .locator_walls import _items
from .paired_span import _distance_bound
from .step_pair import ConflictingZero, _bounds, _common, _mounted
from .trunnion import placed

EPS = 1e-5
ROLES = ("left_pin", "right_pin", "swivel", "sleeve", "link_rod", "anchor", "axle")


def _walls(shape, axis, internal):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    for face in _items(shape, TopAbs_FACE, "Face"):
        s = BRepAdaptor_Surface(face)
        if s.GetType() != GeomAbs_Cylinder:
            continue
        c = s.Cylinder()
        if c.Direct() != ((face.Orientation() == TopAbs_REVERSED) == internal):
            continue
        if math.hypot(*(x for i, x in enumerate(c.Axis().Direction().Coord()) if i != axis)) > 1e-8:
            continue
        centre = tuple(x for i, x in enumerate(c.Location().Coord()) if i != axis)
        yield centre, 2*c.Radius(), tuple(p[axis] for p in _bounds(face))


def _pin(shapes, centre, bore, members, pins):
    seats = []
    for name in members:
        spans = [s for c, d, s in _walls(shapes[name], 0, True)
                 if math.dist(c, centre) < EPS and abs(d-bore) < EPS]
        if not spans:
            raise ValueError("missing coaxial pin bore on "+name)
        seats.append(spans)
    axes = []
    for name in pins:
        sizes = [(d, s) for c, d, s in _walls(shapes[name], 0, False)
                 if math.dist(c, centre) < EPS and d <= bore+EPS]
        if not sizes:
            raise ValueError("missing coaxial pin on "+name)
        diameter = max(d for d, _ in sizes)
        for spans in seats:
            if not any(min(b, y)-max(a, x) > EPS for d, (a, b) in sizes if abs(d-diameter) < EPS
                       for x, y in spans):
                raise ValueError("pin does not reach both members: "+name)
        axes.append(diameter)
    return axes


def _mount(shapes, q):
    def centres(name, diameter, y):
        return sorted({(round(x, 6), round(v, 6)) for (x, v), d, _ in _walls(shapes[name], 2, True)
                       if abs(d-diameter) < EPS and abs(v-y) < EPS})

    src = centres("anchor", q.anchor_clearance_bore_mm, q.fixed_yz_mm[0])
    dst = centres(q.seat, q.seat_pilot_mm, q.seat_row_y_mm)
    if len(src) != 2 or len(dst) != 2:
        raise ValueError("expected exactly two registered mounting bores per row")
    dx, dy = (a-b for a, b in zip(dst[0], src[0]))
    if math.dist((src[1][0]+dx, src[1][1]+dy), dst[1]) > EPS:
        raise ValueError("mounting patterns have different pitch")
    dz = _bounds(shapes[q.seat])[0][2]-_bounds(shapes["anchor"])[1][2]
    return dict(anchor_xy_mm=src, seat_xy_mm=dst, centre_offset_mm=math.hypot(dx, dy),
                plane_gap_mm=dz, trial_shift_mm=[dx, dy, dz], seating_verified=False)


def _threads(shapes, q):
    def band(name, diameter, internal):
        rows = [(x, lo, hi) for (x, z), d, (lo, hi) in _walls(shapes[name], 1, internal)
                if abs(z-q.fixed_yz_mm[1]) < EPS and abs(d-diameter) < EPS]
        if not rows or any(math.dist(row, rows[0]) > EPS for row in rows):
            raise ValueError("missing or ambiguous axial band on "+name)
        return rows[0]

    x, a, b = band("sleeve", q.sleeve_pilot_mm, True)
    u, c, d = band("link_rod", q.male_nominal_mm, False)
    lo, hi = q.rod_band_mm
    y = q.fixed_yz_mm[0]
    if abs(x-u) > EPS or y-hi < c-EPS or y-lo > d+EPS:
        raise ValueError("rod and sleeve axes or candidate thread extent disagree")
    y = q.moving_yz_mm[0]
    return [y-b, y-a]


def _core(q, sleeve):
    """A contained coaxial annulus lies inside the nut at every clock angle."""
    from .step_access import _cylinder
    from .step_change import _cut_solids

    x = next(x for (x, z), d, _ in _walls(sleeve, 1, True)
             if abs(z-q.moving_yz_mm[1]) < EPS and abs(d-q.sleeve_pilot_mm) < EPS)
    centre = (x, *q.moving_yz_mm)
    a, b = q.core_band_mm
    inner, outer = q.core_diameters_mm
    ring, = _cut_solids(_cylinder(centre, (0, -1, 0), outer/2, a, b),
                        _cylinder(centre, (0, -1, 0), inner/2, a-1, b+1))
    if _cut_solids(ring, sleeve):
        raise ValueError("claimed annulus exceeds sleeve material")
    return ring


def _rotate(src, dst, angle, dx):
    matrix = transform(0, (0., *src), angle)
    for row, v in zip(matrix, [dx, dst[0]-src[0], dst[1]-src[1]]):
        row[3] += v
    return matrix


def assemble(q, base, raw, parts, extra):
    fixed, moving = placed(base, raw, parts)
    if q.fork not in base.attached or q.seat not in fixed or set(ROLES) & (fixed.keys() | moving.keys()):
        raise ValueError("unregistered or ambiguous pitch link members")
    for k in ROLES:
        moving[k] = _mounted(_body(extra[k], "Z")[0], getattr(q, k).pose[:3], copy=False)
    shapes = fixed | moving
    axes = _pin(shapes, q.moving_yz_mm, q.pivot_bore_mm, (q.fork, "swivel"), ROLES[:2])
    if _bounds(shapes["left_pin"])[1][0] >= _bounds(shapes["right_pin"])[0][0]:
        raise ValueError("moving pins out of order")
    axle, = _pin(shapes, q.fixed_yz_mm, q.pivot_bore_mm, ("anchor", "link_rod"), ("axle",))
    return shapes, set(fixed), dict(moving_pins_mm=axes, axle_mm=axle, sleeve_mm=_threads(shapes, q),
                                     mount=_mount(shapes, q))


def positions(q, base, shapes, fixed, shift, angle):
    dx, dy, dz = shift
    origin, p, f = base.pivot_yz_mm, q.moving_yz_mm, q.fixed_yz_mm
    end = (f[0]+dy, f[1]+dz)
    state = pose(origin, p, end, angle)
    rotor = transform(0, (0., *origin), angle)
    arm = _rotate(p, state["pin_yz_mm"], state["rod_deg"], dx)
    rod = _rotate(f, end, state["rod_deg"], dx)
    mount = translate(dx, dy, dz)[:3]
    matrices = dict(anchor=mount, axle=mount, swivel=arm, sleeve=arm, link_rod=rod)
    return state, {k: v if k in fixed else _mounted(v, matrices.get(k, rotor), copy=False)
                   for k, v in shapes.items()}


def _recover_overlay(q, shapes, models, length):
    """A shared-interior witness rules out zero. Require two positive remeasurements.

    Both parts rotate together. In the unrotated sleeve frame only the
    pin-to-pin distance changes. Also recheck the actual pair in a rotated
    world frame. Do not apply this exception to any other contact pair.
    """
    dy = length-(q.fixed_yz_mm[0]-q.moving_yz_mm[0])
    rod = _mounted(shapes["link_rod"], translate(0., dy, 0.)[:3], copy=False)
    local = _common(rod, shapes["sleeve"])
    quarter = transform(1, (0., 0., 0.), 90.)
    rotated = _common(*(_mounted(models[k], quarter, copy=False) for k in ("link_rod", "sleeve")))
    if min(local, rotated) <= EPS or not math.isclose(local, rotated, rel_tol=1e-8, abs_tol=EPS):
        raise ValueError("unconfirmed sleeve and rod overlap")
    return dict(local_mm3=local, rotated_mm3=rotated)


def _branch(q, base, shapes, fixed, measurements, shift):
    anchor = [a+b for a, b in zip(q.fixed_yz_mm, shift[1:])]
    curve = reach(base.pivot_yz_mm, q.moving_yz_mm, anchor, base.travel_deg, q.rod_band_mm,
                  measurements["sleeve_mm"], q.end_loss_mm, q.engagement_mm)
    angles = sorted({0., *base.travel_deg, *q.probes_deg, *curve["dead_centres_deg"]})
    if angles[0] < base.travel_deg[0] or angles[-1] > base.travel_deg[1]:
        raise ValueError("angle outside the requested travel")
    pairs = [(a, b) for a, b in combinations(shapes, 2)
             if a in ROLES or b in ROLES or {a, b} == {q.seat, q.fork}]
    same = {k: "fixed" if k in fixed else "rotor" for k in shapes}
    same.update(anchor="fixed", axle="fixed", sleeve="arm", swivel="arm", link_rod="rod")
    core = _core(q, shapes["sleeve"])
    cached, rows = {}, []
    for angle in angles:
        state, models = positions(q, base, shapes, fixed, shift, angle)
        boxes = {k: _bounds(v) for k, v in models.items()}
        hits, overlay, recovery = [], 0., None
        for a, b in pairs:
            if _distance_bound(boxes[a], boxes[b]) > EPS:
                continue
            if (a, b) in cached:
                volume = cached[a, b]
            else:
                try:
                    volume = _common(models[a], models[b])
                except ConflictingZero as exc:
                    if {a, b} != {"sleeve", "link_rod"}:
                        raise
                    recovery = _recover_overlay(q, shapes, models, state["span_mm"])
                    recovery["witness_mm"] = exc.witness["point_mm"]
                    volume = recovery["local_mm3"]
                if same[a] == same[b]:
                    cached[a, b] = volume
            if not math.isfinite(volume):
                raise ValueError("invalid intersection")
            if {a, b} == {"sleeve", "link_rod"}:
                overlay = volume
            elif volume > 0:
                hits.append(dict(pair=[a, b], overlap_mm3=volume))
        trial = _rotate(q.moving_yz_mm, state["pin_yz_mm"], state["rod_deg"], shift[0])
        inside = _mounted(core, trial, copy=False)
        common = (_common(inside, models[q.seat])
                  if _distance_bound(_bounds(inside), boxes[q.seat]) <= EPS else 0.)
        if common > EPS and not any(set(hit["pair"]) == {"sleeve", q.seat}
                                    and hit["overlap_mm3"]+EPS >= common for hit in hits):
            raise ValueError("inscribed annulus contradicts sleeve intersection")
        rows.append(dict(**state, engagement_mm=engaged(state["span_mm"], curve),
                         all_phases_seat_lower_mm3=common,
                         sleeve_rod_overlay_mm3=overlay, collisions=hits))
        if recovery:
            rows[-1]["overlay_recheck"] = recovery
    issues = []
    if curve["dead_centres_deg"]:
        issues.append("dead_centre")
    if not curve["covers_engagement"]:
        issues.append("insufficient_engagement")
    if any(row["all_phases_seat_lower_mm3"] > EPS for row in rows):
        issues.append("seat_collision_all_sleeve_phases")
    if any(row["collisions"] for row in rows):
        issues.append("sampled_interference")
    return dict(shift_mm=shift, anchor_yz_mm=anchor, reach=curve, issues=issues,
                pair_count=len(pairs), samples=rows)


def check_link(q, base, raw, parts, extra):
    shapes, fixed, measurements = assemble(q, base, raw, parts, extra)
    shift = measurements["mount"]["trial_shift_mm"]
    issues = ["unverified_thread_form", "discrete_collision_samples"]
    if abs(q.female_nominal_mm-q.male_nominal_mm) > EPS:
        issues.append("thread_nominal_mismatch")
    scenarios = {"registered": _branch(q, base, shapes, fixed, measurements, [0., 0., 0.])}
    if math.hypot(*shift) > EPS:
        issues.append("anchor_registration_mismatch")
        scenarios["aligned_trial"] = _branch(q, base, shapes, fixed, measurements, shift)
    return dict(basis=q.basis, thread_basis=q.thread_basis, issues=issues, measurements=measurements,
                scenarios=scenarios, travel_deg=base.travel_deg, thread_verified=False,
                strength_verified=False, continuous_clearance_verified=False,
                motion_authorized=False, assembly_release=False, production_release=False)
