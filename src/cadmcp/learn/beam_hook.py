"""Replay and measure the rectangular webs and punched hook in assembly coordinates."""
import base64
import hashlib
from itertools import combinations
import math

from ..beam_hook import hook_catalog
from ..ir import AssemblySpec, PartSpec
from ..library import Library
from ..ir.assembly_resolve import SourceInfo, resolve_assembly
from ..ir.resolve import resolve_part
from .bench_export import _roundtrip
from .channel_export import _solid
from .locator_walls import _items
from .step_pair import _bounds, _mounted, _volume
from .translation import _distance


def _plate(part):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Vec

    poly = BRepBuilderAPI_MakePolygon()
    for x, y in part.profile.outline:
        poly.Add(gp_Pnt(x, y, 0))
    poly.Close()
    face = BRepBuilderAPI_MakeFace(poly.Wire()).Face()
    body = BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., part.thickness)).Shape()
    for hole in part.holes:
        if not hole.through or hole.face != "top" or hole.type not in ("tapped", "clearance"):
            raise ValueError("expected a straight plate drilling")
        for inst in hole.instances:
            axis = gp_Ax2(gp_Pnt(*inst.uv, -1), gp_Dir(0, 0, 1))
            tool = BRepPrimAPI_MakeCylinder(axis, hole.drill/2, part.thickness+2).Shape()
            body = _solid(BRepAlgoAPI_Cut(body, tool).Shape())
    if abs(_volume(body)-part.volume_mm3) > .01:
        raise ValueError("receiver trial differs from the resolved part volume")
    return body


def _bores(shape):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE

    rows = []
    for face in _items(shape, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_Cylinder:
            cyl = surface.Cylinder()
            center = cyl.Location()
            if abs(abs(cyl.Axis().Direction().Y())-1.) > 1e-9:
                raise ValueError("expected transverse bolt axes")
            rows.append((center.X(), center.Z(), 2*cyl.Radius()))
    if len(rows) != 2:
        raise ValueError("expected two drillings on each connecting plate")
    return sorted(rows)


def _pilot_volume(d, pilot, grip, wall, tip):
    # Nominal shank with a 45 degree end chamfer. Only the portion of
    # its annulus inside the tapped wall is expected to intersect.
    span = min(grip, wall)
    cut = max(0., span-grip+tip)
    r, bore = d/2, pilot/2
    cone = min(cut, r-bore)
    return math.pi*((r*r-bore*bore)*(span-cut+cone)-r*cone**2+cone**3/3)


def _check_screws(req, reopened, axes, item, socket):
    length, width = req.stand.size()
    wall = req.stand.web_mm
    seat = width/2-wall-req.thickness_mm
    reach = req.grip.length_mm
    _, height, head, _ = item.revolve[0]
    d = item.threads[0][2]
    checks = {}
    for side, sign in (("A", 1), ("B", -1)):
        for n, u in enumerate(req.bolt_x_mm, 1):
            key = f"Bolt{side}{n}"
            x, z = u-length/2, req.bolt_down_mm
            lo, hi = sorted((sign*(seat-height), sign*(seat+reach)))
            target = (x-head/2, lo, z-head/2, x+head/2, hi, z+head/2)
            if math.dist(sum(_bounds(reopened[key]), ()), target) > 1e-5:
                raise ValueError("screw head or tip off station")
            pilot = axes["Side"+side][n-1][2]
            expected = _pilot_volume(d, pilot, reach-req.thickness_mm, wall, socket["tip_chamfer"])
            checks[frozenset((key, "Side"+side))] = expected
    return checks


def export_trial(req, steps, library=None):
    sources, parts, expected = {}, {}, {}
    for row in steps:
        spec = row["spec"]
        if spec["kind"] == "part":
            part = resolve_part(PartSpec.model_validate(spec))
            key = "part:"+part.name
            parts[key] = _plate(part)
            if part.holes:
                expected[key] = part.holes[0].drill
            sources[key] = SourceInfo(key, "part", part.part_no, part.title, part.material,
                                      part.mass_kg, part.bbox, part.references)
    assembly = next(s["spec"] for s in steps if s["spec"]["kind"] == "assembly")
    if req.fastener:
        from .socket_head import socket_head

        item, socket = hook_catalog(req, library or Library.default())
        key = "lib:"+item.code
        _, height, head, _ = item.revolve[0]
        parts[key] = socket_head(item.threads[0][2], req.grip.length_mm, head, height, **socket)
        sources[key] = SourceInfo(key, item.category, item.code, item.title, None, item.mass_kg,
                                  item.bbox, item.references, model=item.model, properties=item.properties,
                                  standard=item.vendor, revolve=item.revolve, threads=item.threads)
    asm = resolve_assembly(AssemblySpec.model_validate(assembly), sources.__getitem__)
    placed = {i.id: _mounted(parts[i.source.source], i.transform[:3]) for i in asm.instances}
    reopened, data = _roundtrip(placed)
    axes = {}
    length, width = req.stand.size()
    for i in asm.instances:
        if i.source.source not in expected:
            continue
        bores = _bores(reopened[i.id])
        for actual, u in zip(bores, req.bolt_x_mm, strict=True):
            target = (u-length/2, req.bolt_down_mm, expected[i.source.source])
            if math.dist(actual, target) > 1e-5:
                raise ValueError("reopened hole row differs from the bolt pattern")
        axes[i.id] = bores
    for side, sign in (("A", 1), ("B", -1)):
        boundary = sign*(width/2-req.stand.web_mm)
        for key, idx in (("Side"+side, int(sign < 0)), ("Hook"+side, int(sign > 0))):
            if abs(_bounds(reopened[key])[idx][1]-boundary) > 1e-5 or key not in axes:
                raise ValueError("reopened hook is not seated on its matching web")
    checks = _check_screws(req, reopened, axes, item, socket) if req.fastener else {}
    pairs, pending = [], []
    for a, b in combinations(reopened, 2):
        gap, volume = _distance(reopened[a], reopened[b], (0., 0., 0.))
        expected_volume = checks.pop(frozenset((a, b)), None)
        if expected_volume is not None:
            if volume <= 0 or not math.isclose(volume, expected_volume, abs_tol=1e-5):
                raise ValueError("unexpected shank and pilot intersection")
            pending.append(dict(first=a, second=b, overlap_mm3=volume, expected_mm3=expected_volume))
        elif volume:
            raise ValueError(f"trial solids overlap: {a}, {b}")
        pairs.append(dict(first=a, second=b, gap_mm=gap, overlap_mm3=volume))
    if checks:
        raise ValueError("missing screw and pilot pair")
    scope = "nominal_socket_heads_and_thread_pilots" if req.fastener else "nominal_plates_and_thread_pilots"
    return dict(scope=scope, solid_count=len(reopened), bom=asm.bom(),
                unresolved_thread_overlaps=pending, thread_verified=False,
                mass_kg=asm.mass_kg, member_bounds_mm={k: _bounds(s) for k, s in reopened.items()},
                bores_x_z_d_mm=axes, pairs=pairs, sha256=hashlib.sha256(data).hexdigest(),
                step_base64=base64.b64encode(data).decode("ascii"), production_release=False)
