"""SolidWorks 编译器：ResolvedPart → NativeOp 列表。

约定：IR 坐标系 = SW 模型坐标系；IR 的 XY 草图面 = SW "Front Plane"（前视基准面，法向 +Z）。
所有长度在计划中为 mm，执行器负责换算为 SW API 的米/弧度。
参数化：spec.parameters → 全局变量；尺寸通过方程式链接到全局变量，模型在 SW 里仍可手工改参。
"""
from __future__ import annotations

from dataclasses import replace
from math import atan2, degrees, isclose, sqrt
from pathlib import Path
import re

from ...annotation_refs import planned_general_surface_finish
from ...detailing import VIEW_AXES, dim_text_pos, gtol_frame_pos, pilot_note_plan, reverse_callout_rim, slot_note_plan
from ...drawing_quality import ASSEMBLY_FRAME_LEFT
from ...errors import CAPABILITY_UNSUPPORTED, SPEC_INVALID, CadError
from ...expr import names_in

from ...ir.assembly_resolve import editable_mates, euler_xyz, placement_datum_name, placement_frames, placement_order, ref_frame, same_frame
from ...ir.drawing import sheet_template_key
from ...ir.part import PartSpec, parameterized_coordinate_references
from ...ir.resolve import ResolvedPart, face_point, shaft_thread_points, sheet_metal_open_section
from ...native_bom import classified_properties, part_bom_kind
from ...pdf_delivery import drawing_print_views
from ..native import NativeOp, to_sw_equation
from .plate import MARKER as PLATE_MARKER, control_datum, control_metadata
from .shaft import MARKER, controlled_shaft, marker_value

HOLE_TYPE = {"tapped": "swWzdTap", "counterbore": "swWzdCounterBore",
             "countersink": "swWzdCounterSink", "clearance": "swWzdHole", "simple": "swWzdHole"}
FACE_RAY = {  # 从外部沿法向反方向打射线选面
    "top": ((0, 0, 1), (0, 0, -1)), "bottom": ((0, 0, -1), (0, 0, 1)),
    "front": ((0, -1, 0), (0, 1, 0)), "back": ((0, 1, 0), (0, -1, 0)),
    "left": ((-1, 0, 0), (1, 0, 0)), "right": ((1, 0, 0), (-1, 0, 0)),
}


def _profile_ops(pr, sketch: str) -> list[NativeOp]:
    d = pr.data
    if pr.shape == "rect":
        args = {"sketch": sketch, "center": d["center"], "width": d["width"], "height": d["height"]}
        if d["corner_radius"] > 0:
            return [NativeOp("sketch_rounded_rectangle", {**args, "radius": d["corner_radius"]})]
        return [NativeOp("sketch_center_rectangle", args)]
    if pr.shape == "circle":
        return [NativeOp("sketch_circle", {"sketch": sketch, "center": d["center"], "diameter": d["diameter"]})]
    if pr.shape == "slot":
        return [NativeOp("sketch_slot", {"sketch": sketch, **d})]
    return [NativeOp("sketch_polyline_closed", {"sketch": sketch, "points": d["points"]})]


def _face_sketch(face: str, box, sketch: str, at: float | None = None, uv=(None, None)) -> NativeOp:
    """在面上开草图。射线从面外 0.5mm、目标位置处沿法向反方向打入：
    外表面和非外表面（台阶面、L 形内侧面，用 at 指定）都能选中正确的面。"""
    from ...ir.resolve import face_plane
    n = FACE_RAY[face][0]
    if uv[0] is None:
        lo = {"top": (box.xmin, box.ymin), "bottom": (box.xmin, box.ymin), "front": (box.xmin, box.zmin),
              "back": (box.xmin, box.zmin), "left": (box.ymin, box.zmin), "right": (box.ymin, box.zmin)}[face]
        hi = {"top": (box.xmax, box.ymax), "bottom": (box.xmax, box.ymax), "front": (box.xmax, box.zmax),
              "back": (box.xmax, box.zmax), "left": (box.ymax, box.zmax), "right": (box.ymax, box.zmax)}[face]
        uv = ((lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2)
    pt = face_point(face, uv, box, at)
    start = tuple(pt[i] + n[i] * 0.5 for i in range(3))
    return NativeOp("sketch_on_face", {"sketch": sketch, "face": face, "ray_from": start, "ray_dir": FACE_RAY[face][1],
                                       "bbox": [box.xmin, box.xmax, box.ymin, box.ymax, box.zmin, box.zmax],
                                       "plane_coord": face_plane(face, box, at)},
                    "在目标位置附近沿法向打射线选面，不依赖面 ID；面内坐标经 ModelToSketchTransform 换算")


AXIS_PLANE = {"z": "Front Plane", "x": "Right Plane", "y": "Top Plane"}  # 草图平面法向 = 拉伸方向


def _section_loops(body: dict) -> tuple[list[list[list[float]]], list[tuple[list[float], float]]]:
    """杆件/板件截面（3D 点，位于过原点、法向为杆件轴的平面上）：返回 (闭合折线列表, 圆列表)。"""
    a = body["axis"] if body["kind"] == "member" else body["normal"]
    ia = "xyz".index(a)
    box = body["box"]
    if body["kind"] == "member":
        h_ax = body["height_axis"]
        o_ax = next(x for x in "xyz" if x not in (a, h_ax))
    else:
        h_ax, o_ax = [x for x in "xyz" if x != a]
    ih, io = "xyz".index(h_ax), "xyz".index(o_ax)
    h0, h1 = box[2 * ih], box[2 * ih + 1]
    o0, o1 = box[2 * io], box[2 * io + 1]

    def P(hv, ov):
        pt = [0.0, 0.0, 0.0]
        pt[ia], pt[ih], pt[io] = 0.0, hv, ov
        return pt

    def rect(a0, a1, b0, b1):
        return [P(a0, b0), P(a1, b0), P(a1, b1), P(a0, b1)]

    sec = body.get("section")
    if sec is None or sec["kind"] == "FB":
        return [rect(h0, h1, o0, o1)], []
    k, t = sec["kind"], sec["t"]
    if k in ("SHS", "RHS"):
        return [rect(h0, h1, o0, o1), rect(h0 + t, h1 - t, o0 + t, o1 - t)], []
    if k == "CHS":
        c = P((h0 + h1) / 2, (o0 + o1) / 2)
        return [], [(c, sec["h"]), (c, sec["h"] - 2 * t)]
    if k == "L":  # 角钢：内角在 (h0, o0)，两肢沿 +h、+o
        return [[P(h0, o0), P(h1, o0), P(h1, o0 + t), P(h0 + t, o0 + t), P(h0 + t, o1), P(h0, o1)]], []
    from ...ir.weldment import CHANNEL, IBEAM
    if k == "C":  # 槽钢：腹板在 o0 侧，开口朝 +o
        d, tf = CHANNEL[sec["code"]][2], CHANNEL[sec["code"]][3]
        return [[P(h0, o0), P(h0, o1), P(h0 + tf, o1), P(h0 + tf, o0 + d), P(h1 - tf, o0 + d), P(h1 - tf, o1),
                 P(h1, o1), P(h1, o0)]], []
    d, tf = IBEAM[sec["code"]][2], IBEAM[sec["code"]][3]  # 工字钢
    om = (o0 + o1) / 2
    return [[P(h0, o0), P(h0, o1), P(h0 + tf, o1), P(h0 + tf, om + d / 2), P(h1 - tf, om + d / 2), P(h1 - tf, o1),
             P(h1, o1), P(h1, o0), P(h1 - tf, o0), P(h1 - tf, om - d / 2), P(h0 + tf, om - d / 2), P(h0 + tf, o0)]], []


def weldment_ops(p: ResolvedPart) -> list[NativeOp]:
    """焊接件：多实体零件。每个杆件/板件在垂直于其轴的基准面上画截面，带起始偏移拉伸、不合并；
    之后插入焊件特征（SW 自动生成切割清单）。焊缝以焊缝符号/技术要求表达，不建焊缝实体。"""
    ops = [NativeOp("insert_weldment", {}, "FeatureManager.InsertWeldmentFeature：多实体 + 切割清单")]
    for body in p.weld_bodies:
        a = body["axis"] if body["kind"] == "member" else body["normal"]
        ia = "xyz".index(a)
        lo, hi = body["box"][2 * ia], body["box"][2 * ia + 1]
        sk = f"SK_{body['name']}"
        loops, circles = _section_loops(body)
        ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": AXIS_PLANE[a]}))
        for loop in loops:
            ops.append(NativeOp("sketch_polyline_3d", {"sketch": sk, "points": loop}))
        for c, dia in circles:
            ops.append(NativeOp("sketch_circle_3d", {"sketch": sk, "center": c, "diameter": dia}))
        ops.append(NativeOp("extrude_body", {"feature": body["name"], "sketch": sk, "start_offset": lo,
                                             "depth": hi - lo},
                            "FeatureExtrusion3 Merge=False，起始偏移到杆件端面"))
    # 切割清单属性：杆件是拉伸实体（非结构构件），SW 不会自动算 LENGTH，按方案写入各切割清单项
    rows = []
    for r in p.cut_list:
        props = {"Description": r["spec"], "MATERIAL": p.material, "规格": r["spec"]}
        if r["kind"] == "member":
            props.update(LENGTH=f"{r['length_mm']:g}", 下料长度=f"{r['length_mm']:g}", 端部="两端平切 90°")
        else:
            props.update(LENGTH="×".join(f"{v:g}" for v in r["size_mm"]), 板厚=r["spec"].split("t")[-1])
        rows.append({"bodies": list(r["bodies"]), "props": props})
    ops.append(NativeOp("cut_list_properties", {"rows": rows},
                        "UpdateCutList → 各 CutListFolder 的 CustomPropertyManager 写 Description/LENGTH/MATERIAL"))
    welds = p.welds
    if welds:
        ops.append(NativeOp("set_custom_properties", {"properties": {
            "WeldCount": str(len(welds)), "WeldLength": f"{sum(w['length'] for w in welds):.0f}",
            "WeldSizes": ",".join(f"K{k:g}" for k in sorted({w['size'] for w in welds}))}}))
    return ops


def _check_tube_drives(spec, holes_via):
    """Rounded tube sketches and side cuts are drawn to size, without equation links."""
    pocket, *holes = spec.features  # validated by tube_volume
    if holes_via != "cut" and holes:
        raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks tube wall holes require holes_via='cut'")
    if not spec.parameters:
        return
    profiles = (spec.base.profile, pocket.profile)
    values = [v for pr in profiles for v in (pr.width, pr.height, pr.corner_radius, *pr.center)]
    for f in holes:
        values.extend((f.size, f.depth))
        values.extend(v for xy in (*f.positions, *f.position_overrides.values()) for v in xy)
        if f.pattern:
            for v in f.pattern.model_dump(exclude={"kind"}).values():
                values.extend(v if isinstance(v, (tuple, list)) else (v,))
    if any(isinstance(v, str) and names_in(v) & spec.parameters.keys() for v in values):
        raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks tube stock only supports a driven length; "
                       "use fixed section dimensions and wall holes")


