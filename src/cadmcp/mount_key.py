"""Conservative planar screening of paired hole/axis shifts against near-half-turn fits."""
import math
from typing import Annotated

from pydantic import Field

from .ir.common import Strict
from .mount_search import MountSearch, _assign, _XY, search_mounting_poses

_Error = Annotated[float, Field(strict=True, ge=0, le=1e4)]


class KeyLimits(Strict):
    width_minus_mm: _Error
    width_plus_mm: _Error
    diameter_minus_mm: _Error
    diameter_plus_mm: _Error
    seat_center_error_mm: _Error
    axis_center_error_mm: _Error
    slot_span_plus_mm: _Error
    loose_backing_max_mm: _Error | None = Field(
        None, description="仅用于同径直杆自由浮动。给出固定侧孔最大直径，轴心误差不再重复计入该孔游隙")


class MountKeyPlan(Strict):
    mount: MountSearch
    limit_basis: str = Field(min_length=1, max_length=1024)
    limits: dict[str, KeyLimits]
    move_seats: list[str] = Field(min_length=1, max_length=16)
    shifts_mm: list[_XY] = Field(min_length=1, max_length=64)
    angle_band_deg: float = Field(strict=True, ge=0, le=90)
    forward_reserve_mm: _Error
    reverse_reserve_mm: _Error


def _arc_gap(moving, fixed, band):
    """Minimum distance of two vectors after rotating the first by pi +/- band."""
    relative = (-moving).conjugate()*fixed
    angle = max(0., abs(math.atan2(relative.imag, relative.real))-band)
    return math.hypot(abs(moving)-abs(fixed),
                      2*math.sqrt(abs(moving)*abs(fixed))*math.sin(angle/2))


def _reverse_bound(seats, axes, slack, pivot, band):
    # Subtract the pivot equation to cancel ALL common translation. Each remaining
    # pair may choose its own angle, and the capsule is enlarged to a disk. Thus
    # failure even in this relaxed problem excludes the whole angle interval.
    best = None
    for anchor in axes:
        if (pivot, anchor) not in slack:
            continue
        options = {}
        for seat, point in seats.items():
            if seat == pivot:
                continue
            edges = []
            for axis, target in axes.items():
                if axis == anchor or (seat, axis) not in slack:
                    continue
                gap = _arc_gap(point-seats[pivot], target-axes[anchor], band)
                edges.append(dict(seat=seat, axis=axis,
                                  gap_mm=gap-slack[pivot, anchor]-slack[seat, axis]))
            options[seat] = edges
        levels = sorted({e["gap_mm"] for edges in options.values() for e in edges})
        lo, hi = 0, len(levels)
        while lo < hi:
            mid = (lo+hi)//2
            pairs = _assign({s: [e for e in edges if e["gap_mm"] <= levels[mid]]
                             for s, edges in options.items()})
            if pairs:
                hi = mid
                if best is None or levels[mid] < best["lower_bound_mm"]:
                    best = dict(lower_bound_mm=levels[mid], pivot_axis=anchor, relaxed_pairs=pairs)
            else:
                lo = mid+1
    return best


