"""Nominal STEP readback of a tapped block, slotted plate and measured hex screws."""
import base64
import hashlib
import math
from itertools import combinations

from ..ir import PartSpec
from ..ir.assembly_resolve import translate
from ..ir.resolve import resolve_part
from .bench_export import _roundtrip
from .channel_export import _solid
from .fastener_step import _seat_pose, measure_fastener
from .step_pair import _bounds, _mounted, _overlap, _read, _volume
from .translation import _gap

_EPS = 1e-5


def _slot(hole, inst, thickness):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.GC import GC_MakeArcOfCircle
    from OCP.gp import gp_Pnt, gp_Vec

    a, b, radius = hole.capsule(inst)
    scale = radius/math.dist(a, b)
    dx, dy = ((v-u)*scale for u, v in zip(a, b))

    def point(p, along, across):
        return gp_Pnt(p[0]+along*dx-across*dy, p[1]+along*dy+across*dx, -1.)

    wire = BRepBuilderAPI_MakeWire()
    for start, end, sign in [(a, b, 1), (b, a, -1)]:
        p, q = point(start, 0, -sign), point(end, 0, -sign)
        arc = GC_MakeArcOfCircle(q, point(end, sign, 0), point(end, 0, sign)).Value()
        wire.Add(BRepBuilderAPI_MakeEdge(p, q).Edge())
        wire.Add(BRepBuilderAPI_MakeEdge(arc).Edge())
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    return BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., thickness+2)).Shape()


def _blank(part, kind):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    hole, = part.holes
    if (part.base_type != "extrude" or part.profile.shape != "rect" or part.profile.data["corner_radius"]
            or part.profile.data["center"] != (0., 0.) or hole.face != "top" or hole.type != kind
            or hole.through != (kind == "slot") or part.pockets or part.bosses or part.finishes):
        raise ValueError("expected a plain rectangular tapped block or through-slot plate")
    x0, x1, y0, y1 = part.profile.bbox2d
    t = part.thickness
    shape = BRepPrimAPI_MakeBox(gp_Pnt(x0, y0, 0.), x1-x0, y1-y0, t).Shape()
    for inst in hole.instances:
        if hole.slot:
            shape = BRepAlgoAPI_Cut(shape, _slot(hole, inst, t)).Shape()
        else:
            origin = gp_Pnt(*inst.uv, t-hole.depth)
            tool = BRepPrimAPI_MakeCylinder(gp_Ax2(origin, gp_Dir(0, 0, 1)), hole.drill/2, hole.depth+1)
            tip = BRepPrimAPI_MakeCone(gp_Ax2(origin, gp_Dir(0, 0, -1)), hole.drill/2, 0., hole.drill_point_depth)
            shape = BRepAlgoAPI_Cut(shape, tool.Shape()).Shape()
            shape = BRepAlgoAPI_Cut(shape, tip.Shape()).Shape()
    return _solid(shape)


def _fixed(objects, tap, height, centers):
    # Only the plate translates. Reuse these fixed-pair checks at both limits.
    for first, second in combinations(centers, 2):
        if _gap(objects[first], objects[second]) <= _EPS:
            raise ValueError(f"unexpected {first}/{second} contact or interference")
    unresolved = []
    for name, (x, y) in centers.items():
        volume, common = _overlap(objects["Base"], objects[name])
        if volume <= 0:
            raise ValueError(f"{name} missing expected pilot overlap")
        lo, hi = _bounds(common)
        if (lo[2] < height-tap.thread_depth-_EPS or hi[2] > height+_EPS
                or max(x-lo[0], hi[0]-x, y-lo[1], hi[1]-y) > tap.nominal/2+_EPS):
            raise ValueError(f"{name} overlap extends outside its tapped region")
        unresolved.append(dict(first="Base", second=name, volume_mm3=volume, at_mm=[x, y]))
    return unresolved


def _check(objects, layout, travel, unresolved):
    dx, dy = (travel, 0.) if layout.axis == "x" else (0., travel)
    pose = objects.copy()
    if travel:
        pose["Plate"] = _mounted(objects["Plate"], translate(dx, dy, 0.)[:3])
    contacts = []
    for first, second in combinations(pose, 2):
        if "Plate" not in (first, second):
            continue
        a, b = pose[first], pose[second]
        volume, _ = _overlap(a, b)
        if volume > 0:
            raise ValueError(f"{first}/{second} interference at {travel:g} mm ({volume:g} mm3)")
        gap = _gap(a, b)
        if gap > _EPS:
            raise ValueError(f"unexpected {first}/{second} clearance at {travel:g} mm ({gap:g} mm)")
        contacts.append(dict(first=first, second=second, gap_mm=gap))
    return dict(travel_mm=travel, pairs_checked=math.comb(len(objects), 2), contacts=contacts,
                unresolved_thread_overlaps=unresolved, interferences=[])


def export_fixture(request, fixture, result, data):
    """Check the reopened zero pose, then translate only the plate to both travel limits."""
    layout = request.layout
    if layout.moving != "plate" or len(result["trial_steps"]) < 2:
        raise ValueError("expected a screened translating plate trial")
    if hashlib.sha256(data).hexdigest() != fixture.sample.sha256.lower():
        raise ValueError("selected hex screw STEP digest changed")
    sample = measure_fastener(data)
    if sample["role"] != "bolt":
        raise ValueError("expected the selected hex screw STEP")
    base, plate = (resolve_part(PartSpec.model_validate(step["spec"])) for step in result["trial_steps"][:2])
    height = fixture.block_mm[2]
    tap, = base.holes
    slot, = plate.holes
    centers = {f"Bolt{i}": rod.at_mm for i, rod in enumerate(layout.rods, 1)}
    if (tuple(base.bbox.size) != fixture.block_mm or plate.thickness != request.grip.nominal_mm
            or [inst.uv for inst in tap.instances] != list(centers.values())
            or len(slot.instances) != len(centers) or abs(tap.nominal-sample["shank_mm"]) > _EPS
            or not tap.thread_depth or not tap.drill_point_depth
            or not 0 < sample["length_mm"]-plate.thickness <= tap.thread_depth+_EPS):
        raise ValueError("trial components differ from the selected mounting pattern or thread depth")
    objects = {"Base": _blank(base, "tapped"),
               "Plate": _mounted(_blank(plate, "slot"), translate(0., 0., height)[:3])}
    bolt = _read(data)
    for name, xy in centers.items():
        pose = _seat_pose(sample["lands"][0], (*xy, height+plate.thickness), True)
        objects[name] = _mounted(bolt, pose)
    actual, exported = _roundtrip(objects)
    volumes = {key: _volume(shape) for key, shape in actual.items()}
    expected = {"Base": base.volume_mm3, "Plate": plate.volume_mm3, **dict.fromkeys(centers, _volume(bolt))}
    for key, volume in expected.items():
        if not math.isclose(volumes[key], volume, abs_tol=_EPS, rel_tol=1e-6):
            raise ValueError(f"{key} STEP volume disagrees with the resolved part or sample")
    unresolved = _fixed(actual, tap, height, centers)
    checks = [_check(actual, layout, travel, unresolved) for travel in (0., *layout.travel_mm)]
    return dict(step_base64=base64.b64encode(exported).decode("ascii"), sha256=hashlib.sha256(exported).hexdigest(),
                sample_sha256=sample["sha256"], solid_count=len(actual), member_volumes_mm3=volumes,
                pose_checks=checks, thread_verified=False, production_release=False, motion_authorized=False,
                scope="nominal_zero_and_travel_limits")
