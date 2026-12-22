"""Independently form a slotted angle and measure its saved through openings."""
import base64
import hashlib
import math

from ..ir.sheet_metal_mass import slotted_angle
from .bench_export import _roundtrip
from .channel_export import _finish, _solid
from .slot_fixture import _slot
from .slot_revision import _slots
from .step_change import _cut_shape, _difference
from .step_pair import _bounds, _mounted, _volume


def _stock(p, plan):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.GC import GC_MakeArcOfCircle
    from OCP.gp import gp_Pnt, gp_Vec

    b, = p.bends
    t, inner, length = p.thickness, b["radius"], b["length"]
    outer = inner+t
    x0, x1, y0, y1 = p.profile.bbox2d
    across_y = plan["cross"] == 1
    sweep = gp_Vec(x1-x0, 0., 0.) if across_y else gp_Vec(0., y1-y0, 0.)

    def point(inward, rise):
        coord = plan["start"] + plan["sign"]*inward
        z = rise if b["direction"] == "up" else t-rise
        return gp_Pnt(x0, coord, z) if across_y else gp_Pnt(coord, y0, z)

    def mid(radius):
        v = outer-radius/math.sqrt(2)
        return point(v, v)

    # Outer virtual sharp is (0,0). Both arcs share the same centre.
    wire = BRepBuilderAPI_MakeWire()
    corners = [(plan["span"], 0.), (outer, 0.), (0., outer), (0., length),
               (t, length), (t, outer), (outer, t), (plan["span"], t)]
    for j, a in enumerate(corners):
        start, end = point(*a), point(*corners[(j+1) % len(corners)])
        if j in (1, 5):
            arc = GC_MakeArcOfCircle(start, mid(outer if j == 1 else inner), end).Value()
            wire.Add(BRepBuilderAPI_MakeEdge(arc).Edge())
        else:
            wire.Add(BRepBuilderAPI_MakeEdge(start, end).Edge())
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    body = _solid(BRepPrimAPI_MakePrism(face, sweep).Shape())
    return _finish(body, p.finishes[0]) if p.finishes else body


def _cut_slots(p, plan):
    body = _stock(p, plan)
    expected = []
    x0, x1, y0, y1 = p.profile.bbox2d
    t = p.thickness
    # On front/back UV is (X,Z), normal -Y. On left/right it is (Y,Z), normal +X.
    frames = {
        "front": ((1, 0, 0, 0), (0, 0, -1, y0+t), (0, 1, 0, 0)),
        "back": ((1, 0, 0, 0), (0, 0, -1, y1), (0, 1, 0, 0)),
        "left": ((0, 0, 1, x0), (1, 0, 0, 0), (0, 1, 0, 0)),
        "right": ((0, 0, 1, x1-t), (1, 0, 0, 0), (0, 1, 0, 0)),
    }
    for hole in p.holes:
        for inst in hole.instances:
            tool = _slot(hole, inst, t)
            if hole.face in frames:
                tool = _mounted(tool, frames[hole.face])
            body = _solid(_cut_shape(body, tool))
            a, b, r = hole.capsule(inst)
            axis = plan["cross"] if hole.face in frames else 2
            expected.append(dict(name=hole.name, index=inst.index, axis=axis, ends=[a, b],
                                 width_mm=2*r, depth_mm=t, plane_mm=inst.xyz[axis]))
    return body, expected


def check_openings(body, expected):
    """Require both mouths, including the endpoints on the specified face."""
    remaining = [row for row, _ in _slots(body, measure_web=True)]
    if len(remaining) != len(expected):
        raise ValueError("folded slot count changed")
    results = []
    for item in expected:
        axis = item["axis"]
        ends = [(*pt[:axis], item["plane_mm"], *pt[axis:]) for pt in item["ends"]]
        matches = []
        for row in remaining:
            if (abs(row["width_mm"]-item["width_mm"]) > 1e-5
                    or abs(row["depth_mm"]-item["depth_mm"]) > 1e-5):
                continue
            for mouth in row["openings"]:
                actual = mouth["end_centers_mm"]
                if any(all(math.dist(a, b) < 1e-5 for a, b in zip(ends, pair, strict=True))
                       for pair in (actual, actual[::-1])):
                    matches.append(row)
        if len(matches) != 1:
            raise ValueError("missing or ambiguous folded slot")
        row, = matches
        remaining.remove(row)
        results.append(dict(name=item["name"], index=item["index"], center_mm=row["center_mm"],
                            width_mm=row["width_mm"], length_mm=row["length_mm"],
                            min_outer_web_mm=min(m["web_mm"]["outer"] for m in row["openings"])))
    return results


def export_angle(p):
    plan = slotted_angle(p)
    if not plan:
        raise ValueError("unsupported slotted angle or opening touches the bend")
    shape, expected = _cut_slots(p, plan)
    restored, raw = _roundtrip({"Angle": shape})
    saved = restored["Angle"]
    volume = _volume(saved)
    if (not math.isclose(volume, p.volume_mm3, rel_tol=1e-9, abs_tol=1e-6)
            or not _difference(shape, saved)["same_solid"]):
        raise ValueError("folded angle differs from the resolved part or changed on STEP roundtrip")
    return dict(scope="slotted_angle", passed=True, source_checked=False, slot_plan=expected,
                slots=check_openings(saved, expected), bounds_mm=_bounds(saved), volume_mm3=volume,
                sha256=hashlib.sha256(raw).hexdigest(), step_base64=base64.b64encode(raw).decode("ascii"),
                native_verified=False, flat_verified=False, production_release=False)
