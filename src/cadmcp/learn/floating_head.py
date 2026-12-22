"""Independent STEP witnesses for the shaft clearance and clipped-head corner."""
from hashlib import sha256
import math

from ..floating_head import evaluate
from .bench_export import _roundtrip
from .channel_export import _solid
from .locator_walls import _items
from .slot_bridge import _box
from .step_access import _cylinder
from .step_change import _cut_shape, _difference
from .step_pair import _bounds, _common, _mounted
from .translation import _gap


def _disc(radius, z, x=0.):
    return _cylinder((x, 0., 0.), (0., 0., 1.), radius, z-.1, z+1.1)


def _pocket(half, radius):
    from OCP.BRepFilletAPI import BRepFilletAPI_MakeFillet
    from OCP.TopAbs import TopAbs_EDGE

    if half == radius:
        return _disc(half, 3.)
    shape = _box(-half, half, -half, half, 2., 5.)
    if not radius:
        return shape
    fillet = BRepFilletAPI_MakeFillet(shape)
    for edge in _items(shape, TopAbs_EDGE, "Edge"):
        lo, hi = _bounds(edge)
        if hi[2]-lo[2] > 2.9:
            fillet.Add(radius, edge)
    fillet.Build()
    if not fillet.IsDone():
        raise ValueError("unresolved rounded pocket")
    return _solid(fillet.Shape())


def witness(head, travel_mm):
    """Separate the two axial sections; 1 mm thick gauges are not production parts."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    plan = evaluate(head, travel_mm)
    b, r = head.flats_max_mm/2, head.head_od_max_mm/2
    h, corner = head.pocket_min_mm/2, head.corner_r_max_mm
    c = min(b, math.sqrt((r-b)*(r+b)))
    theta = min(math.atan2(c, b), math.radians(head.rotation_deg))
    co, si = math.cos(theta), math.sin(theta)
    u, v = b*co+c*si, c*co-b*si
    a = h-corner
    # Point the displacement at the nearest side or the arc centre's outward normal.
    phi = math.atan2(v-a, u-a) if v > a else 0.
    dx, dy = travel_mm*math.cos(phi), travel_mm*math.sin(phi)
    blank = _disc(r, 3.)
    if b*math.sqrt(2.) <= r:
        profile = _box(-b, b, -b, b, 2.9, 4.1)
    else:
        cut = BRepAlgoAPI_Common(blank, _box(-b, b, -b, b, 2., 5.))
        if not cut.IsDone():
            raise ValueError("invalid clipped disk")
        profile = _solid(cut.Shape())
    moving = _mounted(profile, [[co, si, 0., dx], [-si, co, 0., dy], [0., 0., 1., 0.]])
    width = max(h, head.bore_min_mm/2, travel_mm+r)+1.
    body = dict(head=moving, pocket=_solid(_cut_shape(_box(-width, width, -width, width, 3., 4.),
                                                     _pocket(h, corner))),
                stem=_disc(head.stem_max_mm/2, 0., travel_mm),
                bore=_solid(_cut_shape(_box(-width, width, -width, width, 0., 1.),
                                       _disc(head.bore_min_mm/2, 0.))))
    saved, raw = _roundtrip(body)
    if not all(_difference(shape, saved[k])["same_solid"] for k, shape in body.items()):
        raise ValueError("floating head gauge changed on readback")
    results = {}
    for part, mate in (("head", "pocket"), ("stem", "bore")):
        gap = _gap(saved[part], saved[mate])
        volume = _common(saved[part], saved[mate])
        reserve = plan[part+"_limit_mm"]-travel_mm
        if (reserve > 1e-6 and (volume > 0 or not math.isclose(gap, reserve, abs_tol=1e-5))
                or reserve < -1e-5 and volume <= 0):
            raise ValueError("inconsistent floating head clearance")
        results[part] = dict(analytic_mm=reserve, measured_mm=gap, overlap_mm3=volume)
    return raw, dict(sha256=sha256(raw).hexdigest(), checks=results, readback=True,
                     rotation_deg=-math.degrees(theta), offset_mm=[dx, dy],
                     bounds_mm={k: _bounds(s) for k, s in saved.items()},
                     scope="two_independent_planar_gauges", production_release=False)