def compile_part(spec: PartSpec, p: ResolvedPart, template: str = "", holes_via: str = "cut") -> list[NativeOp]:
    def _end(h) -> str:
        # 钣金翻边上的"通孔"只穿板厚：through_all 会连对面翻边一起打穿；焊接板同理（不能打到下面的杆件）
        if p.base_type == "sheet_metal" and h.face not in ("top", "bottom") or p.base_type == "weldment":
            return "blind"
        return "through_all" if h.through else "blind"

    ops: list[NativeOp] = [
        NativeOp("new_document", {"kind": "part", "template": template}),
        NativeOp("set_units", {"system": "MMGS"}),
    ]
    for name, expr in spec.parameters.items():
        ops.append(NativeOp("add_global_variable", {"name": name, "equation": f'"{name}" = {to_sw_equation(expr)}'}))
    material = {"database": "company_materials", "name": p.material}
    if spec.material_density_kg_m3 is not None:
        material["density_kg_m3"] = p.density
    ops.append(NativeOp("set_material", material))
    native_shaft = controlled_shaft(p)
    props = {"PartNo": p.part_no, "Description": p.title, "Material": p.material,
             "SurfaceTreatment": p.surface_treatment or "", "Category": p.category,
             **classified_properties(p.properties, part_bom_kind(p.category))}
    if native_shaft:
        props[MARKER] = marker_value(p)
    locating_datum = control_datum(p, holes_via)
    from . import plate_links

    links = plate_links.planned(spec, p, locating_datum)
    if locating_datum is not None:
        props[PLATE_MARKER] = control_metadata(p, locating_datum, links)
    ops.append(NativeOp("set_custom_properties", {"properties": props}))

    base = spec.base
    tube = p.tube_stock
    if p.base_type == "extrude":
        ops.append(NativeOp("sketch_on_plane", {"sketch": "SK_Base", "plane": "Front Plane"}))
        equation = to_sw_equation(base.thickness)
        if tube:
            _check_tube_drives(spec, holes_via)
            # Four lines and four arcs have no centre point. A length dimension on
            # a tangent line would drive W - 2R to W and distort the tube section.
            ops += _profile_ops(p.profile, "SK_Base")
            if '"' not in equation:
                equation = None  # Leave the native extrusion depth editable.
        else:
            ops += _base_profile_ops(p.profile, base)
            if links:
                ops[-1].args["required"] = True
        ops.append(NativeOp("extrude_boss", {"feature": "Base", "sketch": "SK_Base", "depth": p.thickness,
                                             "depth_equation": equation,
                                             **({"verify_depth": True} if tube and equation else {})}))
    elif p.base_type == "shaft":
        ops.append(NativeOp("sketch_on_plane", {"sketch": "SK_Shaft", "plane": "Right Plane"}))
        if native_shaft:
            ops.append(NativeOp("driving_shaft_profile", {"steps": p.shaft_steps}))
        else:
            ops.append(NativeOp("sketch_shaft_half_profile", {"sketch": "SK_Shaft", "steps": p.shaft_steps,
                                                               "axis": "Z", "chamfer": p.shaft_chamfer,
                                                               **({"end_tapers": p.shaft_end_tapers} if p.shaft_end_tapers else {})}))
        ops.append(NativeOp("revolve", {"feature": "Base", "sketch": "SK_Shaft", "angle": 360}))
        for h in p.end_holes:  # 轴端螺孔：攻丝底孔切除 + 孔口圆边上的内螺纹装饰线
            sk = f"SK_{h['name']}"
            ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": "Front Plane"}))
            ops.append(NativeOp("sketch_circle", {"sketch": sk, "center": [0, 0], "diameter": h["tap"]}))
            ops.append(NativeOp("keyway_cut", {"feature": h["name"], "sketch": sk, "start_offset": h["z0"],
                                               "depth": h["drill"], "flip": False}, "底孔（平底；实际钻尖 118°）"))
            zm = 0.0 if h["side"] == "start" else h["z1"]
            ops.append(NativeOp("cosmetic_thread", {"feature": h["name"] + "_THR", "size": h["size"], "depth": h["depth"],
                                                    "edge_pts": [[h["tap"] / 2, 0, zm]], "diameter": h["d"],
                                                    "external": False, "tol": h["callout"].split("-")[1].split("↓")[0]},
                                "孔口圆边 → 内螺纹装饰线（失败不影响几何）"))
        for h in p.cross_holes:  # 径向横孔：view 向 = Right Plane(YZ) 画圆沿 ±X 切（主视图 *Right 从 +X 看，盲孔从 +X 钻入）；
            # vertical = Top Plane(XZ) 画圆沿 ±Y 切（主视图 −Y 朝上，盲孔从 −Y 钻入）
            R = h["D"] / 2
            vert = h["dir"] == "vertical"
            halves = [("", False), ("_B", True)] if h["through"] else [("", vert)]
            for suf, flip in halves:
                sk = f"SK_{h['name']}{suf}"
                ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": "Top Plane" if vert else "Right Plane"}))
                ops.append(NativeOp("sketch_circle_3d", {"sketch": sk, "center": [0, 0, h["z"]], "diameter": h["hole"]}))
                if h["through"]:
                    ops.append(NativeOp("keyway_cut", {"feature": h["name"] + suf, "sketch": sk, "start_offset": 0,
                                                       "depth": R + 1, "flip": flip}, f"{h['callout']}：自轴线向{'−' if flip else '+'}X 切穿"))
                else:
                    ops.append(NativeOp("keyway_cut", {"feature": h["name"], "sketch": sk, "start_offset": R - h["drill"],
                                                       "depth": h["drill"] + 1, "flip": flip},
                                        f"{h['callout']}：草图面在孔底（平底），向{'−Y' if vert else '+X'}切出轴表面"))
            if h["thread"]:
                rh = h["hole"] / 2
                q = round((R * R - rh * rh) ** 0.5, 4)
                ops.append(NativeOp("cosmetic_thread", {"feature": h["name"] + "_THR", "size": h["thread"]["size"],
                                                        "depth": h["D"] if h["through"] else h["depth"],
                                                        "edge_pts": [[rh, -q, h["z"]] if vert else [q, rh, h["z"]]],
                                                        "diameter": h["thread"]["d"], "external": False,
                                                        "tol": h["thread"]["tol"]}, "孔口边 → 内螺纹装饰线（失败不影响几何）"))
        if p.shoulder_fillets:  # 轴肩圆角：按轴肩根部圆边上的点选边（小端外圆与轴肩面的交线）
            ops.append(NativeOp("select_edges_at", {"points": [[sf["r"], 0, sf["z"]] for sf in p.shoulder_fillets]},
                                "SelectByID2(EDGE, 模型坐标点) 逐个追加"))
            ops.append(NativeOp("fillet", {"feature": "ShoulderFillet", "size": p.shoulder_fillets[0]["R"]}))
        for fh in p.flange_holes:  # 法兰均布孔：Front Plane(XY) 分布圆上画圆，从法兰段 z0 切到 z1
            sk = f"SK_{fh['name']}"
            ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": "Front Plane"}))
            ops.append(NativeOp("sketch_circles", {"sketch": sk, "points": [list(q) for q in fh["pts"]], "diameter": fh["d"]}))
            ops.append(NativeOp("keyway_cut", {"feature": fh["name"], "sketch": sk, "start_offset": fh["z0"],
                                               "depth": fh["z1"] - fh["z0"], "flip": False}, f"{fh['callout']}：贯穿法兰段"))
        for b in p.shaft_bores:
            sk = f"SK_{b['name']}"
            if b["through"]:
                ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": "Front Plane"}))
                if native_shaft:
                    ops.append(NativeOp("sketch_circles", {"sketch": sk, "points": [[0, 0, 0]], "diameter": b["d"]}))
                    ops.append(NativeOp("hole_sketch_dimensions", {"sketch": sk, "diameter": b["d"]}))
                else:
                    ops.append(NativeOp("sketch_circle", {"sketch": sk, "center": [0, 0], "diameter": b["d"]}))
                ops.append(NativeOp("extrude_cut", {"feature": b["name"], "sketch": sk, "end": "through_all",
                                                   "depth": b["z1"] - b["z0"]}))
            else:
                z0, z1, radius = b["z0"], b["z1"], b["d"] / 2
                ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": "Right Plane"}))
                profile = next((f["bore_profile"] for f in p.shaft_features if "bore_profile" in f), None)
                contour = profile or [(z0, radius), (z1, radius)]
                z0 = contour[0][0]
                ops.append(NativeOp("sketch_polyline_3d", {"sketch": sk,
                    "points": [[0, 0, z0], *[[0, r, z] for z, r in contour], [0, 0, z1]],
                    **({"exact": True} if profile else {}),
                    "centerline": [[0, 0, z0 - 1], [0, 0, z1 + 1]]}))
                ops.append(NativeOp("revolve", {"feature": b["name"], "sketch": sk, "angle": 360, "cut": True},
                                    "沿轴向区间旋转切除内孔"))
            if b.get("kw"):  # 轮毂键槽在 −Y（SW 轴类主视图 *Right 转 180° 后 −Y 朝上）
                k = b["kw"]
                hw = k["width"] / 2
                ops.append(NativeOp("sketch_on_plane", {"sketch": sk + "_KW", "plane": "Front Plane"}))
                ops.append(NativeOp("sketch_polyline_closed", {"sketch": sk + "_KW", "points": [
                    [-hw, 0], [hw, 0], [hw, -k["top"]], [-hw, -k["top"]]]}))
                ops.append(NativeOp("keyway_cut", {"feature": k["name"], "sketch": sk + "_KW", "start_offset": b["z0"],
                                                   "depth": b["z1"] - b["z0"], "flip": False}, "轮毂键槽：贯通孔长"))
            if b.get("spl"):  # 内花键：Front Plane 画截面折线（键槽到大径），贯通孔长切除
                ops.append(NativeOp("sketch_on_plane", {"sketch": sk + "_SPL", "plane": "Front Plane"}))
                ops.append(NativeOp("sketch_polyline_closed", {"sketch": sk + "_SPL", "points": b["spl"]["points"]}))
                ops.append(NativeOp("keyway_cut", {"feature": b["spl"]["name"], "sketch": sk + "_SPL",
                                                   "start_offset": b["z0"], "depth": b["z1"] - b["z0"], "flip": False},
                                    "内花键：贯通孔长"))
        for f in p.shaft_features:
            sk = f"SK_{f['name']}"
            if f["kind"] == "opposed_flats":
                ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": "Front Plane"}))
                reach, half = f["d"]/2 + 1, f["across"]/2
                swap = f.get("normal") == "x"  # 削边定位销的平面法向是 X，扳手平面是 Y
                if "side" in f:  # 菱形销：两侧各切一个折线区域（刃带端点 → 侧尖 → 刃带端点）
                    wing, y0 = f["side"]/2, sqrt((f["d"]/2)**2 - half**2)
                    regions = [[[s * x, y, 0] for x, y in ((half, -reach), (reach, -reach), (reach, reach),
                                                           (half, reach), (half, y0), (wing, 0), (half, -y0))]
                               for s in (-1, 1)]
                else:
                    regions = [[[v, u, 0] if swap else [u, v, 0]
                                for u, v in ((-reach, lo), (reach, lo), (reach, hi), (-reach, hi))]
                               for lo, hi in ((-reach, -half), (half, reach))]
                for points in regions:
                    ops.append(NativeOp("sketch_polyline_3d", {"sketch": sk, "exact": True, "points": points}))
                ops.append(NativeOp("keyway_cut", {"feature": f["name"], "sketch": sk,
                                                   # Front Plane cut travels back towards the origin.
                                                   "start_offset": f["z1"], "depth": f["length"]}))
                continue
            if f["kind"] == "thread":  # 外螺纹：选起始端圆边 → 装饰螺纹（Metric Die），长度 = 螺纹长
                cyl_pt, _ = shaft_thread_points(p, f)
                ops.append(NativeOp("cosmetic_thread", {"feature": f["name"], "size": f["callout"].split("-")[0],
                                                        "depth": f["length"], "edge_pts": [cyl_pt], "diameter": f["d"],
                                                        "external": True, "tol": f["callout"].split("-")[-1]},
                                    "轴外螺纹装饰线（失败不影响几何）"))
                continue
            if f["kind"] in ("gear", "spline"):  # 齿轮段/花键：Front Plane(XY) 画齿廓折线 + 外圆，从 z0 起切到 z1（齿槽 = 两轮廓之间）
                ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": "Front Plane"}))
                ops.append(NativeOp("sketch_polyline_closed", {"sketch": sk, "points": f["points"]}))
                ops.append(NativeOp("sketch_circle", {"sketch": sk, "center": [0, 0], "diameter": f["d"] + 2}))
                ops.append(NativeOp("keyway_cut", {"feature": f["name"], "sketch": sk, "start_offset": f["z0"],
                                                   "depth": f["z1"] - f["z0"], "flip": False},
                                    "FeatureCut4：起始偏移 z0、深度 = 齿宽，切出全部齿槽"))
                continue
            if f["kind"] == "keyway":
                # 键槽朝向：0/180 → 在 Right Plane(YZ) 画槽形，沿 ±X 切；90/270 → Top Plane(XZ)，沿 ±Y 切
                ang = round(f["angle"]) % 360
                if ang not in (0, 90, 180, 270):
                    raise CadError(CAPABILITY_UNSUPPORTED, f"keyway {f['name']}: angle must be a multiple of 90 in v0")
                plane = "Right Plane" if ang in (0, 180) else "Top Plane"
                hw = f["width"] / 2
                ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": plane}))
                ops.append(NativeOp("sketch_slot_3d", {"sketch": sk, "end1": [0, 0, f["z0"] + hw],
                                                       "end2": [0, 0, f["z1"] - hw], "width": f["width"]}))
                ops.append(NativeOp("keyway_cut", {"feature": f["name"], "sketch": sk,
                                                   "start_offset": f["d"] / 2 - f["depth"], "depth": f["depth"] + 1,
                                                   "flip": ang in (180, 270)},
                                    "FeatureCut4：起始偏移 d/2-t1，向外切到轴表面以外"))
            else:
                r0, r1 = f["d2"] / 2, f["d"] / 2 + 1
                ops.append(NativeOp("sketch_on_plane", {"sketch": sk, "plane": "Right Plane"}))
                ops.append(NativeOp("sketch_polyline_3d", {"sketch": sk, "points": [
                    [0, r0, f["z0"]], [0, r1, f["z0"]], [0, r1, f["z1"]], [0, r0, f["z1"]]],
                    "centerline": [[0, 0, -5], [0, 0, p.bbox.zmax + 5]]}))
                ops.append(NativeOp("revolve", {"feature": f["name"], "sketch": sk, "angle": 360, "cut": True}))
    elif p.base_type == "weldment":
        ops += weldment_ops(p)
    elif p.tray is not None:
        ops += _open_tray_ops(p)
    elif section := sheet_metal_open_section(p):
        x0, x1, y0, y1 = p.profile.bbox2d
        z0 = min(bend["expect_z"][0] for bend in p.bends)
        z1 = max(bend["expect_z"][1] for bend in p.bends)
        ops.append(NativeOp("sheet_metal_open_profile", {"feature": "Base-Flange", **section, "thickness": p.thickness,
                                                        "bend_radius": p.bends[0]["radius"], "k_factor": base.k_factor,
                                                        "expected_box": [x0, y0, z0, x1, y1, z1]}))
    else:  # sheet_metal
        ops.append(NativeOp("sketch_on_plane", {"sketch": "SK_Base", "plane": "Front Plane"}))
        ops += _base_profile_ops(p.profile, base)
        ops.append(NativeOp("sheet_metal_base_flange", {"feature": "Base-Flange", "sketch": "SK_Base",
                                                        "thickness": p.thickness,
                                                        "flat_stock": not p.bends,
                                                        "bend_radius": p.bends[0]["radius"] if p.bends else p.thickness,
                                                        "k_factor": base.k_factor}))
        for i, b in enumerate(p.bends):
            ops.append(NativeOp("sheet_metal_edge_flange", {
                "feature": f"Edge-Flange{i + 1}", "edge": b["edge"], "edge_point": list(b["edge_point"]),
                "length": b["length"], "angle": b["angle"], "radius": b["radius"], "direction": b["direction"],
                "expect_z": list(b["expect_z"]) if b["expect_z"] else None, "length_type": "outer_virtual_sharp"},
                "按底板边线中点选边 → InsertSheetMetalEdgeFlange2（材料在内、外部虚拟交点长度）→ 回读包围盒核对方向/高度"))
        if p.bends:
            ops.append(NativeOp("check_body_extent", {"axis": "z", "expect": [p.bbox.zmin, p.bbox.zmax]},
                                "翻边后实体 Z 向范围应与规划包围盒一致（方向/长度类型核对）"))

    for b in p.bosses:
        sk = f"SK_{b['name']}"
        c = b["profile"].bbox2d  # 射线打在凸台自己的位置、凸台底面高度（多个凸台时不落到别的凸台顶上）
        ops.append(_face_sketch(b["face"], p.bbox, sk, b["z0"], ((c[0] + c[1]) / 2, (c[2] + c[3]) / 2)))
        ops += _profile_ops(b["profile"], sk)
        ops.append(NativeOp("extrude_boss", {"feature": b["name"], "sketch": sk, "depth": b["height"]}))
    from ...ir.recessed_plate import recessed_geometry

    recessed = (p.base_type == "extrude" and not p.bosses and p.pockets
                and recessed_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes))
    from ...pocket_corners import corner_plan

    for index, pk in enumerate(p.pockets):
        sk = f"SK_{pk['name']}"
        c = pk["profile"].bbox2d
        center = ((c[0] + c[1]) / 2, (c[2] + c[3]) / 2)
        entry = _face_sketch(pk["face"], p.bbox, sk, pk.get("at"), center)
        if recessed:
            entry.args["verify_entry"] = True
        ops.append(entry)
        ops += _profile_ops(pk["profile"], sk)
        ops.append(NativeOp("extrude_cut", {"feature": pk["name"], "sketch": sk,
                                            "end": "through_all" if pk["through"] else "blind", "depth": pk["depth"]}))
        if corners := corner_plan(p, index):
            ops.append(NativeOp("verify_pocket_corners", {"feature": pk["name"], "plan": corners}))
        if flare := pk.get("entry_flare"):
            data = pk["profile"].data
            delta = flare["offset"]
            mouth = sk + "_Entry"
            # The center ray now hits the bottom. Require a face on the original stock plane.
            entry = _face_sketch(pk["face"], p.bbox, mouth, pk["at"], center)
            entry.args["verify_entry"] = True
            ops.append(entry)
            ops.append(NativeOp("sketch_rounded_rectangle", {
                "sketch": mouth, "center": center, "width": data["width"] + 2 * delta,
                "height": data["height"] + 2 * delta, "radius": data["corner_radius"] + delta}))
            ops.append(NativeOp("extrude_cut", {"feature": pk["name"] + "_Entry", "sketch": mouth,
                                                "end": "blind", "depth": flare["depth"],
                                                "draft_deg": degrees(atan2(delta, flare["depth"]))}))
    explicit_pilots = {f.name for f in spec.features
                       if f.feature == "hole" and f.has_explicit_pilot()}
    from ...ir.opposed_seats import opposed_seats
    from .floor_seat import on_floor

    seat_pairs = opposed_seats(p.holes, p.thickness) if p.thickness else {}
    already_drilled = set()
    for h in p.holes:
        sk = f"SK_{h.name}"
        if h.name in explicit_pilots and holes_via != "cut":
            raise CadError(CAPABILITY_UNSUPPORTED, f"{h.name}: explicit pilot diameter requires cut-based holes")
        if h.type == "tapped" and "×" in h.size_label and holes_via != "cut":
            raise CadError(CAPABILITY_UNSUPPORTED, f"{h.name}: explicit fine pitch requires cut-based holes")
        uv0 = h.instances[0].uv
        stock = h.sheet_base_box or p.bbox
        if h.drill_point_depth and holes_via != "cut":
            raise CadError(CAPABILITY_UNSUPPORTED, f"{h.name}: drill points require SolidWorks cut-based holes")
        if h.slot:
            if h.drill_point_depth and not isclose(h.slot["angle"] % 90, 0, abs_tol=1e-10):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{h.name}: V-bottom slots require an axis-aligned slot")
            # After the wide cuts, the ray through a slot centre reaches the
            # common shoulder, not the original top of the stock.
            plane = stock.zmax - p.pockets[0]["depth"] if recessed else h.at
            entry = _face_sketch(h.face, stock, sk, plane, uv0)
            if recessed:
                entry.args["verify_entry"] = True
            ops.append(entry)
            pairs = []
            for inst in h.instances:
                a, b, _ = h.capsule(inst)
                ops.append(NativeOp("sketch_slot_uv", {"sketch": sk, "end1": a, "end2": b, "width": h.slot["width"]}))
                if h.drill_point_depth:
                    ends = (face_point(h.face, uv, stock, h.at) for uv in (a, b))
                    pairs.append([[c - h.depth * n for c, n in zip(end, inst.normal, strict=True)] for end in ends])
            ops.append(NativeOp("extrude_cut", {"feature": h.name, "sketch": sk,
                                                "end": _end(h), "depth": h.depth}))
            if pairs:
                ops.append(NativeOp("slot_points", {"feature": h.name, "pairs": pairs, "normal": h.instances[0].normal,
                                                    "diameter": h.drill, "length": h.drill_point_depth}))
            continue
        if holes_via == "cut":
            # 拉伸切除生成孔。普通圆通孔保留整组共用的原生驱动孔径。
            floor_seat = on_floor(p, h)
            pilots = [i for i in h.instances if (h.name, i.index) not in already_drilled]
            if pilots:
                entry = _face_sketch(h.face, stock, sk, h.at, pilots[0].uv)
                if tube or floor_seat:
                    entry.args["verify_entry"] = True
                ops.append(entry)
                ops.append(NativeOp("sketch_circles", {"sketch": sk, "points": [i.xyz for i in pilots], "diameter": h.drill}))
                if h.type == "simple" and h.through and h.face in ("top", "bottom") and not (h.cbore or h.csink):
                    drives = {k.split("@")[0]: v for k, v in links.items() if k.endswith(f"@{sk}")}
                    ops.append(NativeOp("hole_sketch_dimensions", {"sketch": sk, "diameter": h.drill,
                                                                   **({"links": drives} if drives else {}),
                                                                   "datum_uv": locating_datum},
                                        "从固定草图基准定位圆心，保留原生驱动尺寸"))
                ops.append(NativeOp("extrude_cut", {"feature": h.name, "sketch": sk,
                                                    "end": _end(h), "depth": h.depth}))
            if h.drill_point_depth:
                bottoms = [[c - h.depth * n for c, n in zip(inst.xyz, inst.normal, strict=True)] for inst in h.instances]
                ops.append(NativeOp("drill_points", {"feature": h.name, "bottoms": bottoms, "normal": h.instances[0].normal,
                                                     "diameter": h.drill, "length": h.drill_point_depth}))
            if h.cbore or h.csink:
                d2, dep2 = (h.cbore if h.cbore else (h.csink, (h.csink - h.drill) / 2))
                for inst in pilots:
                    if peer := seat_pairs.get((h.name, inst.index)):
                        already_drilled.add((peer[0].name, peer[1].index))
                # Cut the deepest recess first, then widen the mouth. Each sketch
                # picks intact material on the same original entry plane.
                inner = h.drill
                for level, (diameter, reach) in enumerate(reversed(h.intermediate_recesses), 1):
                    suffix = f"_Level{level}"
                    witness = (uv0[0]+(inner+diameter)/4, uv0[1])
                    entry = _face_sketch(h.face, stock, sk+suffix, h.at, witness)
                    entry.args["verify_entry"] = True
                    ops.append(entry)
                    ops.append(NativeOp("sketch_circles", {"sketch": sk+suffix,
                                        "points": [i.xyz for i in h.instances], "diameter": diameter}))
                    ops.append(NativeOp("extrude_cut", {"feature": h.name+suffix, "sketch": sk+suffix,
                                        "end": "blind", "depth": reach, "draft_deg": 0}))
                    inner = diameter
                if h.intermediate_recesses:
                    uv0 = (uv0[0]+(d2+inner)/4, uv0[1])
                if floor_seat or (h.name, h.instances[0].index) in seat_pairs:
                    # Pick material in the annulus, never the already empty pilot.
                    uv0 = (uv0[0] + (d2+h.drill)/4, uv0[1])
                entry = _face_sketch(h.face, stock, sk + "_CB", h.at, uv0)
                # A ray through a pilot can also hit its blind floor or a
                # lower ledge. Require the original entry plane for the seat.
                entry.args["verify_entry"] = True
                ops.append(entry)
                ops.append(NativeOp("sketch_circles", {"sketch": sk + "_CB", "points": [i.xyz for i in h.instances],
                                                       "diameter": d2}))
                ops.append(NativeOp("extrude_cut", {"feature": h.name + "_CB", "sketch": sk + "_CB", "end": "blind",
                                                    "depth": dep2, "draft_deg": 45 if h.csink else 0}))
            if h.type == "tapped":
                # 孔口圆边上的一个点（面内偏移半径；left/right 面在 Y 方向，其余在 X 方向），供执行器选边
                r = h.drill / 2
                dx, dy = (0.0, r) if h.face in ("left", "right") else (r, 0.0)
                edge_pts = [[i.xyz[0] + dx, i.xyz[1] + dy, i.xyz[2]] for i in h.instances]
                ops.append(NativeOp("cosmetic_thread", {"feature": h.name, "size": h.size_label,
                                                        "depth": h.thread_depth, "edge_pts": edge_pts,
                                                        **({"exact_rim": True} if h.drill_point_depth and not h.csink else {}),
                                                        "diameter": h.nominal}, "装饰螺纹线（失败不影响几何）"))
            continue
        ops.append(_face_sketch(h.face, stock, sk, h.at, uv0))
        ops.append(NativeOp("sketch_points", {"sketch": sk, "points": [i.xyz for i in h.instances]}))
        ops.append(NativeOp("hole_wizard", {
            "feature": h.name, "position_sketch": sk, "generic_type": HOLE_TYPE[h.type],
            "standard": "GB", "size": h.size_label if h.type != "simple" else None,
            "diameter": h.drill, "end": _end(h), "depth": h.depth,
            "thread_depth": h.thread_depth, "cbore": h.cbore, "csink": h.csink, "tolerance": h.tolerance,
        }, "预选草图点后调用 HoleWizard5，一次生成整组孔，孔标注可直接导入工程图"))
    for f in p.finishes:
        if points := f.get("edge_points"):
            options = {"allow_circles": True} if p.base_type == "shaft" else {}
            if f.get("arc_count"):
                options["arc_count"] = f["arc_count"]
            ops.append(NativeOp("select_edges_at", {"points": points, "exact": True, "required": True, **options}, ref=f["name"]))
        else:
            selection = {"rule": f["edges"]}
            if (f["edges"] == "outer_vertical" and p.base_type == "extrude" and p.profile
                    and p.profile.shape == "rect" and not p.profile.data["corner_radius"]):
                selection["stock_corners"] = p.profile.outline
                selection["stock_thickness"] = p.thickness
            ops.append(NativeOp("select_edges", selection, "执行器按几何规则枚举边"))
        ops.append(NativeOp("fillet" if f["type"] == "fillet" else "chamfer",
                            {"feature": f["name"], "size": f["size"], "required": True}))
    editable_datums = parameterized_coordinate_references(spec)
    for r in p.references.values():
        if native_shaft and r.auto and r.name == "MP_End1":
            bore = p.shaft_bores[0]["d"] if p.shaft_bores else 0.
            ops.append(NativeOp("shaft_end_plane", {"feature": r.name, "z_mm": p.bbox.zmax,
                                                   "inner_mm": bore / 2, "outer_mm": p.shaft_steps[-1][1] / 2}))
        elif r.name in editable_datums:
            ops.append(NativeOp("offset_placement_datum", {"name": r.name, "frame": ref_frame(r)}))
        elif r.kind == "csys":
            ops.append(NativeOp("coordinate_system", {"feature": r.name, "origin": r.origin, "rotate_deg": r.rotate}))
        elif r.kind == "plane":
            ops.append(NativeOp("ref_plane_coincident", {"feature": r.name, "point": r.origin, "normal": r.direction}))
        elif r.kind == "axis":
            ops.append(NativeOp("ref_axis", {"feature": r.name, "point": r.origin, "direction": r.direction}))
        else:
            ops.append(NativeOp("ref_point", {"feature": r.name, "point": r.origin}))
    ops.append(NativeOp("rebuild", {"force": True}))
    ops.append(NativeOp("collect_feature_errors", {}))
    if links:
        ops.append(NativeOp("verify_plate", {"expected_links": links}))
    # Keep sub-gram stock (e.g. thin shims) measurable in the operation log.
    measurement = {"expect_kg": p.mass_kg}
    if spec.material_density_kg_m3 is not None:
        measurement.update(expect_density_kg_m3=p.density, expect_material=p.material)
    else:
        measurement["mapped_grade"] = p.material
    ops.append(NativeOp("measure_mass", measurement, "核对指定密度及实测质量"))
    if native_shaft:
        ops.append(NativeOp("verify_shaft", {"expected": (p.shaft_steps, p.shaft_bores[0]["d"] if p.shaft_bores else None)}))
    if p.shaft_end_tapers:
        ops.append(NativeOp("verify_shaft_end_tapers", {"steps": p.shaft_steps, "tapers": p.shaft_end_tapers}))
    if p.tray is None and any(op.op == "sheet_metal_open_profile" for op in ops):
        ops.append(NativeOp("prepare_sheet_metal_flat_configuration", {}))
    ops.append(NativeOp("save_as", {"name": spec.name, "ext": ".SLDPRT"}))
    from .clevis import decorated_clevis_ops
    return decorated_clevis_ops(spec, ops)


