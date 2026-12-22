"""Recover a narrow family of open tube members, then replay every material cut."""
import math
from collections import Counter, defaultdict

from ..detailing import check_drawing, plan_part_drawing
from ..ir import DrawingSpec, PartSpec
from ..ir.resolve import resolve_part
from ..ir.tube_stock import clearances
from ..rules import check_part
from ..traverse_trial import _walls
from .channel_export import _solid
from .locator_walls import _items
from .step_change import _difference
from .step_pair import _bounds, _read, _volume


def _stock(body):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE

    lo, hi = _bounds(body)
    if max(abs(lo[0]+hi[0]), abs(lo[1]+hi[1]), abs(lo[2])) > 1e-5:
        raise ValueError("expected XY-centred stock starting at Z=0")
    length = round(hi[2], 6)
    radii = Counter()
    centers = Counter()
    for face in _items(body, TopAbs_FACE, "Face"):
        s = BRepAdaptor_Surface(face)
        if s.GetType() == GeomAbs_Cylinder and abs(s.Cylinder().Axis().Direction().Z()) > 1-1e-12:
            radii[round(s.Cylinder().Radius(), 6)] += 1
            centers[tuple(round(v, 6) for v in s.Cylinder().Location().Coord()[:2])] += 1
    if sorted(radii.values()) != [4, 4] or sorted(centers.values()) != [2]*4:
        raise ValueError("expected four outer and four inner rounded tube corners")
    inner, outer = sorted(radii)
    # A trimmed STEP edge can slightly inflate the box. Use the corner axes.
    width, height = (round(max(coords)-min(coords)+2*outer, 6) for coords in zip(*centers))
    wall = round(outer-inner, 6)
    if max(abs(width-hi[0]+lo[0]), abs(height-hi[1]+lo[1])) > 1e-5:
        raise ValueError("tube corner axes disagree with stock bounds")
    if 2*outer >= min(width, height):
        raise ValueError("no flat tube walls")
    return dict(width_mm=width, height_mm=height, length_mm=length, wall_mm=wall,
                outer_radius_mm=outer, inner_radius_mm=inner)


def _features(body, stock, overrun):
    groups = defaultdict(list)
    wall = stock["wall_mm"]
    for axis, faces, span in ((0, ("left", "right"), stock["width_mm"]),
                              (1, ("front", "back"), stock["height_mm"])):
        for u, z, diameter, low, high in _walls(body, axis):
            if abs(high-low-wall) > 1e-5 or min(abs(low+span/2), abs(high-span/2)) > 1e-5:
                raise ValueError("unexpected bore wall interval")
            face = faces[int(low > 0)]
            groups[face, diameter].append((u, z))
    if len(groups) > 12 or sum(map(len, groups.values())) > 64:
        raise ValueError("too many tube bore groups or holes for a trial drawing")
    return [dict(feature="hole", name=f"Wall{i:02}", face=face, type="simple", size=d,
                 depth=wall+overrun, positions=sorted(points))
            for i, ((face, d), points) in enumerate(sorted(groups.items()), 1)]


def _blank(profile, length, margin=0.):
    from OCP.BRepFilletAPI import BRepFilletAPI_MakeFillet
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.TopAbs import TopAbs_EDGE

    w, h = profile.data["width"], profile.data["height"]
    blank = BRepPrimAPI_MakeBox(gp_Pnt(-w/2, -h/2, -margin), w, h, length+2*margin).Shape()
    fillet = BRepFilletAPI_MakeFillet(blank)
    edges = []
    for edge in _items(blank, TopAbs_EDGE, "Edge"):
        lo, hi = _bounds(edge)
        if hi[2] > lo[2] and not any(edge.IsSame(e) for e in edges):
            fillet.Add(profile.data["corner_radius"], edge)
            edges.append(edge)
    fillet.Build()
    if len(edges) != 4 or not fillet.IsDone():
        raise ValueError("tube corner replay failed")
    return fillet.Shape()


def replay(part, *, deltas=None):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    from .step_access import _cylinder

    outer = _blank(part.profile, part.thickness)
    bore = _blank(part.pockets[0]["profile"], part.thickness, 1.)
    result = _solid(BRepAlgoAPI_Cut(outer, bore).Shape())
    wall = (part.profile.data["width"]-part.pockets[0]["profile"].data["width"])/2
    before = _volume(result)
    for hole in part.holes:
        expected = math.pi*(hole.drill/2)**2*wall
        for inst in hole.instances:
            tool = _cylinder(inst.xyz, tuple(-v for v in inst.normal), hole.drill/2, -.1, hole.depth)
            result = _solid(BRepAlgoAPI_Cut(result, tool).Shape())
            after = _volume(result)
            if not math.isclose(before-after, expected, rel_tol=1e-8, abs_tol=1e-5):
                raise ValueError(f"{hole.name}[{inst.index}] unexpected wall cut volume")
            if deltas is not None:
                deltas.append(dict(group=hole.name, index=inst.index, face=hole.face, entry_xyz_mm=inst.xyz,
                                   before_mm3=before, after_mm3=after, removed_mm3=before-after,
                                   expected_removed_mm3=expected))
            before = after
    if not math.isclose(_volume(result), part.volume_mm3, rel_tol=1e-9, abs_tol=1e-5):
        raise ValueError("tube analytical volume disagrees with replay")
    return result


def rebuild(request, data):
    body = _read(data)
    stock = _stock(body)
    w, h, wall = stock["width_mm"], stock["height_mm"], stock["wall_mm"]
    outside = dict(shape="rect", width=w, height=h, corner_radius=stock["outer_radius_mm"])
    inside = dict(shape="rect", width=w-2*wall, height=h-2*wall, corner_radius=stock["inner_radius_mm"])
    pocket = dict(feature="pocket", name="Tube", profile=inside, depth="through")
    spec = PartSpec(name=request.name, title=request.title, part_no=request.part_no, material=request.material,
                    tube_stock=True, base=dict(type="extrude", profile=outside, thickness=stock["length_mm"]),
                    features=[pocket, *_features(body, stock, request.overrun_mm)])
    part = resolve_part(spec)
    deltas = []
    diff = _difference(body, replay(part, deltas=deltas))
    if not diff["same_solid"]:
        raise ValueError("tube replay leaves additional or missing material")
    return dict(basis=request.basis, source=request.source.model_dump(), stock=stock,
                cut_deltas=deltas, difference=diff, **trial_documents(spec, part, wall))


def trial_documents(spec, part, wall):
    drawing = DrawingSpec(model=spec.name, title_block=dict(designer="AI", revision="TRIAL"),
                          sections="none", hole_table=False, surface_finish=None,
                          notes=["试件，材料、公差和孔用途待核，不得投产。",
                                 f"矩形管壁厚 {wall:g} mm，各孔按标注侧分壁表达。"])
    plan = plan_part_drawing(drawing, part)
    rows = []
    for hole in part.holes:
        if not any(d.ref == hole.name and d.view == hole.face and d.kind == "callout"
                   and d.text == hole.callout for d in plan.dims):
            raise ValueError("missing entry-face tube callout")
        rows.append(dict(group=hole.name, face=hole.face, diameter_mm=hole.drill, callout=hole.callout,
                         entry_xyz_mm=[i.xyz for i in hole.instances]))
    return dict(hole_rows=rows, clearances=clearances(part), volume_mm3=part.volume_mm3,
                part=spec.model_dump(mode="json", exclude_none=True),
                drawing=drawing.planning_payload(), part_checks=check_part(part), drawing_checks=check_drawing(plan),
                native_verified=False, production_release=False)
