"""Mounted STEP geometry for a pitch-only screening of a two-cheek clamp."""
from itertools import combinations
import math

from ..pivot_sweep import swept_box, transform
from ..trunnion import bolt_windows, bound_turn
from .arc_slot import _body
from .locator_walls import _items
from .paired_span import _distance_bound
from .scene_extension import _bind, _register
from .step_access import _cylinder
from .step_change import _cut_solids
from .step_pair import _bounds, _common, _mounted
from .translation import _distance
from .trunnion_slots import measure_trunnion_slots

_EPS = 1e-5


def _fit(q, parts, boxes):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    x, z = q.tube_xz_mm
    r = q.tube_od_mm/2
    for name in (q.tube, q.block):
        for face in _items(parts[name], TopAbs_FACE, "Face"):
            surface = BRepAdaptor_Surface(face)
            if surface.GetType() != GeomAbs_Cylinder:
                continue
            c = surface.Cylinder()
            axis = c.Axis().Direction()
            pt = c.Location()
            if ((face.Orientation() == TopAbs_REVERSED) == (name == q.block)
                    and math.hypot(axis.X(), axis.Z()) < 1e-9
                    and math.dist((pt.X(), pt.Z(), c.Radius()), (x, z, r)) < _EPS):
                break
        else:
            raise ValueError(f"missing registered coaxial cylinder on {name}")
    lo, hi = boxes[q.block]
    a, b = boxes[q.tube]
    if min(hi[1], b[1]) <= max(lo[1], a[1]):
        raise ValueError("tube outside clamp")
    tool = _cylinder((x, 0., z), (0., 1., 0.), r, min(a[1], lo[1])-1, max(b[1], hi[1])+1)
    if _cut_solids(parts[q.tube], tool) or _common(parts[q.block], tool) > 0:
        raise ValueError("tube or clamp violates nominal envelope")

    rows = []
    for side, group in enumerate(q.tube_stops):
        for name in group:
            travel = boxes[q.block][side][1]-boxes[name][1-side][1]
            direction = 1 if side == 0 else -1
            if travel*direction < -_EPS:
                raise ValueError("stop is not outside the clamp end")
            at = travel+direction*q.probe_mm
            _, volume = _distance(parts[name], parts[q.block], (0., at, 0.))
            if volume <= 0:
                raise ValueError("no overtravel interference for "+name)
            rows.append(dict(member=name, plane_mm=travel, blocked_at_mm=at, overlap_mm3=volume))
    return dict(end_planes_mm=[max(v["plane_mm"] for v in rows if v["blocked_at_mm"] < 0),
                               min(v["plane_mm"] for v in rows if v["blocked_at_mm"] > 0)],
                witnesses=rows, nominal_radial_gap_mm=0., stroke_verified=False)


def placed(q, raw, attached):
    scene = _bind(raw, _register(q.bounds_mm))
    moving = {name: scene.pop(name) for name in (q.block, q.tube)}
    for name, ref in q.attached.items():
        moving[name] = _mounted(_body(attached[name], "Z")[0], ref.pose[:3], copy=False)
    return scene, moving


def screen(q, raw, attached):
    scene, moving = placed(q, raw, attached)
    boxes = {n: _bounds(v) for n, v in (scene | moving).items()}
    left, right = q.cheeks
    if (boxes[q.block][0][0] < boxes[left][1][0]-_EPS
            or boxes[q.block][1][0] > boxes[right][0][0]+_EPS
            or any(_common(moving[q.block], scene[n]) > 0 for n in q.cheeks)):
        raise ValueError("block outside axial seating planes")
    for a, b in combinations(moving, 2):
        if _distance_bound(boxes[a], boxes[b]) <= _EPS and _common(moving[a], moving[b]) > 0:
            raise ValueError(f"rigid group overlaps at neutral: {a}, {b}")
    slots = measure_trunnion_slots(scene[left], scene[right], moving[q.block], q.pivot_yz_mm, q.pitch_radius_mm)
    bolts = bolt_windows(slots, q.bolt, q.travel_deg)
    tube = _fit(q, moving, boxes)
    pivot = (0., *q.pivot_yz_mm)
    required = q.clearance_mm+q.loss_mm+_EPS
    prefix = list(q.travel_deg)
    pairs, hits = [], []
    calls = 0

    def pair(name, fixed):
        first, second = boxes[name], boxes[fixed]
        cache = {}

        def envelope(a, b):
            forward, _ = swept_box(first, 0, pivot, (a, b))
            inverse, _ = swept_box(second, 0, pivot, (-b, -a))
            return max(_distance_bound(forward, second), _distance_bound(inverse, first))

        def sample(angle):
            nonlocal calls
            if angle not in cache:
                if calls >= q.budget:
                    return None
                calls += 1
                model = _mounted(moving[name], transform(0, pivot, angle), copy=False)
                gap, volume = _distance(model, scene[fixed], (0., 0., 0.))
                if not math.isfinite(gap) or not math.isfinite(volume):
                    raise ValueError("non-finite geometry result")
                item = dict(angle_deg=angle, gap_mm=gap, overlap_mm3=volume)
                cache[angle] = item
                if gap <= required or volume > 0:
                    hits.append(dict(moving=name, fixed=fixed, **item))
            return cache[angle]["gap_mm"]

        radius = min(swept_box(v, 0, pivot, q.travel_deg)[1] for v in (first, second))
        result = bound_turn(q.travel_deg, radius, required, q.angle_resolution_deg, envelope, sample)
        low, high = result["prefix_deg"]
        prefix[:] = [max(prefix[0], low), min(prefix[1], high)]
        pairs.append(dict(moving=name, fixed=fixed, **result, samples=list(cache.values())))

    for name in moving:
        for fixed in scene:
            if name == q.block and fixed in q.cheeks:
                continue  # Rotation about X preserves the verified axial slabs (contact only).
            pair(name, fixed)

    issues = list(bolts["issues"])
    if hits:
        issues.append("pitch_clearance_violation")
    if any("budget" in row["stop"] for row in pairs):
        issues.append("budget")
    if prefix != list(q.travel_deg):
        issues.append("incomplete_pitch_coverage")
    return dict(basis=q.basis, bolt_basis=q.bolt.basis, issues=issues, travel_deg=q.travel_deg,
                pitch_only=True, pair_count=len(pairs), samples=calls, required_mm=required,
                clearance_prefix_deg=prefix if 0. not in prefix else None, witnesses=hits,
                outer_tube=tube, slots=slots, bolts=bolts, pairs=pairs,
                thread_verified=False, strength_verified=False, motion_authorized=False,
                assembly_release=False, production_release=False)
