"""Recover the mounting pattern from the measured guide, plate and registered support."""
import math

from ..guide_patterns import EPS, screen_patterns
from ..guide_substitution import _grid, _mid, _row
from ..ir.assembly_resolve import matmul
from ..traverse_trial import _walls
from .step_pair import _bounds, _cross, _mounted
from .transfer_rail import _holes
from .twin_guide import _seat


def guide_frame(request, drive):
    z, x = drive["extension_direction"], request.fork.fork_joint.opening
    return [[*v, 0.] for v in (x, _cross(z, x), z)]+[[0., 0., 0., 1.]]


def review_patterns(q, request, drive, limit, bodies, backing, rail, block, *, load=None, scene_digests=None):
    g = request.guide
    frame = guide_frame(request, drive)
    plate = _mounted(bodies[backing], frame[:3])
    support = _mounted(bodies[q.support], frame[:3])
    track = _mounted(rail, matmul(frame, g.backing_from_rail_mm)[:3])
    slides = [_mounted(block, matmul(frame, m)[:3]) for m in g.backing_from_blocks_mm]
    floor = _bounds(track)[0][1]
    line = _row(track)
    center = _mid(track, 0)
    pilots = []
    _holes(q, track, support, capture=pilots)
    pilots.sort(key=lambda w: w[1])
    a, b = _bounds(support)
    seat = _bounds(slides[0])[1][1]
    grid = _grid(slides[0])
    bores = _walls(plate, 1)
    holes = []
    for body in slides:
        if abs(_mid(body, 0)-center) > EPS or abs(_bounds(body)[1][1]-seat) > EPS:
            raise ValueError("block center or seating plane differs")
        measured = _grid(body)
        if any(abs(measured[k]-v) > EPS for k, v in grid.items()):
            raise ValueError("inconsistent installed block grids")
        _seat(body, plate, seat)
        for u, v, _, _, top in _walls(body, 1):
            if abs(top-seat) > EPS:
                continue
            matches = [w for w in bores if
                       math.dist([u, v, q.plate_clearance_mm, seat], [w[0], w[1], w[2], w[3]]) <= EPS]
            if len(matches) != 1:
                raise ValueError("unmatched or ambiguous plate clearance bore")
            holes.append((u, v))
    centers = sorted(_mid(body, 2) for body in slides)
    if len(holes) != 4*len(slides) or len(set(holes)) != len(holes):
        raise ValueError("plate must match all four holes on each block")
    ref = dict(center_x_mm=center, centers_mm=centers, support_span_mm=[a[2], b[2]],
               rail_start_mm=_bounds(track)[0][2],
               pilots_xz_mm=[list(w[:2]) for w in pilots], plate_xz_mm=sorted(holes),
               block=grid, rail=line, installed_height_mm=seat-floor, width_mm=grid["width_mm"],
               rail_width_mm=line["width_mm"], rail_height_mm=line["height_mm"],
               travel_mm=[min(limit, request.travel_mm[0]), max(limit, request.travel_mm[1])],
               reserve_mm=g.guide_reserve_mm+g.guide_error_mm)
    report = screen_patterns(q, ref)
    if q.duty:
        _review_duty(q.duty, request, drive, frame, bodies, report, floor, load, scene_digests)
    return report


def measured_mass(name, m, body, frame, datum):
    from ..ir.assembly_resolve import apply
    from .step_pair import _volume_center

    volume, center = _volume_center(body)
    xyz = apply(frame, center)
    estimate = volume*m.density_kg_m3/1e9
    return dict(instance=name, basis=m.basis, volume_mm3=volume,
                center_mm=[v-u for v, u in zip(xyz, datum, strict=True)],
                density_kg_m3=m.density_kg_m3, volume_mass_kg=estimate,
                declared_kg=m.recorded_kg, mass_range_kg=sorted([estimate, m.recorded_kg or estimate]))


def _review_duty(duty, request, drive, frame, bodies, report, floor, load, scene_digests):
    from ..guide_duty import compare_duties
    from .twin_load import accessory_masses, drive_axis, measure_units

    ref = report["reference"]
    datum = [ref["center_x_mm"], floor, math.fsum(ref["centers_mm"])/len(ref["centers_mm"])]
    line = [v-u for v, u in zip(drive_axis(request, drive, frame), datum[:2], strict=True)]
    common = [measured_mass(k, m, bodies[k], frame, datum) for k, m in duty.members.items()]
    g = request.guide
    excluded = (g.rail, g.block, g.stop, request.cylinder.source)
    forbidden = {item.sha256 for item in excluded} | scene_digests | {request.joint_sha256}
    _, groups = measure_units(duty.accessories, forbidden, {item.native_sha256 for item in excluded}, load)
    common.extend(accessory_masses(duty.accessories, dict(groups=groups, frame=frame), datum))
    compare_duties(duty, report, common, line, datum)
