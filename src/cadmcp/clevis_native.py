"""Offline SolidWorks plans and independent replay for the twin-lug bracket."""
from collections import Counter
import math
from pathlib import Path

from .adapters.solidworks.clevis import decorated_clevis_ops
from .ir import DrawingSpec, PartSpec
from .ir.clevis import _dimensions, clevis_spec, corrected_clevis, is_clevis
from .ir.resolve import ResolvedPart, resolve_part
from .rules import check_part, summarize

__all__ = ["clevis_spec", "is_clevis", "corrected_clevis", "decorated_clevis_ops", "resolve_clevis",
           "compile_clevis", "replay_clevis", "clevis_drawing"]


def resolve_clevis(spec: PartSpec) -> ResolvedPart:
    """Require an exact bracket recipe before using the standard resolver."""
    _dimensions(spec)
    return resolve_part(spec)


def _operations(spec, part):
    from .adapters.solidworks.compile import compile_part

    return [op.to_dict() for op in compile_part(spec, part, holes_via="cut")]


def _blank(outline, depth):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec
    from .learn.step_pair import _require_solid

    polygon = BRepBuilderAPI_MakePolygon()
    for x, y in outline:
        polygon.Add(gp_Pnt(x, y, 0.))
    polygon.Close()
    face = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
    return _require_solid(BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., depth)).Shape())