def plan_mount_key(request):
    req = MountKeyPlan.model_validate(request)
    mount = req.mount
    seats = {s.id: s for s in mount.seats}
    moved = set(req.move_seats)
    if not req.limit_basis.strip() or len(moved) != len(req.move_seats) or not moved <= seats.keys():
        raise ValueError("expected independent limits and unique known moving seats")
    if set(req.limits) != {s.group for s in seats.values()}:
        raise ValueError("provide limits for each seat group")
    search = search_mounting_poses(mount)
    result = dict(basis=mount.basis, limit_basis=req.limit_basis, physical_key_verified=False,
                  production_release=False, trials=[], selected=None, angle_band_deg=req.angle_band_deg)
    if not search["complete"] or len(search["candidates"]) != 1 or search["candidates"][0]["alternate_assignment"]:
        return dict(result, status="reference_unresolved")
    ref, = search["candidates"]
    pairing = {p["seat"]: p["axis"] for p in ref["pairs"]}
    axes = {a.id: a for a in mount.axes if a.id in pairing.values()}
    theta = math.radians(ref["angle_deg"])
    rot = complex(math.cos(theta), math.sin(theta))
    origin = complex(*ref["translation_mm"])
    local = {k: (complex(*a.xy_mm)-origin)*rot.conjugate() for k, a in axes.items()}
    eps = mount.epsilon_mm
    forward, slack = {}, {}
    for key, seat in seats.items():
        lim = req.limits[seat.group]
        axis = axes[pairing[key]]
        if lim.width_minus_mm >= seat.width_mm or lim.diameter_minus_mm >= axis.diameter_mm:
            raise ValueError("nonpositive lower size limit")
        # A disk inside even a shortened slot gives a sufficient forward-fit test.
        envelope = axis.diameter_mm+lim.diameter_plus_mm
        if lim.loose_backing_max_mm is not None:
            if lim.loose_backing_max_mm < envelope:
                raise ValueError("loose backing maximum smaller than maximum shaft")
            # Same pin on both sides: (seat-D)/2 - (backing-D)/2 cancels D.
            envelope = lim.loose_backing_max_mm
        forward[key] = ((seat.width_mm-lim.width_minus_mm-envelope)/2
                        - lim.seat_center_error_mm-lim.axis_center_error_mm
                        - abs(complex(*seat.xy_mm)-local[axis.id]))
        span = (math.hypot(*seat.slot_vector_mm)+lim.slot_span_plus_mm) if seat.slot_vector_mm else 0.
        # Physical cross-pairing ignores labels, including pin vs bolt.
        for k, a in axes.items():
            other = req.limits[a.group]
            clearance = (seat.width_mm+lim.width_plus_mm-a.diameter_mm+other.diameter_minus_mm)/2
            if clearance >= -eps:
                play = 0. if other.loose_backing_max_mm is None else (
                    other.loose_backing_max_mm-a.diameter_mm+other.diameter_minus_mm)/2
                slack[key, k] = max(0., clearance)+play+span/2+lim.seat_center_error_mm+other.axis_center_error_mm
    result.update(reference=ref, forward_by_seat_mm=forward, forward_min_mm=min(forward.values()))
    for delta in req.shifts_mm:
        d = complex(*delta)
        points = {k: complex(*s.xy_mm)+(d if k in moved else 0) for k, s in seats.items()}
        targets = {a: local[a]+(d if s in moved else 0) for s, a in pairing.items()}
        reverse = _reverse_bound(points, targets, slack, mount.datums[0], math.radians(req.angle_band_deg))
        reasons = []
        if min(forward.values()) <= req.forward_reserve_mm+eps:
            reasons.append("forward_margin_unproven")
        if reverse is None or reverse["lower_bound_mm"] <= req.reverse_reserve_mm+eps:
            reasons.append("reverse_not_excluded")
        for k, seat in seats.items():
            for j, other in seats.items():
                if j >= k:
                    continue
                radii = sum((s.width_mm+req.limits[s.group].width_plus_mm+
                             (math.hypot(*s.slot_vector_mm)+req.limits[s.group].slot_span_plus_mm
                              if s.slot_vector_mm else 0))/2+req.limits[s.group].seat_center_error_mm
                            for s in (seat, other))
                if abs(points[k]-points[j]) <= radii+eps:
                    reasons.append("opening_envelopes_touch")
        fixed_delta = d*rot
        result["trials"].append(dict(shift_mm=list(delta), axis_shift_mm=[fixed_delta.real, fixed_delta.imag],
                                     reverse=reverse, reasons=sorted(set(reasons))))
    viable = [i for i, t in enumerate(result["trials"]) if not t["reasons"]]
    if viable:
        result["selected"] = min(viable, key=lambda i: math.hypot(*req.shifts_mm[i]))
    return dict(result, status="planar_candidate" if viable else "hold")
