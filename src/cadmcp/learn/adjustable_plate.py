"""Construct and independently read back straight-through adjustable plates."""
import base64
import hashlib
import math

from ..adjustable_plate import original_plate
from ..ir import PartSpec
from ..ir.assembly_resolve import translate
from ..ir.profile_clearance import rounded_geometry
from ..ir.resolve import resolve_part
from .bench_export import _roundtrip
from .port_body import _cut, _residual
from .slot_fixture import _slot
from .slot_revision import _slots
from .step_pair import _mounted, _read, _volume


def _stock(part):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.GC import GC_MakeArcOfCircle
    from OCP.gp import gp_Pnt, gp_Vec

    segments, arcs, _ = rounded_geometry(part.profile, part.thickness, ())
    wire = BRepBuilderAPI_MakeWire()

    def point(p):
        return gp_Pnt(*p, 0.)

    for index, (start, end) in enumerate(segments):
        if math.dist(start, end) > 1e-8:
            wire.Add(BRepBuilderAPI_MakeEdge(point(start), point(end)).Edge())
        dest = segments[(index+1) % len(segments)][0]
        if math.dist(end, dest) > 1e-8:
            arc, = [a for a in arcs if abs(math.dist(a.center, end)-a.radius) < 1e-7
                    and abs(math.dist(a.center, dest)-a.radius) < 1e-7]
            mid = tuple(x+arc.radius*n for x, n in zip(arc.center, arc.normal))
            curve = GC_MakeArcOfCircle(point(end), point(mid), point(dest)).Value()
            wire.Add(BRepBuilderAPI_MakeEdge(curve).Edge())
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    return BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., part.thickness)).Shape()


def plate_body(part):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    body = _stock(part)
    for h in part.holes:
        for inst in h.instances:
            if h.slot:
                cutter = _slot(h, inst, part.thickness)
            else:
                axis = gp_Ax2(gp_Pnt(*inst.uv, -1.), gp_Dir(0., 0., 1.))
                cutter = BRepPrimAPI_MakeCylinder(axis, h.drill/2, part.thickness+2).Shape()
            body = _cut(body, cutter)
    if not math.isclose(_volume(body), part.volume_mm3, abs_tol=1e-5, rel_tol=1e-8):
        raise ValueError("adjustment plate volume differs from the resolved part")
    return body


def _check_mouths(part, body):
    mouths = []
    for kind in ("slot", "round"):
        found = [row for row, _ in _slots(body, measure_web=kind == "slot", kind=kind)]
        for h in part.holes:
            if bool(h.slot) != (kind == "slot"):
                continue
            for inst in h.instances:
                a, b, _ = h.capsule(inst)
                hits = [row for row in found if math.dist(row["center_mm"], (*inst.uv, part.thickness/2)) < 1e-5
                        and abs(row["depth_mm"]-part.thickness) < 1e-5 and abs(row["width_mm"]-h.drill) < 1e-5]
                if len(hits) != 1:
                    raise ValueError("missing or ambiguous opening")
                row = hits[0]
                found.remove(row)
                for face in row["openings"]:
                    ends = face["end_centers_mm"]
                    if not all(any(math.dist(q, p[:2]) < 1e-5 for p in ends) for q in (a, b)):
                        raise ValueError("slot endpoints or orientation changed")
                mouths.append(dict(group=h.name, index=inst.index, **row))
        if found:
            raise ValueError("unexpected opening")
    return mouths


def check_reference(request, data):
    before = resolve_part(original_plate(request))
    expected = plate_body(before)
    source = _mounted(_read(data), translate(*request.reference_shift_mm)[:3])
    if (_residual(source, expected) or _residual(expected, source)
            or not math.isclose(_volume(source), before.volume_mm3, abs_tol=1e-5, rel_tol=1e-8)):
        raise ValueError("reference does not match the declared starting plate")
    return dict(sha256=hashlib.sha256(data).hexdigest(), volume_mm3=_volume(source),
                openings=_check_mouths(before, source), same_geometry=True, thread_verified=False)


def export_plate(request, result):
    spec = PartSpec.model_validate(result["trial_steps"][0]["spec"])
    part = resolve_part(spec)
    after = plate_body(part)
    reopened, data = _roundtrip({"plate": after})
    saved = reopened["plate"]
    before = plate_body(resolve_part(original_plate(request)))
    if _residual(saved, before) or _residual(saved, after) or _residual(after, saved):
        raise ValueError("STEP differs from design or adds material to initial stock")
    return dict(step_base64=base64.b64encode(data).decode("ascii"), sha256=hashlib.sha256(data).hexdigest(),
                openings=_check_mouths(part, saved), volume_mm3=_volume(saved),
                removed_mm3=_volume(before)-_volume(saved), material_added=False, thread_verified=False,
                production_release=False, motion_authorized=False)
