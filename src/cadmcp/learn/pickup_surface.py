"""Compare a translational handoff to the saved product and screen two-cup pitches."""
import math

from ..ir.assembly_resolve import apply, invert_rigid, matmul, translate
from ..jaw_pickup import _planes
from .bank_pickup import _dot, _registration, _rotate
from .bank_transfer import _station_pair
from .locator_walls import _items
from .step_pair import _bounds, _cross, _mounted
from .translation import _gap


def _difference(shape, relative, tol):
    """A surface vertex away from the other boundary disproves equality, even in a recess."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.TopAbs import TopAbs_IN, TopAbs_OUT, TopAbs_SHELL, TopAbs_VERTEX
    from OCP.gp import gp_Pnt

    classifier = BRepClass3d_SolidClassifier(shape)
    shells = list(_items(shape, TopAbs_SHELL, "Shell"))
    vertices = set()
    for vertex in _items(shape, TopAbs_VERTEX, "Vertex"):
        vertices.add(BRep_Tool.Pnt_s(vertex).Coord())
        if len(vertices) >= 192:
            break
    for direction, transform in (("delivered_only", relative), ("target_only", invert_rigid(relative))):
        for xyz in sorted(vertices):
            point = apply(transform, xyz)
            p = gp_Pnt(*point)
            classifier.Perform(p, tol)
            state = classifier.State()
            if state not in (TopAbs_IN, TopAbs_OUT):
                continue
            probe = BRepBuilderAPI_MakeVertex(p).Vertex()
            gap = min(_gap(probe, shell) for shell in shells)
            if gap > tol+1e-6:
                return dict(vertex_on=direction.removesuffix("_only"), vertex_local_mm=xyz,
                            other_local_mm=point, relation="inside" if state == TopAbs_IN else "outside",
                            gap_mm=gap)
    return None


def _pattern(head, tol):
    _registration(head, tol)
    a, b = head.cups
    for cup in head.cups:
        if math.dist(apply(cup.cup_world_mm, cup.lip_local_mm),
                     apply(head.contact.held_world_mm, cup.product_local_mm)) > tol:
            raise ValueError("saved cup does not register to the contact point")
    pitch = math.dist(a.product_local_mm, b.product_local_mm)
    if pitch <= tol or math.dist(a.normal_local, b.normal_local) > 1e-8:
        raise ValueError("require two distinct coplanar contact points")
    x = [(v-u)/pitch for u, v in zip(a.product_local_mm, b.product_local_mm, strict=True)]
    y = a.normal_local
    if abs(_dot(x, y)) > 1e-9:
        raise ValueError("inclined cup pair")
    mid = [(u+v)/2 for u, v in zip(a.product_local_mm, b.product_local_mm, strict=True)]
    frame = [[*r, -_dot(r, mid)] for r in (x, y, _cross(x, y))]+[[0., 0., 0., 1.]]
    return pitch, frame


def _pair(pitch):
    return [(-pitch/2, 0.), (pitch/2, 0.)]


def _lip_centers(head, frame):
    """Project the saved lip centres onto the contact plane in the head's pattern frame."""
    local = matmul(frame, invert_rigid(head.contact.held_world_mm))
    return [apply(local, apply(c.cup_world_mm, c.lip_local_mm))[::2] for c in head.cups]


def _support(shape, options, q):
    return _disks(shape, [_pair(p) for p in options], q)