def _open_tray_ops(part: ResolvedPart) -> list[NativeOp]:
    tray = part.tray
    radius, k = tray.bends[0]["radius"], tray.bends[0]["k_factor"]
    bounds = tray.section_box
    ops = [NativeOp("sheet_metal_open_profile", {"feature": "Base-Flange", "section": tray.section,
                     "axis": 1, "width": bounds[4] - bounds[1], "stock_segment": 1, "stock_z": -1,
                     "thickness": part.thickness, "bend_radius": radius, "k_factor": k, "expected_box": bounds})]
    if tray.hole_centers:
        normal = tray.hole_normal
        point = tray.hole_centers[0]
        ray = [v + 0.5 * n for v, n in zip(point, normal, strict=True)]
        ops.extend([NativeOp("sketch_on_face", {"sketch": "EndHoles", "face": "left", "ray_from": ray,
                              "ray_dir": [-v for v in normal], "face_normal": normal,
                              "bbox": [bounds[0], bounds[3], bounds[1], bounds[4], bounds[2], bounds[5]],
                              "plane_coord": point[0]}),
                    NativeOp("sketch_circles", {"sketch": "EndHoles", "points": tray.hole_centers, "diameter": tray.hole_diameter}),
                    NativeOp("hole_sketch_dimensions", {"sketch": "EndHoles", "diameter": tray.hole_diameter}),
                    NativeOp("extrude_cut", {"feature": "EndClearanceHoles", "sketch": "EndHoles",
                                             "end": "through_all", "depth": part.thickness})])
    ops.append(NativeOp("sheet_metal_tray_side_flanges", {"feature": "SideFlanges", "profiles": tray.side_profiles,
                        "angle": tray.side_angle, "length": tray.side_length, "radius": radius}))
    for name, size, points in tray.fillets:
        if size:
            ops.extend([NativeOp("select_edges_at", {"points": points, "exact": True, "required": True}, ref=name),
                        NativeOp("fillet", {"feature": name, "size": size, "required": True}, ref=name)])
    ops.append(NativeOp("prepare_sheet_metal_flat_configuration", {}))
    size, points = tray.edge_break
    if size:
        ops.extend([NativeOp("select_edges_at", {"points": points, "exact": True, "required": True}, ref="EdgeBreak"),
                    NativeOp("fillet", {"feature": "EdgeBreak", "size": size, "required": True}, ref="EdgeBreak"),
                    NativeOp("sheet_metal_finish_after_flattening", {"feature": "EdgeBreak", "flat_box": tray.flat_box,
                                                                     "thickness": part.thickness})])
    ops.append(NativeOp("verify_sheet_metal_body", {"expected_box": tray.folded_box}))
    return ops


