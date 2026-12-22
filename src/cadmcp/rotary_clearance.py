"""Continuous uniaxial rotation of rectangular envelopes in a shared frame (mm)."""
from __future__ import annotations

import math
from itertools import product
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .drawing_scope import spec_digest

_Number = Annotated[float, Field(ge=-1e6, le=1e6)]
_Box = Annotated[list[_Number], Field(min_length=6, max_length=6)]
_Name = Annotated[str, Field(pattern=r"^\S(.*\S)?$")]
_Axis = Literal["X", "Y", "Z"]
_EPS = 1e-8


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")


class Shift(_Record):
    stationary: _Name
    basis: _Name
    axis: _Axis
    step_mm: _Number
    steps: int = Field(ge=1, le=2000)


class MirroredMate(_Record):
    """One opposing envelope driven at the negative of the first angle."""
    name: _Name
    basis: _Name
    normal: _Axis
    origin_mm: list[_Number] = Field(min_length=3, max_length=3)
    box_mm: _Box


class LiftAccess(_Record):
    """Open from zero, park, lift parallel to the hinge and pull through a plane."""
    basis: _Name
    payload: _Name = Field(description="stationary 中待取出的满载总包络，含把持、偏差与突出物")
    supports: list[_Name] = Field(min_length=1, max_length=32, description="起始贴合且抬升后脱离的支承")
    lift_mm: _Number = Field(description="沿回转轴的有符号直提距离")
    pull_axis: _Axis
    side_step_mm: _Number = Field(default=0., description="抬升后、直退前沿余下世界轴的有符号横移量，零表示省略")
    exit_plane_mm: _Number = Field(description="沿抽出轴的世界坐标，位于载荷外侧")
    overrun_mm: float = Field(gt=0., le=1e6, description="载荷最后一面越过该平面的余程")
    stop_error_deg: float = Field(ge=0., lt=180., description="停门角度双向误差")
    closed_seats: dict[_Name, list[_Name]] = Field(default_factory=dict,
        description="门件到闭门贴合件。仅单独列出零度贴合且随即脱离的条件，不免除实体复核")


class RotarySweep(_Record):
    basis: _Name
    axis: _Axis
    origin_mm: list[_Number] = Field(min_length=3, max_length=3)
    start_deg: float = Field(ge=-360, le=360)
    end_deg: float = Field(ge=-360, le=360)
    clearance_mm: float = Field(ge=1e-6, le=1e6)
    moving: dict[_Name, _Box] = Field(min_length=1)
    stationary: dict[_Name, _Box] = Field(default_factory=dict)
    relocation: Shift | None = None
    mirrored_mate: MirroredMate | None = None
    access: LiftAccess | None = None


def _local(req, box):
    axis = "XYZ".index(req.axis)
    return [box[2*i+j] - req.origin_mm[i] for i in ((axis+1) % 3, (axis+2) % 3, axis) for j in (0, 1)]


def _vertices(box):
    return list(product(box[:2], box[2:4]))


def _events(a, b, radius, low, high):
    """Partition at vertex/face and vertex/corner thresholds and all extrema.

    Each vertex follows a circle in the other rectangle's frame. Its distance
    to a face depends on one sinusoid. Squared corner distance is sinusoidal
    too. Both directions are necessary for the separating axes.
    """
    angles = {low, high}

    def add(t):
        t = low + (t-low) % math.tau
        if low < t < high:
            angles.add(t)

    def roots(x, y, levels):
        r = math.hypot(x, y)
        if not r:
            return
        phase = math.atan2(y, x)
        add(phase)
        add(phase+math.pi)
        for h in levels:
            if abs(h) <= r:
                delta = math.atan2(math.sqrt((r-h)*(r+h)), h)
                add(phase-delta)
                add(phase+delta)

    for src, dst, sign in ((a, b, 1), (b, a, -1)):
        for x, y in _vertices(src):
            for i, (c, s) in enumerate(((x, -sign*y), (y, sign*x))):
                start, end = dst[2*i:2*i+2]
                roots(c, s, (start, end, start-radius, end+radius))
            if sign < 0:
                continue
            for u, v in _vertices(dst):
                # Half-angle form avoids losing a narrow clearance window
                # when both radii are large compared with the required gap.
                r, s = math.hypot(x, y), math.hypot(u, v)
                if not r or not s:
                    continue
                center = math.atan2(x*v-y*u, x*u+y*v)
                add(center)
                add(center+math.pi)
                near, far = abs(r-s), r+s
                if near <= radius <= far:
                    delta = 2*math.atan2(math.sqrt((radius-near)*(radius+near)),
                                         math.sqrt((far-radius)*(far+radius)))
                    add(center-delta)
                    add(center+delta)
    return sorted(angles)