def _disks(shape, pairs, q):
    """A closed disk wholly inside one outward planar face, including all inner wires."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.TopAbs import TopAbs_WIRE
    from OCP.gp import gp_Pnt

    planes = [(f, list(_items(f, TopAbs_WIRE, "Wire"))) for f in _planes(shape, 1, 0.)]
    if not planes or _bounds(shape)[1][1] > 1e-5:
        raise ValueError("require exposed, outermost planar contact surface")
    result = []
    for pair in pairs:
        disks = []
        for x, z in pair:
            point = BRepBuilderAPI_MakeVertex(gp_Pnt(x, 0., z)).Vertex()
            hits = [w for f, w in planes if _gap(point, f) < 1e-6]
            edge = min((_gap(point, w) for w in hits[0]), default=0.) if len(hits) == 1 else 0.
            margin = edge-q.radius_mm-q.radial_reserve_mm
            disks.append(dict(x_mm=x, edge_distance_mm=edge, margin_mm=margin, supported=margin > 1e-6))
        result.append(disks)
    return result


def _ring(shape, pitch, radius, *, centers=None):
    """First contact from the free side. The angular origin is the direction to cup two."""
    from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from OCP.gp import gp_Dir, gp_Lin, gp_Pnt

    intersector = IntCurvesFace_ShapeIntersector()
    intersector.Load(shape, 1e-7)
    depth = 2.-_bounds(shape)[0][1]
    rings = []
    for cx, cz in centers or _pair(pitch):
        gaps = []
        for i in range(72):
            angle = i*math.tau/72
            point = gp_Pnt(cx+radius*math.cos(angle), 1., cz+radius*math.sin(angle))
            intersector.Perform(gp_Lin(point, gp_Dir(0., -1., 0.)), 0., depth)
            if not intersector.IsDone():
                raise ValueError("cup ray check did not converge")
            hits = [intersector.WParameter(j+1)-1 for j in range(intersector.NbPnt())]
            gaps.append(min(hits) if hits else None)
        rings.append(dict(gaps_mm=gaps, missed=gaps.count(None),
                          max_gap_mm=max((v for v in gaps if v is not None), default=None)))
    return rings


def check_surface(q, solids, *, seat=None, alternate=None, regrip=None, second_shift=0.):
    source, target = q.source, q.destination
    tol = q.tolerance_mm
    angle, _ = _station_pair(source, target, tol)
    p, frame = _pattern(source, tol)
    other_pitch, other_frame = _pattern(target, tol)
    if abs(p-other_pitch) > tol:
        raise ValueError("different registered cup pitches")
    moved = translate(*q.travel_world_mm)
    start = matmul(moved, source.contact.target_world_mm)
    end = target.contact.target_world_mm
    if math.dist(_rotate(start, source.cups[0].normal_local), _rotate(end, target.cups[0].normal_local)) > 1e-7:
        raise ValueError("station normals disagree")
    a, b = matmul(start, invert_rigid(frame)), matmul(end, invert_rigid(other_frame))
    if math.dist([row[3] for row in a[:3]], [row[3] for row in b[:3]]) > tol:
        raise ValueError("translation misses destination pattern center")
    sign = 1 if _dot([r[0] for r in a[:3]], [r[0] for r in b[:3]]) > 0 else -1
    if math.dist([r[0] for r in a[:3]], [sign*r[0] for r in b[:3]]) > 1e-7:
        raise ValueError("translation misses destination pitch direction")
    witnesses = {}
    dest = {r.name: r for r in (target.contact, *target.witnesses)}
    for ref in (source.contact, *source.witnesses):
        relative = matmul(invert_rigid(dest[ref.name].target_world_mm), matmul(moved, ref.target_world_mm))
        witnesses[ref.name] = dict(target_from_delivered_mm=relative,
            difference=_difference(solids[ref.name], relative, tol),
            native_sha256=ref.sha256, sha256=q.products[ref.name].sha256, configuration=ref.configuration)
    issues = []
    if angle > 1e-5:
        issues.append("registered_rotation")
    if any(v["difference"] for v in witnesses.values()):
        issues.append("translation_changes_product_geometry")
    if any(abs(v) > tol for h in (source, target) for c in h.cups for v in c.sampled_gaps_mm):
        issues.append("recorded_lip_gap")
    cap = solids[source.contact.name]
    options = [p, *q.pitch_trials_mm]
    left, right = (_mounted(cap, f[:3]) for f in (frame, other_frame))
    lips = [_lip_centers(source, frame), _lip_centers(target, other_frame)]
    supports = []
    for shape, centers, registered in zip((left, right), lips, (p, other_pitch), strict=True):
        # The original row also feeds common-pitch replacement studies. Keep
        # the limiting edge at both the common pattern and the installed lips.
        actual, nominal, *rows = _disks(shape, [centers, _pair(registered), *map(_pair, options)], q)
        rows[0] = [min(pair, key=lambda d: d["edge_distance_mm"])
                   for pair in zip(actual, nominal, rows[0], strict=True)]
        supports.append(rows)
    source_span = min(p, math.dist(*lips[0]))
    target_span = min(other_pitch, math.dist(*lips[1]))
    trials = []
    for index, (pitch, first, second) in enumerate(zip(options, *supports, strict=True)):
        span = pitch if index else min(source_span, target_span)
        web = pitch-max(source.bore_mm, target.bore_mm)
        if not index:
            web = min(web, source_span-source.bore_mm, target_span-target.bore_mm)
        clear = (all(d["supported"] for d in first+second) and web >= q.min_web_mm
                 and span > 2*(q.radius_mm+q.radial_reserve_mm))
        trials.append(dict(pitch_mm=pitch, each_shift_mm=(pitch-p)/2, web_mm=web, source=first,
                           destination=second, geometry_candidate=clear))
    if not trials[0]["geometry_candidate"]:
        issues.append("original_footprint_or_web")
    best = min((i for i, row in enumerate(trials) if row["geometry_candidate"]),
               key=lambda i: abs(trials[i]["each_shift_mm"]), default=None)
    for i in {0, best}-{None}:
        row = trials[i]
        row["source_ring"] = _ring(left, row["pitch_mm"], q.sampled_radius_mm, centers=None if i else lips[0])
        row["destination_ring"] = _ring(right, row["pitch_mm"], q.sampled_radius_mm, centers=None if i else lips[1])
        if any(r["missed"] or r["max_gap_mm"] > tol for r in row["source_ring"]+row["destination_ring"]):
            issues.append("sampled_lip_gap" if i == 0 else "trial_ring_conflict")
            row["geometry_candidate"] = False
            if i == best:
                best = None
    plate = None
    if q.seat_trial and best:
        from .cup_seat_trial import change_pitch
        plate = change_pitch(q, seat, trials[best]["pitch_mm"])
    extra = {}
    if q.vacuum:
        from .pickup_vacuum import review_vacuum
        study = review_vacuum(q, solids, frame, trials, alternate=alternate)
        extra["vacuum"] = study
        issues.extend(study["issues"])
        if q.redesign:
            from .cup_redesign import review_replacements
            extra["redesign"] = review_replacements(q, seat, trials, study, left, right, regrip=regrip,
                                                     second_shift=second_shift)
    return dict(**extra, status="hold", issues=issues, basis=q.basis, travel_world_mm=q.travel_world_mm, seat_trial=plate,
                rotation_deg=angle, reversed_order=sign < 0, components=witnesses,
                source_frame=frame, destination_frame=other_frame, radius_mm=q.radius_mm,
                sampled_radius_mm=q.sampled_radius_mm, radial_reserve_mm=q.radial_reserve_mm,
                trials=trials, closest_candidate_index=best, geometry_equivalence_verified=False,
                plate_verified=False, seal_verified=False, motion_authorized=False, production_release=False)