def _base_profile_ops(profile, base) -> list[NativeOp]:
    from ...sketch_plan import profile_dimension_plan

    links = _base_links(base)
    seed = profile
    nominal = {}
    if profile.shape == "rect" and isclose(profile.data["width"], profile.data["height"], rel_tol=0, abs_tol=1e-6):
        axis = next((axis for axis in ("height", "width") if '"' in links.get(axis, "")), None)
        if axis:
            # Creating a square directly causes the sketch solver to reject a length equation.
            # Start with unequal sides and let the equation restore the nominal size.
            size = profile.data[axis]
            seed = replace(profile, data={**profile.data, axis: size + min(0.1, size * 0.05)})
            nominal[axis] = size
    plan = profile_dimension_plan(seed, links)
    if nominal:
        plan.update(expected_linked_dimensions=nominal, required=True)
    return [*_profile_ops(seed, "SK_Base"),
            NativeOp("dimension_profile", {"sketch": "SK_Base", **plan},
                     "完全定义草图并将尺寸链接到全局变量")]


def _base_links(base) -> dict[str, str]:
    links = {"thickness": to_sw_equation(base.thickness)}
    prof = base.profile
    for k in ("width", "height", "diameter", "length", "corner_radius"):
        if hasattr(prof, k):
            links[k] = to_sw_equation(getattr(prof, k))
    if hasattr(prof, "points"):
        links["points"] = [[to_sw_equation(c) for c in pt] for pt in prof.points]
    return links


# ---------------- 装配 ----------------
def _rotates_box_axes(instances):
    """An oblique placement can inflate a projected part box at any assembly level."""
    for instance in instances:
        if any(sum(abs(value) > 1e-10 for value in row[:3]) > 1 for row in instance.transform[:3]):
            return True
        if instance.source.children and _rotates_box_axes(instance.source.children):
            return True
    return False


def _native_pose(inst, file):
    """组件原生原点的位姿。包络占位件的块从 z=0 起，原点比库坐标低 zmin。"""
    from ...ir.assembly_resolve import matmul, translate

    zmin = inst.source.bbox.zmin
    if file and zmin and Path(file).name.startswith("PH_"):
        return matmul(inst.transform, translate(0, 0, zmin))
    return inst.transform


def _placed_rows(inst, library_files) -> dict:
    """出图时认件用的位姿。包络占位件用配合定位后，原生位姿比库坐标低 zmin，两种都算同一件。"""
    from ...ir.assembly_resolve import matmul, translate

    row, zmin = {"transform": inst.transform}, inst.source.bbox.zmin
    resolved = (library_files or {}).get(inst.source.source)
    if resolved and resolved[1] and zmin:
        row["mated_placeholder"] = matmul(inst.transform, translate(0, 0, zmin))
    return row


def _coordinate_mate(inst, component, by_id) -> dict:
    """组件 align 坐标系的世界位姿 W 与目标坐标系的世界位姿 T；不重合（有 offset/rotate 或阵列副本）时
    在装配中按 W 建参考坐标系 MC_<实例>，再与组件坐标系做坐标系重合配合。"""
    from ...ir.assembly import Placement

    place = component.place or Placement()
    tinst, W, T = placement_frames(inst, place, by_id)
    frame = None
    if tinst is None or T is None or not same_frame(W, T):
        frame = {"name": "MC_" + inst.id.replace("#", "_"), "origin": [round(W[i][3], 6) + 0.0 for i in range(3)],
                 "rotate_deg": list(euler_xyz(W))}
    return {"instance": inst.id, "ref": place.align, "target_instance": tinst,
            "target_ref": place.to.partition(".")[2], "frame": frame, "fallback": "fix_at_transform"}


def compile_assembly(spec, asm, component_files: dict[str, str], library_root: str = "") -> list[NativeOp]:
    """只固定一个基准件，其余组件挂到相邻件上：执行时读真实的面，贴着的用面贴面、同轴的用孔对孔，
    认不出的方向用基准面距离配合，距离可在 SolidWorks 里直接改。斜装件和建不成这些配合的改用坐标系重合配合，再不行才按位姿固定，并在结果里报出来。
    引用工作区原生文件的装配和插座试装要逐件核对固定状态，仍按规格写的方式定位。"""
    ops: list[NativeOp] = [NativeOp("new_document", {"kind": "assembly"})]
    for name, expr in spec.parameters.items():
        ops.append(NativeOp("add_global_variable", {"name": name, "equation": f'"{name}" = {to_sw_equation(expr)}'}))
    ops.append(NativeOp("set_custom_properties", {"properties": {"PartNo": spec.part_no, "Description": spec.title,
                                                                 **classified_properties(spec.properties, "assembly")}}))
    comps = {c.id: c for c in spec.components}
    by_id = {i.id: i for i in asm.instances}
    native_components = {}
    native_offsets = {}
    native_fixed = []
    offset_transforms = {}
    mated = {}
    order = placement_order(spec, by_id)
    base, mates, poses = None, {}, {}
    if spec.properties.get("CADMCP_SocketTrial") != "1" and not any(c.source.startswith("file:") for c in spec.components):
        poses = {inst.id: _native_pose(inst, component_files.get(inst.component)) for inst in order}
        base, mates = editable_mates(spec, order, poses) if order else (None, {})
        order.sort(key=lambda inst: inst.id != base)  # 基准件最先放入，别的件才能挂上去
    datum_names = {inst.id: placement_datum_name(index) for index, inst in enumerate(asm.instances)}
    for inst in order:
        c = comps[inst.component]
        kind, _, ref = c.source.partition(":")
        if kind == "lib" and inst.component not in component_files:
            code, _, q = ref.partition("?")
            src = {"library": code, "query": q, "library_root": library_root, "out_name": inst.source.part_no}
        else:
            src = {"file": str(component_files[inst.component])}
        if inst.source.native_configuration is not None:
            src["configuration"] = inst.source.native_configuration
            native_components[inst.id] = {**src, "transform": inst.transform}
            if c.expected_native:
                native_components[inst.id]["sha256"] = c.expected_native.sha256
            if inst.source.native_members:
                native_components[inst.id]["members"] = inst.source.native_members
        ops.append(NativeOp("add_component", {"instance": inst.id, **src,
                                              "transform": poses[inst.id] if inst.id in mates or inst.id == base else inst.transform},
                            "先按求得的位姿放入"))
        editable = inst.id in mates and (c.place is None or c.place.mode != "offset_csys")
        if editable:
            (target, rows), *others = mates[inst.id]
            mated[inst.id] = poses[inst.id]
            ops.append(NativeOp("mate_planes", {"instance": inst.id, "target": target, "rows": rows,
                                                "others": [{"target": t, "rows": r} for t, r in others],
                                                "transform": poses[inst.id],
                                                "coordinate": _coordinate_mate(inst, c, by_id)},
                                "面贴面、孔对孔；认不出的方向用基准面距离，可编辑"))
        elif base is not None and inst.id != base and (c.place is None or c.place.mode == "fixed"):
            ops.append(NativeOp("mate_coordinate", _coordinate_mate(inst, c, by_id), "斜装件：坐标系重合配合"))
        elif c.place is None or c.place.mode == "fixed" or inst.id == base and c.place.mode != "offset_csys":
            if inst.id in native_components:
                native_fixed.append(inst.id)
            ops.append(NativeOp("fix_component", {"instance": inst.id}))
        elif c.place.mode == "offset_csys":
            offset_transforms[inst.id] = inst.transform
            _, aligned, _ = placement_frames(inst, c.place, by_id)
            name = datum_names[inst.id]
            if inst.id in native_components:
                native_offsets[inst.id] = {"name": name, "frame": aligned}
            ops.append(NativeOp("offset_placement_datum", {"name": name, "frame": aligned}))
            ops.append(NativeOp("mate_coordinate", {"instance": inst.id, "ref": c.place.align, "target_instance": None,
                                                    "target_ref": name, "frame": None, "fallback": None,
                                                    "expected_transform": inst.transform}))
        else:
            args = _coordinate_mate(inst, c, by_id)
            ops.append(NativeOp("mate_coordinate", args, "坐标系重合配合" + (
                f"（经装配参考坐标系 {args['frame']['name']}：偏移/旋转/阵列）" if args["frame"] else "")))
    ops.append(NativeOp("rebuild", {"force": True}))
    if mated:
        ops.append(NativeOp("verify_plane_mates", {"transforms": mated}))
    if offset_transforms:
        ops.append(NativeOp("verify_offset_transforms", {"transforms": offset_transforms}))
    if native_components:
        ops.append(NativeOp("verify_workspace_components", {"components": native_components}))
    includes_subassembly = any("members" in component for component in native_components.values())
    socket_trial = spec.properties.get("CADMCP_SocketTrial") == "1"
    if not socket_trial and (includes_subassembly or _rotates_box_axes(asm.instances)):
        ops.append(NativeOp("measure_workspace_assembly_bounds", {}))
    ops.append(NativeOp("collect_feature_errors", {}))
    ops.append(NativeOp("interference_check", {}, "InterferenceDetectionManager"))
    ops.append(NativeOp("save_as", {"name": spec.name, "ext": ".SLDASM"}))
    pinned = any("sha256" in component for component in native_components.values())
    if includes_subassembly or native_offsets or socket_trial or pinned:
        args = {"components": native_components}
        if native_offsets or socket_trial or pinned:
            args.update(offsets=native_offsets, fixed=native_fixed)
            if len(native_fixed) == len(asm.instances) and all(c.source.startswith("file:") for c in spec.components):
                args["complete_fixed"] = True
        ops.append(NativeOp("reopen_verify_workspace_components", args))
        if socket_trial:
            ops.append(NativeOp("measure_workspace_assembly_bounds", {}))
    return ops


# ---------------- 工程图 ----------------
# IR 视图 → SW 模型命名视图（IR 坐标系 = SW 坐标系）。需实机核对方向，可在节点配置中覆盖。
SW_VIEW = {"top": ("*Front", 0), "bottom": ("*Back", 0), "front": ("*Bottom", 0), "back": ("*Top", 180),
           "right": ("*Right", -90), "left": ("*Left", 90), "iso": ("*Isometric", 0)}
HOLE_NOTE_SYMBOLS = str.maketrans({"⌴": "<HOLE-SPOT>", "⌵": "<HOLE-SINK>", "↧": "<HOLE-DEPTH>"})


# 轴类主视图：从 +X 看（键槽朝前），旋转 180° 使轴线 Z 向右。需实机核对。
SW_SHAFT_VIEW = ("*Right", 180)


# 原生明细表列：(列标题, 零件自定义属性；"" = SW 内置列：序号/数量)
BOM_COLUMNS = [["序号", ""], ["代号", "PartNo"], ["名称", "Description"], ["数量", ""], ["材料", "Material"],
               ["备注", ""]]


def _match_keys(row) -> list[str]:
    """把明细表行与 SW 组件对应起来的键：图号、模型文件名（part:/asm: 名称、库编码或参数化库件文件名）。"""
    src = row.get("source") or ""
    kind, _, ref = src.partition(":")
    keys = [str(row["part_no"]).lower()]
    if kind in ("part", "asm"):
        keys.append(ref.lower())
    elif kind == "lib":
        keys.append(ref.partition("?")[0].lower())
    elif kind == "file":
        keys.append(Path(ref).stem.lower())
    return list(dict.fromkeys(keys))


def section_ops(plan) -> list[NativeOp]:
    """剖视图：在父视图上按剖切路径画折线 → CreateSectionViewAt5，放到被替代视图的位置。
    折线点为图纸坐标（mm），由与预览相同的视图投影算出。"""
    from types import SimpleNamespace

    from ...detailing import _project
    ops = []
    for s in plan.sections:
        if s.kind == "local":  # 局部剖：视图内画封闭轮廓（波浪线 + 上下边外扩）→ CreateBreakOutSection(深度)
            from ...section import AX, FRAME
            view = next(v for v in plan.views if v.type == s.view)
            region = s.geometry["region"][0]
            ha, da = FRAME[s.view]
            zlo, zhi = min(q[2] for q in region), max(q[2] for q in region)
            grow = 2.0 / view.scale  # 上下伸出外形 2 mm，确保轮廓包住剖开部分
            pts3 = [(*q[:2], q[2] - grow if q[2] <= zlo + 1e-6 else q[2] + grow if q[2] >= zhi - 1e-6 else q[2])
                    for q in region]
            pts = [_project(view, SimpleNamespace(bbox=s.bbox), q) for q in pts3]
            lo_d = s.bbox.ymin if da == "y" else s.bbox.xmin
            ops.append(NativeOp("broken_out_section", {
                "view": s.view, "label": s.label, "points": [[round(x, 3), round(y, 3)] for x, y in pts],
                "depth": round(s.path[0][2] - lo_d, 3), **({"required": True} if s.required else {})},
                "视图中画封闭折线（波浪线近似）并选中 → IDrawingDoc.CreateBreakOutSection(深度 m，自视图前表面算起)"))
            continue
        parent = next(v for v in plan.views if v.type == s.parent)
        center = s.center if s.view == "side_section" else next(v.origin_on_sheet for v in plan.views if v.type == s.view)
        pts = [_project(parent, SimpleNamespace(bbox=s.bbox), q) for q in s.cut_points]
        ops.append(NativeOp("section_cut", {
            "view": s.view, "parent": s.parent, "label": s.label, "kind": s.kind,
            "points": [[round(x, 3), round(y, 3)] for x, y in pts], "center": center,
            **({"required": True} if s.required or s.counterbore_column or s.geometry.get("channel_walls") else {})},
            "父视图中画剖切折线并选中 → IDrawingDoc.CreateSectionViewAt5（阶梯剖用折线；半剖用 L 形线）"))
    sec = getattr(plan, "asm_section", None)
    if sec and sec.get("cut_line"):  # 装配图主视图全剖：俯视图上画剖切线；轴/标准件在"剖面范围"中排除（不剖）
        target = next(v for v in plan.views if v.type == sec["view"])
        ops.append(NativeOp("section_cut", {
            "view": sec["view"], "parent": sec["parent"], "label": sec["label"] or "A", "kind": "full",
            "points": [list(q) for q in sec["cut_line"]], "center": target.origin_on_sheet,
            "exclude_components": list(sec["exclude"]), "hide_label": not sec["label"], "required": True},
            "装配主视剖切失败须停止，不能继续创建依赖该视图的尺寸和明细表"))
    return ops