def _planar(vertices, box, c, s):
    points = [(c*x-s*y, s*x+c*y) for x, y in vertices]
    xs, ys = zip(*points)
    left, right, bottom, top = box[:4]
    separation = max(left-max(xs), min(xs)-right, bottom-max(ys), min(ys)-top)
    gap = min(math.hypot(max(left-x, x-right, 0.), max(bottom-y, y-top, 0.)) for x, y in points)
    return separation, gap


def _intervals(events, values, index, threshold):
    # Breakpoints and open cells alternate. Preserve isolated contact angles.
    spans = []
    for i, value in enumerate(values):
        if value[index] <= threshold + (0 if i % 2 else _EPS):
            lo, hi = events[i//2], events[(i+1)//2]
            if spans and lo == spans[-1][1]:
                spans[-1][1] = hi
            else:
                spans.append([lo, hi])
    return spans


def _sweep(req, moving, stationary, *, distance_factor=1):
    a, b = _local(req, moving), _local(req, stationary)
    va, vb = _vertices(a), _vertices(b)
    axial = max(a[4]-b[5], b[4]-a[5])
    clearance = req.clearance_mm
    dz = max(axial, 0.)
    threshold = clearance / distance_factor
    radius = math.sqrt(max(0., (threshold-dz)*(threshold+dz)))
    start, end = map(math.radians, (req.start_deg, req.end_deg))
    events = _events(a, b, radius, min(start, end), max(start, end))
    if start > end:
        events.reverse()

    def sample(t):
        c, s = math.cos(t), math.sin(t)
        p, g = _planar(va, b, c, s)
        q, h = _planar(vb, a, c, -s)
        # SAT decides contact. Once separated, the closest planar pair has
        # an endpoint on at least one of the two rectangles.
        gap = math.hypot(dz, min(g, h) if max(p, q) > 0 else 0.)
        return gap*distance_factor, max(p, q, axial), degrees(t)

    def degrees(t):
        return req.start_deg if t == start else req.end_deg if t == end else math.degrees(t)

    def cells(events):
        points = [start]
        for x, y in zip(events, events[1:]):
            points.extend(((x+y)/2, y))
        return [sample(t) for t in points]

    values = cells(events)
    gap, _, angle = min(values, key=lambda v: (v[0], v[1]))
    witnesses = []
    for i, (d, _, t) in enumerate(values):
        if d <= gap + _EPS and (not i or values[i-1][0] > gap + _EPS):
            witnesses.append(t)
    contact = []
    if gap <= _EPS:
        # A clearance root very near a tangent is not itself a contact root.
        cuts = _events(a, b, 0., min(start, end), max(start, end))
        if start > end:
            cuts.reverse()
        contact = [[degrees(x), degrees(y)] for x, y in _intervals(cuts, cells(cuts), 1, 0.)]
    short = [[degrees(x), degrees(y)] for x, y in _intervals(events, values, 0, clearance)]
    return dict(min_gap_mm=gap, check_deg=angle, minimum_witnesses_deg=witnesses,
                start_gap_mm=values[0][0], end_gap_mm=values[-1][0],
                contact_deg=contact, clearance_review_deg=short, overlap=any(v[1] < -_EPS for v in values),
                passed=not short)


def _mirrored(req):
    mate = req.mirrored_mate
    if (len(req.moving) != 1 or req.stationary or req.relocation or mate.name in req.moving
            or mate.normal == req.axis):
        raise ValueError("expected one isolated opposed pair with a transverse mirror normal")
    name, box = next(iter(req.moving.items()))
    normal, axis = "XYZ".index(mate.normal), "XYZ".index(req.axis)
    if req.origin_mm[normal] == mate.origin_mm[normal]:
        raise ValueError("expected two distinct mirrored axes")
    mid = (req.origin_mm[normal]+mate.origin_mm[normal])/2
    transverse = 3 - normal - axis
    if abs(req.origin_mm[transverse]-mate.origin_mm[transverse]) > _EPS:
        raise ValueError("axes not mirrored")
    expected = box.copy()
    i = 2*normal
    expected[i:i+2] = [2*mid-box[i+1], 2*mid-box[i]]
    if any(abs(x-y) > _EPS for x, y in zip(expected, mate.box_mm)):
        raise ValueError("opposing envelope is not an exact reflection")
    # The shortest connector is normal to the symmetry plane. The reflected
    # bodies intersect iff one intersects that plane. Span the whole swept disk.
    radius = max(math.hypot(x, y) for x, y in _vertices(_local(req, box))) + 1
    center = req.origin_mm[transverse]
    plane = box.copy()
    plane[i:i+2] = [mid, mid]
    plane[2*transverse:2*transverse+2] = [center-radius, center+radius]
    return dict(moving=name, opposing=mate.name, mirror_plane_mm=mid,
                **_sweep(req, box, plane, distance_factor=2))


def _trial(req):
    move = req.relocation
    index = 2*"XYZ".index(move.axis)
    target = req.stationary[move.stationary]
    others = {k: b for k, b in req.stationary.items() if k != move.stationary}
    rejected = {}
    for step in range(move.steps+1):
        box = target.copy()
        shift = step*move.step_mm
        for i in (index, index+1):
            box[i] += shift
        if max(map(abs, box)) > 1e6:
            raise ValueError("relocation outside coordinate range")
        blocked = next((name for name, b in others.items() if math.hypot(*(
            max(0., box[i]-b[i+1], b[i]-box[i+1]) for i in (0, 2, 4))) <= req.clearance_mm+_EPS), None)
        if blocked is None:
            checks = {k: _sweep(req, b, box) for k, b in req.moving.items()}
            blocked = next((k for k, check in checks.items() if not check["passed"]), None)
            if blocked is None:
                return dict(rejected=rejected, trial=dict(steps=step, shift_mm=shift, box_mm=box,
                            checks=checks, requires_native_recheck=True))
        rejected[blocked] = rejected.get(blocked, 0)+1
    return dict(rejected=rejected, trial=None)


def plan_rotary_clearance(request: RotarySweep | dict) -> dict:
    req = RotarySweep.model_validate(request)
    if not 0 < abs(req.end_deg-req.start_deg) <= 360:
        raise ValueError("expected a nonzero stroke of at most one revolution")
    if req.moving.keys() & req.stationary.keys():
        raise ValueError("moving and stationary identities overlap")
    if not req.stationary and not req.mirrored_mate:
        raise ValueError("provide stationary obstacles or a mirrored mate")
    for box in [*req.moving.values(), *req.stationary.values()]:
        if any(box[i+1]-box[i] < 1e-6 for i in (0, 2, 4)):
            raise ValueError("expected ordered box extents")
    count = len(req.moving)*len(req.stationary)
    if req.access:
        if req.start_deg != 0 or req.mirrored_mate or req.relocation:
            raise ValueError("access requires one opening from zero without concurrent relocation")
        count += (3 if req.access.side_step_mm else 2)*(len(req.moving)+len(req.stationary)-1)
    move = req.relocation
    if move:
        if move.stationary not in req.stationary or abs(move.step_mm) < 1e-6:
            raise ValueError("expected one fixed target and nonzero signed step")
        count += (move.steps+1)*len(req.moving)
    if count > 4000 or (move and move.steps*len(req.stationary) > 100_000):
        raise ValueError("too many pairs for one sweep")
    pairs = [dict(moving=i, stationary=j, **_sweep(req, a, b))
             for i, a in req.moving.items() for j, b in req.stationary.items()]
    if req.mirrored_mate:
        pairs.append(_mirrored(req))
    result = None
    if move:
        unaffected = [p for p in pairs if p["stationary"] != move.stationary and not p["passed"]]
        result = dict(trial=None, unaffected_conflicts=unaffected) if unaffected else _trial(req)
    payload = req.model_dump(mode="json")
    if req.access is None:
        payload.pop("access")
    report = dict(request_sha256=spec_digest(payload),
                  method="rotating_rectangular_prisms", production_release=False,
                  passed=all(p["passed"] for p in pairs), pairs=pairs, relocation=result)
    if req.access:
        from .lift_access import review_access

        access = review_access(req, pairs, _sweep)
        report.update(access=access, passed=report["passed"] and bool(access["command_windows_deg"]))
    return report