def replay_clevis(ops):
    """Replay the emitted profiles and actual feature order without reading the input spec."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from .expr import evaluate
    from .learn.channel_export import _finish, _solid
    from .learn.slot_bridge import _box
    from .learn.step_access import _cylinder
    from .learn.step_change import _cut_shape
    from .learn.step_pair import _bounds

    stream = iter(op if isinstance(op, dict) else op.to_dict() for op in ops)

    def take(code, **fields):
        op = next(stream, None)
        if (not op or op["op"] != code
                or any(op["args"].get(k) != v for k, v in fields.items())):
            raise ValueError(f"expected clevis operation {code} {fields}")
        return op["args"]

    take("new_document", kind="part")
    take("set_units", system="MMGS")
    variables = {}
    for _ in range(16):
        a = take("add_global_variable")
        lhs, _, rhs = a["equation"].partition("=")
        if lhs.strip() != f'"{a["name"]}"' or a["name"] in variables:
            raise ValueError("invalid or duplicate clevis global")
        variables[a["name"]] = float(rhs)

    def driven(equation, expected):
        if not equation or not math.isclose(evaluate(equation.replace('"', ''), variables),
                                             expected, abs_tol=1e-5, rel_tol=0):
            raise ValueError("clevis equation does not restore the machining dimension")

    take("set_material")
    take("set_custom_properties")
    take("sketch_on_plane", sketch="SK_Base", plane="Front Plane")
    outline = take("sketch_polyline_closed", sketch="SK_Base")["points"]
    profile = take("dimension_profile", sketch="SK_Base", required=True)
    linked = profile.get("expected_linked_dimensions")
    if len(profile["dims"]) != 12 or linked != {d["name"]: d["value"] for d in profile["dims"]}:
        raise ValueError("missing base dimension verification")
    for dimension in profile["dims"]:
        driven(dimension.get("link"), dimension["value"])
    base = take("extrude_boss", feature="Base", sketch="SK_Base", verify_depth=True, depth_equation='"Foot"')
    driven(base["depth_equation"], base["depth"])
    body = _blank(outline, base["depth"])
    for name in ("EarLeft", "EarRight", "Fork", "Mounts", "Mounts_CB", "Axle"):
        sk = "SK_"+name
        axis = 0 if name == "Axle" else 2
        face = take("sketch_on_face", sketch=sk, face="right" if axis == 0 else "top", verify_entry=True)
        plane, direction = face["plane_coord"], face["ray_dir"]
        if (tuple(direction) != ((-1, 0, 0) if axis == 0 else (0, 0, -1))
                or abs(face["ray_from"][axis]-plane-.5) > 1e-7):
            raise ValueError("wrong clevis sketch direction or entry")
        if name in ("EarLeft", "EarRight", "Fork"):
            rect = take("sketch_center_rectangle", sketch=sk)
            x, y = rect["center"]
            u, v = rect["width"]/2, rect["height"]/2
            if name == "Fork":
                cut = take("extrude_cut", feature=name, sketch=sk, end="blind")
                tool = _box(x-u, x+u, y-v, y+v, plane-cut["depth"], plane)
                body = _solid(_cut_shape(body, tool))
            else:
                ear = take("extrude_boss", feature=name, sketch=sk, verify_depth=True, depth_equation='"Height"-"Foot"')
                driven(ear["depth_equation"], ear["depth"])
                tool = _box(x-u, x+u, y-v, y+v, plane, plane+ear["depth"])
                fuse = BRepAlgoAPI_Fuse(body, tool)
                if not fuse.IsDone():
                    raise ValueError("failed to fuse clevis ear")
                fuse.SimplifyResult()
                body = _solid(fuse.Shape())
        else:
            holes = take("sketch_circles", sketch=sk)
            blind = name == "Mounts_CB"
            cut = take("extrude_cut", feature=name, sketch=sk, end="blind" if blind else "through_all")
            if cut.get("draft_deg") or len(holes["points"]) != (1 if axis == 0 else 2):
                raise ValueError("unexpected clevis hole count or draft")
            depth = cut["depth"] if blind else plane-_bounds(body)[0][axis]+1.
            for point in holes["points"]:
                if abs(point[axis]-plane) > 1e-7:
                    raise ValueError("hole is not on its machining face")
                tool = _cylinder(point, direction, holes["diameter"]/2, 0., depth)
                body = _solid(_cut_shape(body, tool))
    edges = take("select_edges_at", exact=True, required=True)["points"]
    chamfer = take("chamfer", feature="EarTips", required=True)
    if len(edges) != 4:
        raise ValueError("missing lug tip edge")
    body = _finish(body, dict(type="chamfer", size=chamfer["size"], edge_points=list(map(tuple, edges))))
    for code in ("coordinate_system", "ref_plane_coincident", "ref_plane_coincident", "rebuild",
                 "collect_feature_errors", "measure_mass", "save_as"):
        take(code)
    if next(stream, None) is not None:
        raise ValueError("unexpected operation after clevis save")
    return body


def clevis_drawing(spec: PartSpec) -> DrawingSpec:
    """A-A cuts both mount shoulders. The right projection shows the pin opening."""
    _dimensions(spec)
    return DrawingSpec(
        name=spec.name+"_Review", model=spec.name, sheet="A3",
        sections=[dict(view="front", through=["Mounts"], kind="full", label="A")],
        title_block=dict(designer="AI", revision="TRIAL", Quantity="1"),
        notes=["仅供几何评审，禁止加工、采购及试载。",
               "底座厚 [[=Foot]]，四角 C[[=Corner]]。中槽贯穿底座全宽，槽底距贴合面 [[=Web]]。",
               "双耳居中，单耳厚 [[=Ear]]、宽 [[=EarWidth]]，净距 [[=Gap]]，耳顶四处 C[[=Tip]]。",
               "安装孔距 [[=Pitch]]。销孔同轴贯穿双耳，轴心距贴合面 [[=AxisZ]]。",
               "材料、表面处理及配合公差待核。"]).for_ai()


def _drawing_preflight(spec, part):
    from .adapters.solidworks.compile import compile_model_drawing
    from .detailing import check_drawing, plan_part_drawing
    from .section import section_scope

    drawing = clevis_drawing(spec)
    plan = plan_part_drawing(drawing, part, frame_left_mm=25.)
    plan.name = drawing.name
    checks = summarize(check_drawing(plan))
    scope = section_scope(part, plan.sections)
    ops = compile_model_drawing(plan, Path(spec.name+".SLDPRT"), part, {}, "cut")
    leaders = {op.args["ref"]: op.args["text"] for op in ops if op.op == "leader_note"}
    counts = dict(Counter(op.op for op in ops))
    props, = (op.args["properties"] for op in ops if op.op == "set_custom_properties")
    export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
    if (not checks["passed"] or counts.get("section_cut") != 1
            or not {"Mounts", "Axle", "Fork", "EarLeft", "EarRight", "EarTips"} <= leaders.keys()
            or {h["index"] for h in scope["cuts"][0]["axial_counterbores"]} != {0, 1}
            or props.get("DesignedBy") != "AI" or props.get("PartNo") != spec.part_no
            or not export.get("reopen_saved") or not export.get("required")
            or export.get("expected_notes") != list(plan.notes)):
        raise ValueError("incomplete clevis drawing plan")
    return drawing.planning_payload(), dict(
        status="compiled", operations=counts, designer=props["DesignedBy"], views=[v.type for v in plan.views],
        dimensions=len(plan.dims), leaders=leaders, section_scope=scope, checks=checks, notes=plan.notes,
        native_executed=False, pdf_verified=False, production_release=False)


def compile_clevis(spec: PartSpec) -> dict:
    """Compare the operation replay with a separately constructed nominal body."""
    from .learn.clevis_body import make_clevis
    from .learn.step_change import _difference
    from .learn.step_pair import _bounds, _volume

    part = resolve_clevis(spec)
    checks = summarize(check_part(part))
    if not checks["passed"]:
        raise ValueError(f"invalid clevis: {checks['findings']}")
    ops = _operations(spec, part)
    replay = replay_clevis(ops)
    diff = _difference(make_clevis(**_dimensions(spec)), replay)
    if not diff["same_solid"] or not math.isclose(part.volume_mm3, _volume(replay), rel_tol=1e-9, abs_tol=1e-6):
        raise ValueError("SolidWorks operation replay differs from nominal clevis")
    sheet, planning = _drawing_preflight(spec, part)
    return dict(part=spec.model_dump(mode="json"), drawing=sheet, drawing_preflight=planning,
                operations=ops, volume_mm3=part.volume_mm3,
                mass_kg=part.mass_kg, bounds_mm=_bounds(replay), checks=checks, difference=diff,
                native_executed=False, production_release=False)