def _gear_drawing_ops(plan, model_file: str) -> list[NativeOp]:
    """齿轮（GB/T 4459.2）：左视图 = 端面（模型 XY，SW *Front）；主视图 = 左视图上过中心竖直剖切线生成的全剖视图。
    尺寸选两条边线（extra pick_pts）标注；分度线/分度圆不是模型几何，原生图上不生成（warn）。参数表用通用表格。"""
    main, end = plan.views[0], plan.views[1]
    ex, ey = end.origin_on_sheet
    half = end.size_mm[1] / 2
    ops = [NativeOp("model_view", {"view": "left", "sw_view": "*Front", "model": model_file, "center": end.origin_on_sheet,
                                   "scale": end.scale, "rotate_deg": 0, "display": "hidden_visible"}, "端面视图"),
           NativeOp("section_cut", {"view": "front", "parent": "left", "label": "A", "kind": "full",
                                    "points": [[round(ex, 3), round(ey + half + 5, 3)], [round(ex, 3), round(ey - half - 5, 3)]],
                                    "center": main.origin_on_sheet},
                    "端面视图过中心（键槽）画竖直剖切线 → CreateSectionViewAt5，放到主视图位置"),
           NativeOp("center_marks", {"view": "left", "types": 5, "connection": 0})]
    skipped = []
    for d in plan.dims:
        ex_ = d.extra or {}
        if d.kind in ("diameter", "linear"):
            if not ex_.get("pick_pts"):
                skipped.append(d.text)
                continue
            ops.append(NativeOp("shaft_dimension", {"view": d.view, "kind": d.kind, "text": d.text, "at": None,
                                                    "ref": d.ref, "pts": ex_["pick_pts"], "pos": ex_.get("sheet_pos"),
                                                    "orient": ex_.get("orient")}, "选两条边线 AddDimension2；配合公差走 SW 原生"))
        elif d.kind == "callout" and ex_.get("label"):
            lb = ex_["label"]
            ops.append(NativeOp("leader_note", {"view": d.view, "text": d.text, "at_model": None, "ref": d.ref,
                                                "text_pos": lb["text_at"], "anchor": lb["anchor"]}, "孔径引线标注"))
        elif d.kind == "roughness":
            if ex_.get("ext_pts"):  # 轮廓线延长线（细实线），符号尖端在其上
                ops.append(NativeOp("view_line", {"view": d.view, "points": [list(q) for q in ex_["ext_pts"]],
                                                  "style": "SOLID", "weight": "thin", "ref": d.ref + ":ext"},
                                    "孔壁轮廓线延长到粗糙度符号尖端（GB/T 131）"))
            anchor = ex_.get("sheet_at")
            ops.append(NativeOp("surface_finish", {"view": d.view, "ref": d.ref,
                                                   "at": None if ex_.get("ext_pts") else anchor, "pos": ex_.get("sheet_pos") or anchor,
                                                   "fallback_text": f"√{d.text}", "at_model": None, "ra": d.value,
                                                   "leader": False}))
        elif d.kind == "datum":
            ops.append(NativeOp("datum_tag", {"view": d.view, "ref": d.ref, "at": ex_["sheet_at"], "pos": ex_["sheet_pos"],
                                              "fallback_text": f"基准 {d.text}", "at_model": None, "label": d.text}))
        elif d.kind == "gtol":
            _, _, *datums = ex_["cells"]
            ops.append(NativeOp("gtol", {"view": d.view, "ref": d.ref, "at": ex_["sheet_at"], "pos": ex_["sheet_pos"],
                                         "fallback_text": d.text.replace(" | ", " "), "at_model": None,
                                         "type": d.ref.split(":")[1].split("@")[0], "diameter": False, "value": d.value,
                                         "datums": datums, "leader": True}, "齿坯跳动 / 轮毂键槽对称度"))
    if skipped:
        ops.append(NativeOp("warn", {"message": "齿轮分度线/分度圆不是模型几何，原生图未标：" + "、".join(skipped)}))
    from ...gear_drawing import param_table_rows
    t = param_table_rows(plan)
    ops.append(NativeOp("table", {"origin": list(t["origin"]), "columns": [c for c, _ in t["columns"]],
                                  "widths": [w for _, w in t["columns"]], "rows": [list(r) for r in t["rows"]],
                                  "title": "齿轮参数表"}, "图框右上角齿轮参数表（InsertTableAnnotation2）"))
    from ...detailing import notes_origin
    ops.extend(_general_surface_finish_ops(plan))
    nx, ny = notes_origin(plan)
    ops.append(NativeOp("note", {"text": "\n".join(plan.notes), "anchor": "above_title_block",
                                 "at": [nx, ny + 5 * max(len(plan.notes) - 1, 0) + 3.5]}))
    if plan.face_notes:
        ops.append(NativeOp("face_notes", {"notes": plan.face_notes, "frame_left": plan.frame_left_mm}))
    return ops + _finish_drawing_ops(plan, ops)


def _finish_drawing_ops(plan, drawing_ops) -> list[NativeOp]:
    from ...detailing import revision_rows, revision_table_origin
    from .title_metadata import FIELDS

    weight = plan.title_block.get("mass", "").strip()
    ops = [NativeOp("fit_gb_signatures", {}, "按图框实测单元格尺寸排版签名和设计日期")]
    ops.append(NativeOp("fit_drawing_weight", {"expected": weight}, "调整图框重量栏的显示字号"))
    if treatment := plan.title_block.get("SurfaceTreatment", plan.title_block.get("surface_treatment", "")):
        ops.append(NativeOp("fit_drawing_treatment", {"expected": str(treatment).strip()}, "核对表面处理栏及属性链接"))
    metadata = {field: value.strip() for field in FIELDS if (value := plan.title_block.get(field)) and value.strip()}
    if plan.title_block.get("designer") == "AI":
        metadata.update(DrawnBy="AI", DesignedBy="AI")
    for field, planned in (("PartNo", "part_no"), ("Description", "name"), ("Revision", "revision")):
        if value := plan.title_block.get(field, plan.title_block.get(planned, "")).strip():
            metadata[field] = value
    if material := plan.title_block.get("material", "").strip():
        metadata["Material"] = material
    if weight:
        metadata["Weight"] = weight
    placement = {}
    if plan.title_block.get("QuantityLayout") == "GBAboveDescription":
        if (plan.model_kind != "part" or tuple(plan.sheet_size) not in ((594, 420), (420, 297))
                or not re.fullmatch(r"[1-9][0-9]{0,2}", metadata.get("Quantity", ""))):
            raise CadError(SPEC_INVALID, "GBAboveDescription requires a landscape A2/A3 part and Quantity 1..999")
        placement["gb_quantity"] = True
    if metadata:
        ops.append(NativeOp("record_title_metadata", {"expected": metadata, **placement}, "记录图框单元格的位置及属性链接"))
    if plan.revisions:
        ops.append(NativeOp("revision_table", {"origin": revision_table_origin(plan),
                                                "rows": list(reversed(revision_rows(plan))),
                                                "frame_left_mm": plan.frame_left_mm},
                            "测量已完成图纸的空位并写入原生修订表"))
    if projection := getattr(plan, "projection", ""):
        label = "第一角画法" if projection == "first_angle" else "第三角画法"
        ops.append(NativeOp("projection_note", {"text": f"投影：{label}", "near": [plan.sheet_size[0] - 5 - 180 - 36, 7],
                                                "frame_left": plan.frame_left_mm}, "标题栏旁空位写投影方式"))
    # Every generated sheet must survive a read-only reopen and a printed
    # view check, including plain parts without special callouts.
    views = drawing_print_views(plan, check_broken_tube=True)
    print_plan = {
        "sheet_size_mm": list(plan.sheet_size), "expects_bom": bool(plan.bom),
        # Weldment cut-list item numbers are not assembly BOM balloons.
        "balloon_items": [str(b["item"]) for b in plan.balloons] if plan.model_kind == "assembly" else [],
        "views": views,
    }
    if plan.title_block.get("designer") == "AI":
        print_plan["designer"] = "AI"
    export = dict(format="pdf", reopen_saved=True, required=True, print_plan=print_plan)
    limits = []
    for op in drawing_ops:
        if op.args.get("deviations") is not None:
            lower, upper = op.args["deviations"]
            if (op.op in ("edge_distance", "groove_width_dimension", "section_floor_dimension")
                    and isclose(lower, -upper, rel_tol=0, abs_tol=1e-10)):
                continue  # These operations emit a single ± value, not stacked limits.
            field = {"shaft_dimension": "expected", "through_hole_diameter": "diameter"}.get(op.op, "value")
            limits.append(dict(ref=op.args["ref"], nominal=op.args[field], lower=lower, upper=upper))
    if limits:
        export.update(expected_deviations=limits)
    # A literal tolerance can be the only specification of a slot's width
    # and pitch limits. Verify the whole saved block, including its signs.
    if getattr(plan, "parameterized_notes", False) or any("±" in line for line in getattr(plan, "notes", ())):
        export.update(expected_notes=list(plan.notes))
    if plan.model_kind == "part":
        from ...view_dimensions import corner_note_plan

        if corners := corner_note_plan(plan):
            export.update(expected_corners=corners)
        reverse = [{"ref": dim.ref, "role": dim.view, "text": dim.text, "rim": reverse_callout_rim(dim)}
                   for dim in plan.dims if "背面沉孔" in (dim.text or "") or (dim.extra or {}).get("pitch_circle")]
        # Use the same saved leader binding for the entry of a toleranced side pilot.
        reverse.extend(pilot_note_plan(plan))
        reverse.extend(slot_note_plan(plan))
        reverse.extend(dict(ref=d.ref, role=d.view, text=d.text, rim=reverse_callout_rim(d), through_tap=True)
                       for d in plan.dims if (d.extra or {}).get("through_tap"))
        if reverse:
            export.update(reverse_counterbores=reverse)
    if plan.model_kind == "part" and plan.hole_table:
        tags, = [op.args for op in drawing_ops if op.op == "hole_tags"]
        table, = [op.args for op in drawing_ops if op.op == "hole_table"]
        rims = {d.text: d.extra["hole_rim_mm"] for d in plan.dims if d.kind == "tag"
                and d.view == tags["view"] and "hole_rim_mm" in (d.extra or {})}
        printed_tags = [dict(t, hole_rim_mm=rims[t["text"]]) if t["text"] in rims else t
                        for t in tags["tags"]]
        if rims:
            view = next(v for v in plan.views if v.type == tags["view"])
            cx, cy = view.origin_on_sheet
            w, h = view.size_mm
            printed_tags = [dict(t, view_box_mm=(cx-w/2, cy-h/2, cx+w/2, cy+h/2)) if t["origin"] else t
                            for t in printed_tags]
        export.update(expected_hole_table=dict(
            view=tags["view"], tags=printed_tags, columns=table["columns"], rows=table["rows"]))
        if 0 < len(rims) == len(table["rows"]) <= 128:
            ops.append(NativeOp("retry_hole_tags", {"expected": export["expected_hole_table"]}))
    if plan.model_kind == "assembly":
        children = {str(b["item"]): b["child_path"] for b in plan.balloons if "child_path" in b}
        if children:
            print_plan["balloon_children"] = children
            print_plan["child_identities"] = {str(b["item"]): b["child_identity"] for b in plan.balloons
                                               if "child_identity" in b}
        workspace_cells = {}
        for row in plan.bom:
            if (row.get("source") or "").startswith("file:"):
                workspace_cells[str(row["item"])] = {"part_no": row["part_no"], "title": row["title"],
                                                     "qty": str(row["qty"]), "material": row["material"]}
        if workspace_cells:
            print_plan["workspace_bom_cells"] = workspace_cells
    if any(view.get("broken_tube") for view in views):
        ops.append(NativeOp("record_broken_tube_print_plan", {"plan": print_plan}))
    return [*ops, NativeOp("readback_annotations", {}, "回读尺寸/注释数量供出图检查"),
            NativeOp("save_as", {"name": plan.name, "ext": ".SLDDRW"}), NativeOp("export", export)]


def _general_surface_finish_ops(plan) -> list[NativeOp]:
    from ...detailing import GR_SYMBOL_X, general_roughness_at

    finish = plan.title_block.get("surface_finish")
    if not finish or plan.model_kind != "part":
        return []
    gx, gy = general_roughness_at(plan)
    if general := planned_general_surface_finish(plan):
        return [NativeOp("general_surface_finish", {"ref": "general_roughness", "at": [gx + GR_SYMBOL_X, gy],
                                                     "ra_um": general["ra_um"],
                                                     "material_removal": general["material_removal"]})]
    return [NativeOp("note", {"text": f"其余 √{finish} (√)", "anchor": "above_notes", "at": [gx, gy + 4.5]})]


def _ordinate_ops(plan) -> list[NativeOp]:
    groups = {}
    for dim in plan.dims:
        if dim.kind == "ordinate":
            groups.setdefault((dim.view, dim.axis), []).append(dim)
    ops = []
    for (view, axis), dims in groups.items():
        axes = VIEW_AXES.get(view, ())
        orient = "hv"[axes.index(axis)] if axis in axes else ""
        origin = next((d for d in dims if d.value == 0), None)
        extra = (origin.extra or {}) if origin else {}
        points = extra.get("sheet_pts")
        targets = []
        for dim in dims:
            if dim is origin:
                continue
            ex = dim.extra or {}
            picks = ex.get("sheet_pts")
            targets.append({"ref": dim.ref, "value_mm": dim.value, "point": picks[1] if picks else None,
                            "arc": ex.get("ordinate_arc", False),
                            **({"opening_rim": ex["opening_rim"]} if ex.get("opening_rim") else {}),
                            **({"wall_half_span_mm": ex["wall_half_span_mm"]} if "wall_half_span_mm" in ex else {}),
                            **({"slot_center": ex["slot_center_on_sheet"]} if ex.get("slot_center_on_sheet") else {}),
                            **({"slot_rim": True} if ex.get("pointed_slot") and ex.get("slot_center_on_sheet") else {})})
        ops.append(NativeOp("ordinate_dimensions", {
            "view": view, "orient": orient, "datum": points[0] if points else None,
            "datum_corner": extra.get("ordinate_datum_corner"), "position": extra.get("sheet_pos"),
            "datum_ref": origin.ref if origin else f"ord:{view}.{axis}=0", "targets": targets,
            **({"extent_datum": True} if extra.get("extent_datum") or any("slot_center" in target for target in targets) else {}),
        }, "先选原点，再选计划要求的要素，生成一组关联坐标尺寸", ref=f"ord:{view}.{axis}"))
    return ops


