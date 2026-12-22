"""Symmetric new-build bore relocation on the same seat used by two pickup heads."""
import base64
import hashlib
import math

from ..ir.assembly_resolve import apply, invert_rigid
from ..traverse_trial import _walls
from .bank_pickup import _rotate
from .bench_export import _roundtrip
from .channel_export import _solid
from .step_pair import _bounds, _volume
from .stepped_flange import compare

EPS = 1e-5


def _blank(part, holes):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from .step_access import _cylinder

    for x, z, d, low, high in holes:
        plug = _cylinder((x, 0., z), (0., 1., 0.), d/2, low, high)
        part = _solid(BRepAlgoAPI_Fuse(part, plug).Shape())
    return part


def registered_bores(q, original):
    spec = q.seat_trial
    holes = sorted(_walls(original, 1))
    if len(holes) != 2 or math.dist(holes[0][1:], holes[1][1:]) > EPS:
        raise ValueError("require one pair of identical X-spaced seat bores")
    x, z, d, low, high = holes[0]
    if abs(_bounds(original)[0][1]-low) > EPS:
        raise ValueError("seat bores must open on the front plane")
    depths = []
    for head, pose in ((q.source, spec.source_world_mm), (q.destination, spec.destination_world_mm)):
        local = invert_rigid(pose)
        points = sorted(apply(local, apply(c.cup_world_mm, c.lip_local_mm)) for c in head.cups)
        for point, bore, cup in zip(points, holes, head.cups, strict=True):
            normal = _rotate(local, _rotate(head.contact.held_world_mm, cup.normal_local))
            if (math.dist(normal, (0., 1., 0.)) > EPS or point[1] >= low
                    or abs(head.bore_mm-d) > EPS or math.dist(point[::2], bore[:2]) > q.tolerance_mm):
                raise ValueError("seat bores do not register to the saved cups")
            depths.append(low-point[1])
    return holes, depths


def change_pitch(q, original, pitch):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from .step_access import _cylinder

    spec = q.seat_trial
    holes, _ = registered_bores(q, original)
    x, z, d, low, high = holes[0]
    mid = (x+holes[1][0])/2
    blank = _blank(original, holes)
    part = blank
    for cx in (mid-pitch/2, mid+pitch/2):
        tool = _cylinder((cx, 0., z), (0., 1., 0.), d/2, low-.001, high+.001)
        part = _solid(BRepAlgoAPI_Cut(part, tool).Shape())
    restored, raw = _roundtrip({"Seat": part})
    trial = restored["Seat"]
    after = sorted(_walls(trial, 1))
    if len(after) != 2 or any(math.dist(row, [mid+sign*pitch/2, z, d, low, high]) > EPS
                             for row, sign in zip(after, (-1, 1), strict=True)):
        raise ValueError("revised bores lost, shortened or intersected another feature")
    for axis in (0, 2):
        a, b = sorted(_walls(original, axis)), sorted(_walls(trial, axis))
        if len(a) != len(b) or any(math.dist(i, j) > EPS for i, j in zip(a, b, strict=True)):
            raise ValueError("transverse holes changed")
    volume = _volume(trial)
    delta = volume-_volume(original)
    if abs(delta) > .001 or not compare(blank, _blank(trial, after))["matched"]:
        raise ValueError("seat material outside the two bores changed")
    result = dict(original_holes_mm=holes, new_holes_mm=after, volume_mm3=volume, delta_mm3=delta,
                  original_sha256=spec.seat.sha256, native_sha256=spec.seat.native_sha256,
                  sha256=hashlib.sha256(raw).hexdigest(), new_build_only=True, refilled_blank_matches=True,
                  assembly_verified=False, production_release=False)
    if spec.export_step:
        result["step_base64"] = base64.b64encode(raw).decode("ascii")
    return result
