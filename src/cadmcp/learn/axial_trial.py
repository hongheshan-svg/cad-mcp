"""Move one selected STEP solid inside a complete native occurrence inventory."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from ..drawing_delivery import Digest, Label
from ..guide_screw_check import RouteExport
from ..ir.assembly_resolve import apply, invert_rigid, matmul, rotate_xyz, translate
from ..ir.common import Strict
from ..locknut_access import GaugeSize
from .layout_neighbors import PairChecks, body_inventory
from .occurrences import installed_occurrences
from .step_pair import ConflictingZero, _bounds, _common, _cross, _mounted
from .translation import _gap

Number = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e7, le=1e7)]
Positive = Annotated[float, Field(strict=True, allow_inf_nan=False, gt=0, le=1e7)]
Vector = tuple[Number, Number, Number]
_BIND = .001


class SpaceRing(Strict):
    """Virtual volume around the moving body, centered on its axial span."""
    offset_mm: Number
    length_mm: Positive
    bore_mm: Positive
    outside_mm: list[Positive] = Field(min_length=1, max_length=8)
    reserve_mm: Positive
    part_no: Label
    material: Label
    readback: RouteExport | None = None
    withdrawals_mm: list[Number] = Field(default_factory=list, max_length=2)

    @model_validator(mode="after")
    def distinct_sides(self):
        if (0 in self.withdrawals_mm or
                len({d > 0 for d in self.withdrawals_mm}) != len(self.withdrawals_mm)):
            raise ValueError("use one nonzero withdrawal per side")
        return self


class ForkAccess(GaugeSize):
    offset_mm: Number
    swing_deg: float = Field(strict=True, allow_inf_nan=False, gt=0, le=90)
    outside_margin_mm: Positive | None = None
    cover_flats_only: bool = Field(default=False, strict=True)
    alternate_leads_mm: list[Number | None] = Field(default_factory=list, max_length=2)


class AxialTrial(Strict):
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    instance: Label
    body_bounds_mm: tuple[Number, Number, Number, Number, Number, Number]
    origin_mm: Vector
    axis: Vector
    offsets_mm: list[Number] = Field(min_length=1, max_length=16)
    signed_lead_mm: Number | None = None
    screen_distance_mm: float = Field(strict=True, allow_inf_nan=False, ge=0, le=1e7)
    exports: list[RouteExport] = Field(min_length=1, max_length=32)
    ring: SpaceRing | None = None
    fork: ForkAccess | None = None

    @model_validator(mode="after")
    def validate_axis(self):
        if abs(math.hypot(*self.axis)-1) > 1e-9:
            raise ValueError("expected a unit assembly axis")
        if any(a >= b for a, b in zip(self.body_bounds_mm[:3], self.body_bounds_mm[3:])):
            raise ValueError("invalid selected body bounds")
        if len(set([0., *self.offsets_mm])) != 1+len(self.offsets_mm):
            raise ValueError("supply distinct nonzero offsets from the saved pose")
        if self.signed_lead_mm is not None and abs(self.signed_lead_mm) < 1e-4:
            raise ValueError("expected nonzero signed lead")
        if self.fork and self.fork.offset_mm not in (0., *self.offsets_mm):
            raise ValueError("fork offset must be a tested pose")
        if self.fork and self.ring and self.fork.part_no == self.ring.part_no:
            raise ValueError("assign distinct part numbers to the two trial shapes")
        if self.fork and self.fork.alternate_leads_mm:
            leads = [self.signed_lead_mm, *self.fork.alternate_leads_mm]
            if (not self.fork.offset_mm or len(set(leads)) != len(leads)
                    or any(v is not None and abs(v) < 1e-4 for v in leads)):
                raise ValueError("compare distinct nonzero leads or pure translation at a nonzero offset")
        return self


def _frame(q):
    """Assembly to a right-handed frame with local Z along the requested line."""
    z = [x/math.hypot(*q.axis) for x in q.axis]
    i = min(range(3), key=lambda k: abs(z[k]))
    u = _cross([float(j == i) for j in range(3)], z)
    x = [v/math.hypot(*u) for v in u]
    return matmul([x+[0.], _cross(z, x)+[0.], z+[0.], [0., 0., 0., 1.]],
                  translate(*(-v for v in q.origin_mm)))


def _envelope(local, offsets):
    # 24 evenly spaced supporting directions. Every point projects at least
    # r*cos(pi/24) on its nearest direction, including unsampled arc extrema.
    low, high = _bounds(local)
    extent = 0.
    for i in range(6):
        a, b = _bounds(_mounted(local, rotate_xyz(0, 0, i*15)[:3], copy=False))
        extent = max(extent, -a[0], -a[1], b[0], b[1])
    radius = extent/math.cos(math.pi/24)
    if not all(math.isfinite(n) for n in (radius, low[2], high[2])) or radius <= 0:
        raise ValueError("invalid radial extent")
    return radius, low[2]+min(offsets), high[2]+max(offsets)


def _lower_bound(box, frame, envelope):
    # An oriented box is contained in the local AABB. Test that larger box
    # against the complete cylinder, even for trials without thread rotation.
    center = apply(frame, tuple((a+b)*.5 for a, b in zip(box[:3], box[3:])))
    half = [(b-a)*.5 for a, b in zip(box[:3], box[3:])]
    dx, dy, dz = [sum(abs(v)*r for v, r in zip(row[:3], half)) for row in frame[:3]]
    x, y, z = center
    radius, lo, hi = envelope
    radial = math.hypot(max(0., abs(x)-dx), max(0., abs(y)-dy))
    gap = math.hypot(max(0., radial-radius), max(0., lo-z-dz, z-dz-hi))
    return max(0., gap-_BIND)


def _unique(boxes, selected):
    indices = [i for i, b in enumerate(boxes) if math.dist(b, selected) <= _BIND]
    if len(indices) != 1:
        raise ValueError("missing or ambiguous moving body at selected bounds")
    return indices[0]


def _box(shape):
    a, b = _bounds(shape)
    return [*a, *b]


def _sample(a, b):
    try:
        gap = _gap(a, b)
        volume = _common(a, b)
    except ConflictingZero as exc:
        return dict(status="conflicting_zero", witness=exc.witness)
    except (RuntimeError, ValueError, ArithmeticError) as exc:
        return dict(status="unresolved", reason=str(exc))
    if not math.isfinite(volume) or (volume > 0 and gap > 1e-6):
        return dict(status="unresolved", reason="inconsistent volume and distance")
    status = "overlap" if volume else "near_zero" if gap <= 1e-6 else "separated"
    return dict(status=status, distance_mm=gap, overlap_mm3=volume)


def axial_trial(q, snapshot, load):
    root, occurrences = installed_occurrences(q, snapshot)
    if snapshot.get("file", root) != root:
        raise ValueError("wrong snapshot root")
    scene = body_inventory(snapshot, occurrences, {k: k for k in occurrences})
    definitions, _, bodies, bounds = scene
    checks = PairChecks(q.exports, load)
    key = q.instance
    if key not in definitions or definitions[key][:2] not in checks.refs:
        raise ValueError("require matching export of selected part")
    if not checks.refs.keys() <= {d[:2] for d in definitions.values()}:
        raise ValueError("unmatched export")
    if any(d[2] > 64 for d in definitions.values() if d[:2] in checks.refs):
        raise ValueError("split complex parts at 64 solids")
    moving = checks.placed(scene, key)
    saved = _unique(bounds[key], q.body_bounds_mm)
    boxes = [_box(obj) for obj in moving]
    chosen = _unique(boxes, bounds[key][saved])
    if _unique(bounds[key], boxes[chosen]) != saved or _unique(boxes, q.body_bounds_mm) != chosen:
        raise ValueError("inconsistent body correspondence")
    frame = _frame(q)
    offsets = [0., *q.offsets_mm]
    local = _mounted(moving[chosen], frame[:3])
    envelope = _envelope(local, offsets)
    poses, trials = [], []

    def placement(d, lead):
        angle = 360*d/lead if lead is not None else 0.
        transform = matmul(translate(0, 0, d), rotate_xyz(0, 0, math.remainder(angle, 360)))
        matrix = matmul(invert_rigid(frame), matmul(transform, frame))
        return angle, matrix

    for d in offsets:
        angle, matrix = placement(d, q.signed_lead_mm)
        poses.append(dict(offset_mm=d, rotation_deg=angle, transform_mm=matrix))
        trials.append(_mounted(moving[chosen], matrix[:3]) if d else moving[chosen])

    rows, missing, far, obstacles = [], [], [], []
    placements = {key: moving}
    for role in sorted(bounds):
        selected = [box for i, box in enumerate(bounds[role]) if role != key or i != saved]
        gaps = [_lower_bound(box, frame, envelope) for box in selected]
        if not gaps or min(gaps) > q.screen_distance_mm:
            far.extend(gaps)
            continue
        digest, cfg, _ = definitions[role]
        export = checks.refs.get((digest, cfg))
        if export is None:
            missing.append(dict(instance=role, native_sha256=digest, configuration=cfg,
                                body_count=len(selected), lower_bound_mm=min(gaps)))
            continue
        # Check the entire instance once it enters the screen. Do not infer
        # stationary solid identity from the order of the native bounds.
        solids = moving if role == key else checks.placed(scene, role)
        if q.fork or (q.ring and q.ring.withdrawals_mm):
            placements[role] = solids
        tests = len(trials)+(len(q.ring.outside_mm) if q.ring else 0)
        if (len(rows)+len(selected))*tests > 256:
            raise ValueError("split the trial at 256 solid comparisons")
        for j, other in enumerate(solids):
            if role == key and j == chosen:
                continue
            box = _box(other)
            if q.ring:
                obstacles.append(other)
            samples = [_sample(obj, other) for obj in trials]
            rows.append(dict(instance=role, step_index=j+1, step_sha256=export.sha256, bounds_mm=box,
                             lower_bound_mm=_lower_bound(box, frame, envelope), samples=samples))
    incomplete = bool(missing) or any(s["status"] in ("conflicting_zero", "unresolved")
                                      for row in rows for s in row["samples"])
    extra = {}
    if q.ring:
        from .space_ring import screen_ring
        extra["ring"] = screen_ring(q, frame, local, envelope[0], offsets, trials, obstacles,
                                    missing, min(far, default=None), load, _sample)
    if q.fork or (q.ring and q.ring.withdrawals_mm):
        from .installed_access import AccessScene, compare_forks, ring_access
        access = AccessScene(scene, checks, placements, key, chosen, frame)
        if q.ring and q.ring.withdrawals_mm:
            ring = extra["ring"]
            ring["paths"] = ring_access(access, q.ring, ring, trials[offsets.index(q.ring.offset_mm)], _sample)
            incomplete |= any(row["incomplete"] for row in ring["paths"])
        if q.fork:
            index = offsets.index(q.fork.offset_mm)
            cases = [(q.signed_lead_mm, poses[index]["rotation_deg"], trials[index])]
            for lead in q.fork.alternate_leads_mm:
                angle, matrix = placement(q.fork.offset_mm, lead)
                cases.append((lead, angle, _mounted(moving[chosen], matrix[:3])))
            fork = compare_forks(access, q.fork, cases, load)
            extra["fork"] = fork
            incomplete |= fork["incomplete"]
    return dict(**extra, structure_sha256=q.structure_sha256, assembly_sha256=q.assembly_sha256,
                configuration=q.configuration, instance=key, step_index=chosen+1, bounds_mm=boxes[chosen],
                step_sha256=checks.refs[definitions[key][:2]].sha256, axis=q.axis, origin_mm=q.origin_mm,
                signed_lead_mm=q.signed_lead_mm, screen_distance_mm=q.screen_distance_mm,
                swept_radius_upper_mm=envelope[0], swept_axial_range_mm=list(envelope[1:]),
                parts=len(bounds), bodies=len(bodies), outside_bodies=len(far),
                outside_lower_bound_mm=min(far, default=None), exports_loaded=len(checks.solids),
                poses=poses, neighbors=rows, missing_exports=missing, incomplete=incomplete,
                scope="one_body_static_trials_with_cylindrical_screen",
                kinematics_verified=False, thread_verified=False, assembly_features_verified=False,
                clearance_verified=False, motion_authorized=False, production_release=False)