# 平台自己的标题栏字段；其余键（如学到的“公司名称”）原样写成图纸自定义属性，供模板 $PRP 链接
TITLE_BLOCK_KEYS = {"name", "part_no", "material", "scale", "mass", "sheet", "sheets", "projection", "surface_finish",
                    "surface_treatment", "designer", "checker", "approver", "date", "revision"}


def _balloon_dimension_zones(ops):
    """Reserve the dimension lines, arrowheads and text for alternate SW leaders, in metres."""
    zones = []
    for op in ops:
        if op.op != "overall_dimension":
            continue
        pts, pos, orient = (op.args.get(k) for k in ("pts", "pos", "orient"))
        if not pts or not pos or orient not in ("h", "v"):
            continue
        i = 0 if orient == "h" else 1
        ends = [point[i] for point in pts]
        lo, hi = min(*ends, pos[i]-7) - 2, max(*ends, pos[i]+7) + 2
        cross = pos[1-i]
        rect = (lo, cross-5, hi, cross+5) if i == 0 else (cross-5, lo, cross+5, hi)
        zones.append(tuple(v/1000 for v in rect))
    return zones


def compile_model_drawing(plan, model_file, model, templates, holes_via, *, library_files=None):
    from .shaft import controlled_shaft
    from .shaft_drawing import bind_flange_pin, plan_dimensions

    solid_pin = (plan.layout == "shaft" and controlled_shaft(model)
                 and len(model.shaft_steps) == 1 and not model.shaft_bores)
    ops = compile_drawing(plan, str(model_file), {k[8:]: v for k, v in templates.items() if k.startswith("drawing_")},
                          getattr(model, "shaft_features", None), holes_via=holes_via,
                          shaft_dimensions=plan_dimensions(plan, model), solid_pin=solid_pin,
                          assembly_instances=getattr(model, "instances", ()), library_files=library_files)
    if plan.model_kind == "part" and plan.layout == "shaft":
        bind_flange_pin(plan, model, model_file, ops)
    if getattr(model, "tube_stock", False):
        from .tube_drawing import bind_tube_drawing

        bind_tube_drawing(plan, model, ops)
    elif plan.model_kind == "part" and getattr(model, "base_type", None) == "extrude":
        from . import annular_drawing, clevis, notch_drawing, open_slot
        from .hole_dimensions import planned

        annular_drawing.bind(plan, model_file, model, ops)
        notch_drawing.bind(plan, model_file, model, ops)
        clevis.bind_openings(plan, model, ops)
        slots = open_slot.planned(plan, model)
        if slots:
            open_slot.bind(ops, slots)
        if expected := planned(plan, model, ops, open_slots=slots):
            from . import floor_seat

            if len(model.holes) == 1 and floor_seat.on_floor(model, model.holes[0]):
                floor_seat.bind(ops, model.holes[0], model.bbox.zmin, expected)
            plain = expected.get("through") or any("through" in p for p in expected["pitches"].values())
            # A tolerance or a tap disables the editable plain-hole recipe,
            # but does not make the other views safe to bind by shape alone.
            mixed = (plain and expected["circles"] and not slots and len(model.holes) > 1
                     and (expected["diameters"] or any(h.type == "tapped" for h in model.holes))
                     and not any(op.op == "section_cut" for op in ops))
            if (slots or mixed or "floor_seat" in expected or "side_pilots" in expected
                    or (plain and control_datum(model, holes_via) is not None)):
                identity = dict(model=str(model_file), part_no=model.part_no,
                                roles=[op.args["view"] for op in ops if op.op in ("model_view", "section_cut")],
                                require_title=plan.title_block.get("designer") == "AI")
                if "floor_seat" in expected:
                    sections = {op.args["view"]: op.args["parent"] for op in ops if op.op == "section_cut"}
                    if sections:
                        from . import plate_sections

                        identity["section_parents"] = sections
                        if lines := plate_sections.planned(plan, ops):
                            identity["section_lines"] = lines
                if mixed:
                    identity["bind_standard_views"] = True
                    if mixed_groups := [g for g in expected["groups"] if "axis" in g]:
                        identity["hole_ordinates"] = dict(groups=mixed_groups, circles=expected["circles"],
                                                          diameters=expected["diameters"],
                                                          through=expected.get("through", {}))
                expected["identity"] = identity
                index = next(i for i, op in enumerate(ops) if op.op == "save_as")
                ops.insert(index, NativeOp("verify_plate_identity", {"expected": identity}))
                if group := next((s["stepped_slot"] for s in slots if "stepped_slot" in s), None):
                    ops.insert(index + 1, NativeOp("record_stepped_slot_bindings",
                                                   {key: group[key] for key in ("ordinates", "origin_mm")}))
            export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
            export.update(expected_hole_dimensions=expected, reopen_saved=True, required=True)
    if plan.model_kind == "assembly":
        # Count occurrences, not unique dependencies or BOM rows (which may
        # include extra supplies). Library files are chosen at insertion time.
        poses = []
        for instance in model.instances:
            kind, _, ref = instance.source.source.partition(":")
            placeholder = False
            if kind in ("part", "asm", "file"):
                file = ref + {"part": ".SLDPRT", "asm": ".SLDASM", "file": ""}[kind]
            elif kind == "lib" and (resolved := (library_files or {}).get(instance.source.source)):
                file, placeholder = resolved[:2]
            else:
                continue
            pose = dict(file=file, instance=instance.id, transform=instance.transform,
                        configuration=instance.source.native_configuration)
            if kind == "file" and instance.expected_sha256:
                pose.update(sha256=instance.expected_sha256, expect_fixed=instance.expect_fixed)
            if placeholder and instance.source.bbox.zmin:
                from ...ir.assembly_resolve import matmul, translate

                # Generated envelope origins move to the bottom of the box.
                # Named coordinate mates compensate that shift, fixed inserts do not.
                pose["mated_placeholder"] = matmul(instance.transform, translate(0, 0, instance.source.bbox.zmin))
            poses.append(pose)
        export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
        export["print_plan"]["assembly_source"] = dict(path=str(model_file), count=len(model.instances),
                                                      files=[p["file"] for p in poses], poses=poses)
        # A pinned top-level parts list has exact occurrence identities. The
        # final item order follows balloon layout, not assembly insertion order.
        if (plan.bom and poses and len(poses) == len(model.instances)
                and all(p.get("sha256") and p["file"].lower().endswith(".sldprt") for p in poses)):
            leaders = {b["item"]: b["instance"] for b in plan.balloons}
            export["print_plan"]["assembly_source"]["pinned_bom"] = {
                str(row["item"]): dict(instances=row["instances"], balloon=leaders.get(row["item"]))
                for row in plan.bom if row["instances"]}
            if len(plan.bom) == len(export["print_plan"]["assembly_source"]["pinned_bom"]):
                table, = (op for op in ops if op.op == "bom_table")
                parts = {p["instance"]: p for p in poses}
                for row, entry in zip(plan.bom, table.args["rows"], strict=True):
                    source = parts[row["instances"][0]]
                    entry["pinned_source"] = dict(file=str(Path(model_file).parent / source["file"]),
                                                  configuration=source["configuration"], sha256=source["sha256"])
        if library_files:
            export["print_plan"]["assembly_source"]["library_sha256"] = {
                row[0]: row[2] for row in library_files.values() if row and len(row) == 3}
    return ops


def _extent_picks(plan, dim, ops):
    """Keep thickness picks on the original edges when a local cut removes their midpoint."""
    extra = dim.extra or {}
    pts = extra.get("pick_pts") or extra.get("sheet_pts")
    if (not pts or extra.get("pick_pts") or plan.model_kind != "part" or plan.layout == "shaft"
            or dim.ref != "overall_z" or extra.get("orient") != "v" or len(pts) != 2
            or pts[0][0] != pts[1][0]):
        return pts
    regions = [op.args["points"] for op in ops if op.op == "broken_out_section" and op.args["view"] == dim.view]
    spans = [(min(x for x, _ in loop)-1, max(x for x, _ in loop)+1) for loop in regions if loop]
    if not any(a <= pts[0][0] <= b for a, b in spans):
        return pts
    view = next(v for v in plan.views if v.type == dim.view)
    cx, _ = view.origin_on_sheet
    width = view.size_mm[0]
    for fraction in (-.45, .45, -.25, .25):
        x = cx + fraction * width
        if not any(a <= x <= b for a, b in spans):
            return [[x, y] for _, y in pts]
    return pts


