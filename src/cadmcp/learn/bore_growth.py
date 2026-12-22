"""Trial enlargement of simple through or pointed bores on a disposable STEP solid."""
import hashlib
import math

from ..ir.resolve import resolve_part
from .step_pair import _common, _read, _require_solid, _volume


def _point(inst, depth):
    return tuple(x-n*depth for x, n in zip(inst.xyz, inst.normal, strict=True))


def _tool(inst, radius, depth, tip):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    axis = gp_Dir(*(-n for n in inst.normal))
    shaft = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(*inst.xyz), axis), radius, depth).Shape()
    if not tip:
        return shaft
    base = gp_Ax2(gp_Pnt(*_point(inst, depth)), axis)
    cone = BRepPrimAPI_MakeCone(base, radius, 0., tip).Shape()
    op = BRepAlgoAPI_Fuse(shaft, cone)
    if not op.IsDone():
        raise ValueError("failed to construct pointed tool")
    return op.Shape()


def _interior_tie(shape, inst, depth, groups, row):
    """A distance tie on the outer plane is usable only with a second interior witness."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.gp import gp_Pnt
    from .step_wall_distance import _compound, _segment

    def on(faces, point):
        q = BRepExtrema_DistShapeShape(BRepBuilderAPI_MakeVertex(gp_Pnt(*point)).Vertex(), _compound(faces))
        return q.IsDone() and q.NbSolution() and q.Value() < 1e-7

    a, b = row["from_mm"], row["to_mm"]
    for offset in (depth/2, -depth/2, depth/100, -depth/100):
        u, v = [tuple(x+n*offset for x, n in zip(p, inst.normal)) for p in (a, b)]
        if (on(groups["straight"], u) and on(groups["other"], v)
                and _segment(shape, u, v) == "inside_sample_no_crossing"):
            row.update(from_mm=u, to_mm=v, segment="inside_sample_no_crossing", axial_tie_shift_mm=offset)
            return


def _walls(shape, inst, radius, depth, tip):
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_IN, TopAbs_OUT
    from OCP.gp import gp_Pnt
    from .step_wall_distance import _distances, _split

    groups = _split(shape, inst.xyz, _point(inst, depth), radius, _point(inst, depth+tip) if tip else None)
    if not groups:
        raise ValueError("unresolved bore rims or termination")
    beyond = gp_Pnt(*_point(inst, depth+tip+.0001))
    if BRepClass3d_SolidClassifier(shape, beyond, 1e-7).State() != (TopAbs_IN if tip else TopAbs_OUT):
        raise ValueError("exit or blind bottom differs from specification")
    sources = {"straight": groups["straight"]}
    areas = {"straight": 2*math.pi*radius*depth}
    if tip:
        sources["tip"] = groups["tip"]
        areas["tip"] = math.pi*radius*math.hypot(radius, tip)
    for key, faces in sources.items():
        props = GProp_GProps()
        area = 0.
        for face in faces:
            BRepGProp.SurfaceProperties_s(face, props)
            area += props.Mass()
        if not math.isclose(area, areas[key], abs_tol=1e-6, rel_tol=1e-7):
            raise ValueError("incomplete bore surface")
    walls = _distances(shape, sources, groups["other"])
    if not walls:
        raise ValueError("cannot measure neighboring surfaces")
    if walls["straight"]["segment"] != "inside_sample_no_crossing":
        _interior_tie(shape, inst, depth, groups, walls["straight"])
    return walls


def trial_bore_growth(data, part, group, indices, diameter_mm):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    model = resolve_part(part)
    hole, = [h for h in model.holes if h.name == group]
    if (hole.type != "simple" or hole.cbore or hole.csink or hole.slot or hole.intermediate_recesses
            or hole.drill_point_exit_depth is not None or (not hole.through and not hole.drill_point_depth)):
        raise ValueError("expected a plain through hole or a pointed blind hole")
    sites = {i.index: i for i in hole.instances}
    if (not 1 <= len(indices) <= 16 or len(set(indices)) != len(indices) or not set(indices) <= sites.keys()
            or not hole.drill < diameter_mm <= 1e4):
        raise ValueError("expected unique bore indices and a larger diameter")
    old, new = hole.drill/2, diameter_mm/2
    depth = hole.depth
    tip = 0. if hole.through else hole.drill_point_depth
    new_tip = tip*new/old
    expected = math.pi*(new**2*(depth+new_tip/3)-old**2*(depth+tip/3))
    shape = _read(data)
    rows = []
    for i in indices:
        inst = sites[i]
        before = _walls(shape, inst, old, depth, tip)
        if _common(shape, _tool(inst, old, depth, tip)) > 1e-7:
            raise ValueError("nominal bore contains material")
        rows.append(dict(index=i, entry_mm=inst.xyz, original=before))
    for row in rows:
        inst = sites[row["index"]]
        op = BRepAlgoAPI_Cut(shape, _tool(inst, new, depth, new_tip))
        if not op.IsDone():
            raise ValueError("bore cut failed")
        solids = TopExp_Explorer(op.Shape(), TopAbs_SOLID)
        if not solids.More():
            raise ValueError("empty result")
        result = _require_solid(solids.Current())
        solids.Next()
        if solids.More():
            raise ValueError("split solid")
        removed = _volume(shape)-_volume(result)
        if removed <= 0 or not math.isclose(removed, expected, rel_tol=1e-7, abs_tol=1e-6):
            raise ValueError("removed volume differs from a complete concentric enlargement")
        row.update(removed_mm3=removed)
        shape = result
    # All neighboring trial bores must be in place before measuring the final walls.
    for row in rows:
        row["trial"] = _walls(shape, sites[row["index"]], new, depth, new_tip)
    verified = all(w["segment"] == "inside_sample_no_crossing"
                   for row in rows for stage in ("original", "trial") for w in row[stage].values())
    return shape, dict(status="measured" if verified else "hold", step_sha256=hashlib.sha256(data).hexdigest(),
                       group=group, original_diameter_mm=hole.drill, trial_diameter_mm=diameter_mm,
                       straight_mm=depth, tip_mm=new_tip, expected_removed_per_bore_mm3=expected,
                       sites=rows, production_release=False, native_verified=False)