def compile_drawing(plan, model_file: str, sheet_templates: dict[str, str] | None = None,
                    model_features: list | None = None, *, holes_via: str = "cut",
                    shaft_dimensions: dict | None = None, solid_pin: bool = False, assembly_instances=(),
                    library_files=None) -> list[NativeOp]:
    sheet_templates = sheet_templates or {}
    model_features = model_features or []
    W, H = plan.sheet_size
    key = sheet_template_key(plan.sheet, plan.sheet_size)
    revision = plan.title_block.get("Revision", plan.title_block.get("revision", "")).strip()
    from .sheet_format import embedded_gb

    template = sheet_templates.get(key) or sheet_templates.get(plan.sheet, "")
    model_material = (plan.model_kind == "part" and plan.title_block.get("material", "").strip()
                      and (not template or embedded_gb(template)))
    ops: list[NativeOp] = [
        NativeOp("new_drawing", {"sheet": plan.sheet, "template": template,
                                 "width": W, "height": H, "scale": plan.scale, "projection": plan.projection,
                                 **({"model_material": True} if model_material else {}),
                                 **({"bind_revision": True} if revision else {})}),
        NativeOp("set_custom_properties", {"properties": {
            "PartNo": plan.title_block.get("part_no", ""), "Description": plan.title_block.get("name", ""),
            "Material": plan.title_block.get("material", ""), "Scale": plan.title_block.get("scale", ""),
            "Weight": plan.title_block.get("mass", ""), "DrawnBy": plan.title_block.get("designer", ""),
            "CheckedBy": plan.title_block.get("checker", ""), "Date": plan.title_block.get("date", ""),
            "Revision": plan.title_block.get("revision", ""),
            "Projection": "第一角" if plan.projection == "first_angle" else "第三角",
            **({"SurfaceTreatment": plan.title_block["surface_treatment"]} if "surface_treatment" in plan.title_block else {}),
            **{k: str(v) for k, v in plan.title_block.items() if k not in TITLE_BLOCK_KEYS},
            **({"DesignedBy": "AI", "DrawnBy": "AI"} if plan.title_block.get("designer") == "AI" else {}),
            **({ASSEMBLY_FRAME_LEFT: str(plan.frame_left_mm)} if plan.model_kind == "assembly" else {})}},
            "模板标题栏用 $PRP 链接这些属性"),
    ]
    if plan.layout == "gear":
        return ops + _gear_drawing_ops(plan, model_file)
    for v in plan.views:
        if v.type == "flat_pattern":
            ops.append(NativeOp("flat_pattern_view", {"model": model_file, "center": v.origin_on_sheet, "scale": v.scale}))
            continue
        if v.type == "section":
            f = next((x for x in model_features if x["name"] == v.target), None)
            z = v.cut_z if v.cut_z is not None else ((f["z0"] + f["z1"]) / 2 if f else 0.0)
            main = plan.views[0]  # 轴类主视图：轴线水平，左端 = z 0（与 render_shaft 一致）
            (mcx, mcy), (mw, mh) = main.origin_on_sheet, main.size_mm
            from ...detailing import shaft_sx
            mx = shaft_sx(main, None, z)
            ops.append(NativeOp("section_view", {
                "label": v.label, "parent": main.type, "z": z, "center": v.origin_on_sheet,
                "points": [[round(mx, 3), round(mcy + mh / 2 + 5, 3)], [round(mx, 3), round(mcy - mh / 2 - 5, 3)]]},
                "主视图画垂直轴线的剖切线（上下伸出 5 mm）→ CreateSectionViewAt5（只显示切面）→ 解除对齐，移到规划位置"))
            continue
        if v.type == "detail":  # 局部放大图：主视图上画圆 → CreateDetailViewAt4（放大比例、罗马数字）
            from fractions import Fraction
            fr = Fraction(v.scale).limit_denominator(10)
            ops.append(NativeOp("detail_view", {
                "label": v.label, "parent": plan.views[0].type, "circle": list(v.detail["circle"]),
                "center": v.origin_on_sheet, "scale": [fr.numerator, fr.denominator]},
                "父视图中 CreateCircleByRadius → 选中 → IDrawingDoc.CreateDetailViewAt4（锯齿轮廓 = GB 波浪线）"))
            continue
        if any(s.view == v.type and s.kind != "local" for s in plan.sections) \
                or (getattr(plan, "asm_section", None) or {}).get("view") == v.type \
                and plan.asm_section.get("cut_line"):
            continue  # 由剖视图替代（在父视图之后生成）
        name, angle = (SW_SHAFT_VIEW if plan.layout == "shaft" and v.type == "front"
                       else ("*Back", 180) if plan.layout == "shaft" and v.type == "left"  # 从左端看，−Y 朝上（同主视图）
                       else ("*Front", 180) if plan.layout == "shaft" and v.type == "right"
                       else SW_VIEW[v.type])
        ops.append(NativeOp("model_view", {"view": v.type, "sw_view": name, "model": model_file,
                                           "center": v.origin_on_sheet, "scale": v.scale * (0.5 if v.type == "iso" else 1),
                                           "rotate_deg": angle,
                                           "display": "hidden_removed" if v.type == "iso" or shaft_dimensions else "hidden_visible",
                                           **({"measure_print_outline": True}
                                              if v.type in ("iso", "left", "right") and plan.model_kind == "assembly" else {})}))
        if v.breaks:  # 断开画法（GB/T 4458.1）：竖直断裂线，模型 z（mm，轴左端 = 0）；断开后移回规划中心
            ops.append(NativeOp("break_view", {"view": v.type, "breaks": [list(b) for b in v.breaks], "scale": v.scale,
                                               "gap": v.break_gap_mm, "center": v.origin_on_sheet},
                                "IView.InsertBreak3（竖直、曲线断裂线）→ IDrawingDoc.BreakView → 视图移到规划中心"))
    ops += section_ops(plan)
    for v in plan.views:  # 实心轴竖直横孔：主视图局部剖，边界 = 孔周围矩形，深度到轴线
        for ls in v.local_sections:
            ops.append(NativeOp("broken_out_section", {
                "view": v.type, "label": "", "points": [list(q) for q in ls["boundary"]], "depth": ls["depth"]},
                f"{ls['name']}：孔周围矩形 → CreateBreakOutSection（深度 = 轴半径，剖到轴线）"))
    for v in plan.views:  # 空心轴/套类：主视图原位全剖 = 包住整个视图的局部剖，深度到轴线
        if v.full_section:
            boundary = v.full_section["boundary"]
            if shaft_dimensions:
                cx, cy = v.origin_on_sheet
                boundary = [(x + (-12 if x < cx else 12), y + (-12 if y < cy else 12)) for x, y in boundary]
            ops.append(NativeOp("broken_out_section", {
                "view": v.type, "label": "", "points": [list(q) for q in boundary],
                "depth": v.full_section["depth"]},
                "视图外框矩形 → CreateBreakOutSection(深度 = 外圆半径，剖到轴线)：原位全剖"))
    for v in plan.views:  # 孔/槽中心符号（中心线）：每个正投影视图自动插入（剖视图建好后，替代视图同名）
        if v.type not in ("iso", "flat_pattern") and plan.model_kind == "part" and plan.layout != "shaft":
            ops.append(NativeOp("center_marks", {"view": v.type, "types": 5, "connection": 0},
                                "IView.AutoInsertCenterMarks2：孔、槽中心线"))
    # 坐标标注和计划中的线性尺寸可出现在同一视图。
    ordinate_ops = _ordinate_ops(plan)
    if ordinate_ops:
        ops.append(NativeOp("rebuild_drawing_views", {}, "更新视图比例和位置后再选坐标尺寸的几何"))
        ops += ordinate_ops
    unplaced = []  # 规划了但没有原生落点的线性尺寸
    for d in plan.dims:
        ex = d.extra or {}
        if ex.get("slot_grid"):
            continue
        shaft_special = plan.layout == "shaft" and (d.view == "detail" or d.view == "left" and ex.get("pick_pts"))
        if ex.get("tray_holes"):
            common = {"view": d.view, "value": d.value, "ref": d.ref}
            if d.kind == "diameter":
                ops.append(NativeOp("tray_hole_diameter", {**common, "count": ex["count"],
                              **({"silhouettes": ex["silhouettes"]} if "silhouettes" in ex else {"center": ex["center"]})}))
            else:
                ops.append(NativeOp("flat_hole_pitch", {**common, "centers": ex["centers"], "radius": ex["radius"]}))
        elif d.ref == "tray_end_pitch" and "circle_radius" in ex:
            ops.append(NativeOp("formed_hole_pitch", {"view": d.view, "ref": d.ref, "value": d.value,
                                                       "rim_centers": [ex["model_edge_points"], ex["inner_centers"]],
                                                       "radius": ex["circle_radius"], "position": ex["sheet_pos"]}))
        elif d.kind == "angle" and ex.get("model_points"):
            ops.append(NativeOp("angular_dimension", {"view": d.view, "value": d.value,
                                                       "points": ex["model_points"], "ref": d.ref}))
        elif points := ex.get("projected_edge_points"):
            ops.append(NativeOp("edge_distance", {"view": d.view, "value": d.value, "ref": d.ref,
                                                 "points": points, "position": ex["sheet_pos"],
                                                 **({"midplane": ex["midplane"]} if "midplane" in ex else {}),
                                                 "axis": d.axis, "deviations": ex["deviations"]}))
        elif points := ex.get("groove_width_points"):
            ops.append(NativeOp("groove_width_dimension", {"view": d.view, "value": d.value, "ref": d.ref,
                                                          "points": points, "position": ex["sheet_pos"],
                                                          "axis": d.axis, "deviations": ex["deviations"]}))
        elif points := ex.get("section_floor_points"):
            ops.append(NativeOp("section_floor_dimension", {"view": d.view, "value": d.value, "ref": d.ref,
                                                           "points": points, "position": ex["sheet_pos"],
                                                           "deviations": ex["deviations"]}))
        elif points := ex.get("model_edge_points"):
            ops.append(NativeOp("model_edge_dimension", {"view": d.view, "value": d.value, "ref": d.ref,
                                                          "points": points, "position": ex["sheet_pos"],
                                                          "orient": ex["orient"], "axis": d.axis,
                                                          **{key: ex[key] for key in ("silhouettes", "sharp_edges") if key in ex}}))
        elif d.kind == "linear" and d.at is None and not shaft_special:
            rim_path = None
            if source := ex.get("assembly_rim_source"):
                kind, _, name = source.partition(":")
                rim_path = str(Path(model_file).parent / (name + ".SLDPRT" if kind == "part" else name))
            ops.append(NativeOp("overall_dimension", {"view": d.view, "axis": d.axis, "value": d.value, "ref": d.ref,
                                                      "pts": _extent_picks(plan, d, ops), "pos": dim_text_pos(ex),
                                                      "orient": ex.get("orient"),
                                                      **({"assembly_extent": True} if plan.model_kind == "assembly"
                                                         and d.ref in ("overall_x", "overall_y", "overall_z") else {}),
                                                      **({"pitch": True} if ex.get("pitch") or
                                                          (ex.get("cpos") and plan.hole_table) else {}),
                                                      **({"shaft_end_rims": True, "part_extent": True}
                                                         if ex.get("disc_thickness") else {}),
                                                      **({"disc_rim": True} if ex.get("disc_rim") else {}),
                                                      **({"projected_rim": ex["projected_rim"]} if ex.get("projected_rim") else {}),
                                                      **({"assembly_rim_path": rim_path} if rim_path else {}),
                                                      **({"plus_minus_mm": ex["plus_minus_mm"]} if "plus_minus_mm" in ex else {}),
                                                      **({"deviations": ex["deviations"]} if "deviations" in ex else {}),
                                                      **({"verify_nominal": True} if ex.get("verify_nominal") else {}),
                                                      **({"part_extent": True} if ex.get("part_extent") else {}),
                                                      **({"flat_edge_midpoint": True} if ex.get("flat_edge_midpoint") else {}),
                                                      **({"flat_bend_span": plan.flat_pattern[0 if ex.get("orient") == "h" else 1]}
                                                         if d.ref.startswith("flat_bend") and plan.flat_pattern else {}),
                                                      **({"prefix": ex["prefix"], "suffix": ex.get("suffix", "")}
                                                         if ex.get("prefix") and not ex.get("disc_rim") else {})},
                                "按规划方向标注两条轮廓边线；等距尺寸加前后缀 n×p(=<DIM>)"))
        elif d.kind == "linear" and not (plan.layout == "shaft" and  # 轴类另有两处落点，见下
                                         (ex.get("pick_pts") if d.view in ("left", "detail") else d.at is not None)):
            unplaced.append(d.text)
    if unplaced:
        ops.append(NativeOp("warn", {"message": "以下线性尺寸没有 SolidWorks 落点，原生图未标，请补注："
                                               + "、".join(unplaced)}))
    if plan.gear_table:  # 齿轮轴参数表
        t = plan.gear_table
        ops.append(NativeOp("table", {"origin": list(t["origin"]), "columns": [c for c, _ in t["columns"]],
                                      "widths": [w for _, w in t["columns"]], "rows": [list(r) for r in t["rows"]],
                                      "title": "齿轮参数表"}, "图框右上角齿轮参数表"))
    broken_hollow = (plan.layout == "shaft" and bool(plan.views[0].breaks) and not plan.views[0].full_section
                     and any(d.ref == "bore0_dia" for d in plan.dims))
    pin_view = (solid_pin and not shaft_dimensions and plan.layout == "shaft" and not plan.sections
                and plan.views[0].type == "front" and not plan.views[0].breaks
                and not plan.views[0].full_section and not plan.views[0].local_sections)
    pin_diameter = next((d for d in plan.dims if d.ref == "step0_dia" and d.view == "front"
                         and d.kind == "diameter"), None) if pin_view else None
    if shaft_dimensions:
        bore = next(d for d in plan.dims if d.ref == "bore0_dia")
        ops.append(NativeOp("shaft_centerline", {"view": bore.view, "points": bore.extra["sheet_pts"]}))
    elif broken_hollow:
        diameter = next(d for d in plan.dims if d.ref == "step0_dia")
        ops.append(NativeOp("shaft_centerline", {"view": "front", "points": diameter.extra["sheet_pts"]}))
    elif pin_diameter and not plan.shaft_axis:
        # Use the same two projected contours as the diameter, including adjusted pick locations.
        points = pin_diameter.extra.get("pick_pts") or pin_diameter.extra["sheet_pts"]
        ops.append(NativeOp("shaft_centerline", {"view": "front", "points": points}))
    elif plan.layout == "shaft" and plan.shaft_axis:
        # 直径文字居中写的轴段：轴线在文字处断开，图纸草图中分段画中心线（主视图不要再自动插入整条中心线）
        ops.append(NativeOp("sheet_centerlines", {"lines": [[list(q) for q in seg] for seg in plan.shaft_axis]},
                            "轴线分段（在居中直径文字处断开）：ISketchManager.CreateCenterLine（图纸坐标 m）"))
    if plan.layout == "shaft":
        for d in plan.dims:  # 局部放大图内尺寸（槽宽、槽深）：放大图坐标下选边
            ex = d.extra or {}
            if d.view == "detail" and ex.get("pick_pts"):
                ops.append(NativeOp("shaft_dimension", {"view": f"detail:{ex['detail']}", "kind": "linear", "text": d.text,
                                                        "at": None, "ref": d.ref, "pts": ex["pick_pts"],
                                                        "pos": ex.get("sheet_pos"), "orient": ex.get("orient")},
                                    "放大图中选两条边线 AddDimension2"))
        for d in plan.dims:  # 左视图（套类内键槽）：选边点标注，同齿轮图
            ex = d.extra or {}
            if d.view == "left" and d.kind == "linear" and ex.get("pick_pts"):
                ops.append(NativeOp("shaft_dimension", {"view": "left", "kind": "linear", "text": d.text, "at": None,
                                                        "ref": d.ref, "pts": ex["pick_pts"], "pos": ex.get("sheet_pos"),
                                                        "orient": ex.get("orient")}, "键槽宽 JS9 / d+t2：选两条边线"))
        diamond = {f"{f['name']}_" for f in model_features or () if f.get("kind") == "opposed_flats" and "side" in f}
        manual = [d for d in plan.dims if d.view == "section" and any(d.ref.startswith(t) for t in diamond)]
        if manual:  # 菱形销断面尺寸还没有原生落点
            ops.append(NativeOp("warn", {"message": "菱形销断面尺寸没有 SolidWorks 落点，请在断面图上补注："
                                                   + "、".join(d.text for d in manual)}))
        for d in plan.dims:
            if d.view in ("left", "detail") or d in manual:
                continue
            if d.kind == "diameter" or (d.kind == "linear" and d.at is not None):
                ex = d.extra or {}  # 图纸坐标一律 mm（executor 内转 m）
                if (d.ref == "overall_z" and not shaft_dimensions
                        and ("deviations" in ex or broken_hollow or (pin_view and d.view == "front" and d.kind == "linear")
                             or (plan.views[0].full_section and not plan.views[0].breaks))):
                    picks = ex.get("pick_pts") or ex.get("sheet_pts")
                    ops.append(NativeOp("overall_dimension", {"view": d.view, "axis": "z", "value": d.value, "ref": d.ref,
                                         "pts": picks, "pos": dim_text_pos(ex), "orient": "h", "verify_nominal": True,
                                         "shaft_end_rims": True, "part_extent": True,
                                         **({"deviations": ex["deviations"]} if "deviations" in ex else {})}))
                    continue
                view = f"section:{ex['section']}" if ex.get("section") else d.view  # 移出断面图按标签区分
                lead = ex.get("dia_leader")  # 直径尺寸引出标注：尺寸照常（文字覆盖为空），引线草图线 + 折线上的注释
                deviations = ex.get("shaft_diameter_deviations")
                hidden_bore = d.ref == "bore0_dia" and broken_hollow
                ops.append(NativeOp("shaft_dimension", {"view": view, "kind": d.kind, "text": d.text,
                                                        "at": d.at, "ref": d.ref, "pts": ex.get("pick_pts") or ex.get("sheet_pts"),
                                                        "pos": (list(lead["anchor"]) if lead else dim_text_pos(ex)),
                                                        "orient": ex.get("orient"), **({"hide_text": True} if lead else {}),
                                                        **({"managed": shaft_dimensions[d.ref], "expected": d.value}
                                                           if shaft_dimensions else {}),
                                                        **({"deviations": deviations, "expected": d.value}
                                                           if deviations is not None else {}),
                                                        **({"expected": d.value}
                                                           if d is pin_diameter or d.ref.startswith("bore") or ex.get("bore_rims") else {}),
                                                        **({"bore_rims": ex["bore_rims"], "required": True}
                                                           if ex.get("bore_rims") else {}),
                                                        **({"lock_position": True} if hidden_bore else {}),
                                                        **({"arc_end": list(ex["arc_end"])} if ex.get("arc_end") else {})},
                                    "选两条边线 AddDimension2；直径用文字覆盖带公差带"))
                if lead:
                    for k, sg in enumerate(((lead["anchor"], lead["elbow"]), (lead["elbow"], lead["end"]))):
                        ops.append(NativeOp("view_line", {"view": view, "points": [list(q) for q in sg], "style": "SOLID",
                                                          "weight": "thin", "ref": f"{d.ref}:lead{k}"},
                                            "直径尺寸引出标注：斜引线 + 水平折线（GB/T 4458.4）"))
                    ops.append(NativeOp("leader_note", {"view": view, "text": d.text, "at_model": None, "ref": d.ref + ":text",
                                                        "text_pos": list(lead["text_at"])}, "直径文字横写在折线上"))
    for d in plan.dims:
        if d.kind in ("callout", "radius") or d.kind == "diameter" and plan.layout != "shaft":
            extra = d.extra or {}
            if extra.get("tray_holes"):
                continue
            lb = extra.get("label")
            explicit = extra.get("toleranced_diameter")
            diameter = explicit or (extra.get("through_diameter") if holes_via == "cut" else None)
            if lb and diameter is not None:
                count = diameter["count"]
                view_scale = next(v.scale for v in plan.views if v.type == d.view)
                # The planner's leader anchor is the hole centre; SelectByID2
                # needs a point on its projected circular edge.
                edge_anchor = list(lb["anchor"])
                if not lb.get("on_edge"):
                    edge_anchor[1] += diameter["mm"] * view_scale / 2
                position = lb["text_at"]
                if count > 1 and not explicit and lb.get("dir") == -1 and lb.get("elbow"):
                    # An inclined SW diameter is centred on the insertion point.
                    # Near the frame, inserting at the planned left edge clips the prefix.
                    half_width = (lb["elbow"][0] - position[0])/2
                    if half_width > 0 and position[0] - half_width < plan.frame_left_mm + 2:
                        position = (position[0] + half_width, position[1])
                ops.append(NativeOp("through_hole_diameter", {"view": d.view, "ref": d.ref, "diameter": diameter["mm"],
                             "anchor": edge_anchor, "position": position, "prefix": f"{count}×" if count > 1 else "",
                             **({"horizontal_text": True} if count > 1 and lb.get("dir") == 1 else {}),
                             **({"suffix": explicit["suffix"], "deviations": explicit["deviations"]} if explicit else
                                {"suffix": " 通 均布" if diameter["circular"] else " 通"})}, ref=d.ref))
                continue
            pos = extra.get("sheet_pos")  # 无引线的说明文字（如展开图折弯说明）：文字左下角
            # SolidWorks draws hole symbols from GTOL.SYM. Some SaveAs PDF writers omit the entire note
            # when its font cannot encode the corresponding Unicode characters.
            text_ = d.text.translate(HOLE_NOTE_SYMBOLS)
            if sub := extra.get("sub"):
                text_ += f"\n{sub}"
            if lb and not lb.get("on_edge") and (rim := extra.get("visible_hole_rim")):
                scale = next(v.scale for v in plan.views if v.type == d.view)
                lb = {**lb, "anchor": [lb["anchor"][0], lb["anchor"][1] + rim * scale / 2]}
            ops.append(NativeOp("leader_note", {"view": d.view, "text": text_, "at_model": d.at, "ref": d.ref,
                                                **({"exit_rim": reverse_callout_rim(d)} if extra.get("reverse_rims") else {}),
                                                **({"opening_rim": extra["opening_rim"]} if extra.get("opening_rim") else {}),
                                                **({"corner": extra["corner_chamfer"]} if extra.get("corner_chamfer") else {}),
                                                **({"text_pos": lb["text_at"], "anchor": lb["anchor"]} if lb else
                                                   {"text_pos": pos} if pos else {}),
                                                **({"angle": 90} if (d.extra or {}).get("rot") == 90 else {})}))
    for ln in plan.lines:  # 齿轮段分度线（细点画线）/齿根线（细实线）：非模型几何，视图草图画出
        ops.append(NativeOp("view_line", {"view": ln["view"], "points": [list(q) for q in ln["pts"]],
                                          "style": "CENTER" if ln["style"] == "center" else "SOLID", "weight": "thin",
                                          "ref": ln["ref"]}, "齿轮段分度线/齿根线（GB/T 4459.2）"))
    for d in plan.dims:  # 齿面 Ra 引线（指向分度线，含实心箭头的填充线）：视图草图细实线
        if d.kind == "roughness" and (d.extra or {}).get("leader_segs"):
            for k, sg in enumerate(d.extra["leader_segs"]):
                ops.append(NativeOp("view_line", {"view": d.view, "points": [list(q) for q in sg], "style": "SOLID",
                                                  "weight": "thin", "ref": f"{d.ref}:leader{k}"},
                                    "齿面粗糙度：引线指向分度线（GB/T 131）"))
    for d in plan.dims:  # 齿面 Ra 的分度线延长线：细点画线（GB/T 4459.2）
        if d.kind == "roughness" and (d.extra or {}).get("ext_pts"):
            ops.append(NativeOp("view_line", {"view": d.view, "points": [list(q) for q in d.extra["ext_pts"]],
                                              "style": "CENTER", "weight": "thin", "ref": d.ref + ":ext"},
                                "齿面粗糙度：分度线延长到符号尖端（细点画线）"))
    for d in plan.dims:  # 局部热处理部位：视图中画线，改为粗点画线
        if d.kind == "chain":
            ops.append(NativeOp("view_line", {"view": d.view, "points": [list(q) for q in d.extra["sheet_pts"]],
                                              "style": "CENTER", "weight": "thick", "ref": d.ref},
                                "视图草图直线 → SetLineStyle 点画线 + SetLineWidth 粗（GB/T 4457.4 粗点画线）"))
    for d in plan.dims:  # 焊缝符号：原生 InsertWeldSymbol3，失败时退回带引线注释
        if d.kind == "weld":
            ex = d.extra or {}
            text = (f"{d.text}{'/' + d.text if ex.get('both_sides') else ''} ◣{' ○' if ex.get('all_around') else ''}"
                    f"  {ex.get('count', 1)}处  {ex.get('process', '')}")
            ops.append(NativeOp("weld_symbol", {
                "view": d.view, "size": ex.get("size", d.value), "both_sides": bool(ex.get("both_sides")),
                "all_around": bool(ex.get("all_around")), "count": ex.get("count", 1), "process": ex.get("process", ""),
                "at": [v / 1000 for v in ex.get("sheet_at", (0, 0))], "pos": [v / 1000 for v in ex.get("sheet_pos", (0, 0))],
                "at_model": d.at, "fallback_text": text, "ref": d.ref},
                "选中焊缝处模型边线 → InsertWeldSymbol3 → SetText 角焊缝/焊脚/处数，周围焊、尾部焊接方法"))
    if plan.hole_table:
        from .table_process_notes import size_text

        def tag_origin(dim):
            if center := dim.extra.get("label_center"):
                # SW notes use their upper left insertion point, not the text center.
                return round(center[0] - .75 * len(dim.text), 2), round(center[1] + 2.5, 2)
            return dim.extra["sheet_at"]

        ops.append(NativeOp("hole_tags", {"view": plan.hole_table_view, "tags": [
            {"text": d.text, "at": tag_origin(d), "origin": d.kind == "origin"}
            for d in plan.dims if d.kind in ("tag", "origin") and d.view == plan.hole_table_view]},
            "孔号注释放在孔旁；坐标原点标 X0 Y0"))
        # Native row heights vary with the sheet font. A separate caption at the
        # planned top can print over the first cell of a tall table.
        ops.append(NativeOp("hole_table", {"box": plan.hole_table_box, "caption": False,
                                           "columns": ["孔号", "X", "Y", "规格"],
                                           "widths": [14, 22, 22, 122],
                                           "rows": [[r["tag"], f"{r['x']:g}", f"{r['y']:g}", size_text(r["size"])]
                                                    for r in plan.hole_table]},
                            "InsertTableAnnotation2 通用表格逐格写入 → 回读核对（D017）"))
    if plan.cut_list:
        ops.append(NativeOp("weldment_cut_list", {"view": plan.views[0].type, "anchor": "above_title_block",
                                                  "rows": [{k: r[k] for k in ("item", "kind", "spec", "qty", "length_mm",
                                                                             "size_mm") if k in r} for r in plan.cut_list],
                                                  "header_bottom": True},
                            "IView.InsertWeldmentTable；失败时以注释输出"))
        ops.append(NativeOp("auto_balloon", {"view": plan.views[0].type}))
    gdt = [d for d in plan.dims if d.kind in ("datum", "gtol", "roughness")]
    if gdt:
        ops.append(NativeOp("probe_gdt_constants", {}, "把类型库中 swGcs*/swMc*/swSF* 常量记入 oplog（实机核对枚举名）"))
    for d in gdt:  # 精度标注：原生符号；常量/接口不可用时执行器退回带引线注释并登记（D019）
        ex = d.extra or {}
        text = {"datum": f"基准 {d.text}", "gtol": d.text.replace(" | ", " "), "roughness": f"√{d.text}"}[d.kind]
        common = {"view": f"section:{ex['section']}" if ex.get("section") else d.view, "ref": d.ref,
                  "at": ex.get("sheet_at"), "pos": gtol_frame_pos(ex) if d.kind == "gtol" else ex.get("sheet_pos"),
                  "fallback_text": text, "at_model": d.at}
        if d.kind == "datum":
            if ex.get("datum_style"):
                common["style"] = ex["datum_style"]
            ops.append(NativeOp("datum_tag", {**common, "label": d.text},
                                "选中边线 → InsertDatumTag2 → SetLabel → 放到外法向位置"))
        elif d.kind == "gtol":
            _, zone, *datums = ex.get("cells", ["", "", ""])
            if "frame_left" in ex:
                # SW locates the top left corner, 3.5 mm above the leader on this template.
                common["pos"] = (ex["frame_left"], round(ex["sheet_at"][1] + 3.5, 2))
            ops.append(NativeOp("gtol", {**common, "type": d.ref.split(":")[1].split("@")[0],
                                         "diameter": zone.startswith("Φ"), "value": d.value,
                                         "datums": datums[:3], "leader": ex.get("attach") != "callout"},
                                "创建原生公差框格并核对符号、数值、公差带和基准顺序"))
        else:
            rot_ = {"at": None, "leader": False, "angle": float(ex["rot"])} if ex.get("rot") else {}  # 标在尺寸线上
            if ex.get("leader_pts") or ex.get("on_leader"):  # 立在引线折线上：引线另画（视图草图线 / 孔径引出），符号自由放置
                rot_ = {"at": None, "leader": False}
            normal = tuple(ex.get("normal", (0, 1)))
            if not rot_ and normal == (0, -1) and common["at"] is not None and common["pos"] is not None:
                # SolidWorks 把 Ra 文字放在插入点上方。斜向引出给轮廓和下方的总体尺寸各留出空隙。
                x, y = common["pos"]
                common["pos"] = (x + 13, y - 4)
            floor = {"pocket_floor_point": ex["pocket_floor_point"], "leader": True, "required": True} if ex.get("pocket_floor_point") else {}
            ops.append(NativeOp("surface_finish", {**common, "ra": d.value,
                                                   "leader": normal != (0, 1), **rot_, **floor},
                                "选中边线 → IModelDocExtension.InsertSurfaceFinishSymbol3（去除材料，Ra 值）"))
    ops.extend(_general_surface_finish_ops(plan))
    from ...detailing import notes_origin
    nx, ny = notes_origin(plan)
    ops.append(NativeOp("note", {"text": "\n".join(plan.notes), "anchor": "above_title_block",
                                 "at": [nx, ny + 5 * max(len(plan.notes) - 1, 0) + 3.5]}))
    if getattr(plan, "axes", None):
        ops.append(NativeOp("sheet_centerlines", {"lines": [[list(q) for q in ax["pts"]] for ax in plan.axes],
                                                   "owners": [ax["view"] for ax in plan.axes]},
                            "将回转件中心线从纸面坐标变换到各自视图草图"))
    if plan.bom:
        from ...detailing import bom_display, bom_segments, BOM_W
        rows = []
        for r in plan.bom:  # 标准件代号栏 = 标准号（SW 表格按行写入显示值），keys 仍按图号/文件名匹配组件
            d = bom_display(r)
            rows.append({"item": r["item"], "part_no": d[1], "qty": r["qty"], "title": d[2], "material": d[4],
                         "keys": _match_keys(r), **({"override": True} if r.get("standard") else {}),
                         **({"remark": r["remark"]} if r.get("remark") else {})})
        segment = bom_segments(plan)[0]
        ops.append(NativeOp("bom_table", {"view": plan.views[0].type, "anchor": "above_title_block",
                                          "bottom_right": [segment["x"] + BOM_W, segment["y"]],
                                          "columns": BOM_COLUMNS, "rows": rows, "header_bottom": True},
                            "InsertBomTable4 → 按方案序号重排行（MoveRow）→ 回读核对（D011）"))
    if plan.balloons and plan.model_kind == "assembly" and all("pos" in b for b in plan.balloons):
        from ...detailing import balloon_view_type

        keys = {r["item"]: _match_keys(r) for r in plan.bom} if plan.bom else {}
        placed = {inst.id: _placed_rows(inst, library_files) for inst in assembly_instances}
        ops.append(NativeOp("bom_balloons", {"dimension_zones": _balloon_dimension_zones(ops),
                                              "view": balloon_view_type(plan), "frame_left_mm": plan.frame_left_mm, "balloons": [
            {"item": b["item"], "instance": b["instance"], **placed.get(b["instance"], {"transform": None}),
             **{key: b[key] for key in ("child_path", "child_identity") if key in b},
             "keys": keys.get(b["item"], [b["part_no"].lower()]),
             "anchor": [v / 1000 for v in b["anchor"]], "pos": [v / 1000 for v in b["pos"]]} for b in plan.balloons]},
            "按规划实例和位置生成关联序号并回读所属组件"))
    if plan.place_notes:
        source = {i.id: {"source": i.source.source, "part_no": i.source.part_no} for i in assembly_instances}
        placed = {inst.id: _placed_rows(inst, library_files) for inst in assembly_instances}
        ops.append(NativeOp("component_notes", {"notes": [
            {"ref": n["ref"], "view": n["view"], "instance": n["instance"], "text": "\n".join(n["lines"]),
             "keys": _match_keys(source[n["instance"]]), **placed[n["instance"]],
             "anchor": [v / 1000 for v in n["anchor"]], "pos": [(n["box"][0] + 1) / 1000, n["box"][3] / 1000]}
            for n in plan.place_notes]}, "选中该件的可见边 → InsertNote → 折线引线"))
    from ...drawing_quality import OVERALL_REFS, planned_sheet_metal_dimensions

    if any(op.op == "overall_dimension" and op.args.get("ref") in OVERALL_REFS for op in ops):
        ops.append(NativeOp("record_overall_dimension_bindings", {}))
    if any(planned_sheet_metal_dimensions(plan)):
        ops.append(NativeOp("record_sheet_metal_dimensions", {}))
    if shaft_dimensions:
        ops.append(NativeOp("record_shaft_drawing", {"refs": list(shaft_dimensions)}))
    if plan.face_notes:
        ops.append(NativeOp("face_notes", {"notes": plan.face_notes, "frame_left": plan.frame_left_mm}))
    if plan.slot_grid:
        dims = [{"ref": dim.ref, "value": dim.value, "points": dim.extra["model_edge_points"],
                 "position": dim.extra["sheet_pos"], "orient": dim.extra["orient"]}
                for dim in plan.dims if (dim.extra or {}).get("slot_grid")]
        ops.append(NativeOp("centered_slot_grid", {"grid": plan.slot_grid, "dimensions": dims}))
    return ops + _finish_drawing_ops(plan, ops)
