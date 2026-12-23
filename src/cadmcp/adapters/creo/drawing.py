"""Creo 工程图：DrawingPlan → creopyson 调用计划，以及逐 op 执行器。

分层：DrawingPlan 是 CAD 无关的规划；这里只做翻译。能力边界（CREOSON 的现实）：
  - 能做：新建图纸（模板）、general / 投影视图、比例、图纸参数（驱动模板标题栏）、再生、存 .drw、导 PDF、回读视图列表；
  - 不能做（creopyson 没有对应函数）：创建尺寸/注释/表格/剖视图/几何公差。这些规划成企业扩展命令
    `ext.cadmcp_*`（CREOSON 自定义命令，J-Link 实现，与 compile.py 的 ext.* 约定一致）。
    扩展不可用时执行器只记警告，并在计划里放一条明确的 `warn` 提示，绝不静默。

坐标假设（需实机核对，见 docs/WINDOWS_TEST.md）：
  - origin_on_sheet 为图纸左下角起算的 mm；模板图纸单位为 mm 时 sheet_unit_scale=1.0，英寸模板填 1/25.4。
  - 模型命名视图 FRONT/TOP/LEFT/RIGHT/BOTTOM/BACK/TRIMETRIC 的朝向与规划一致（起始件按此定向）。
  - TOOLKIT 在生成投影视图之前按 plan.projection 设置并回读 projection_type。纯 CREOSON 路径使用模板设置。
"""
from __future__ import annotations

import json
import math
import re
import time
import traceback
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import Any

from ...annotation_refs import roughness_um
from ...detailing import BOM_COLS, bom_display, dim_text_pos, gtol_frame_pos, parse_through_hole_callout
from ...drawing_quality import OVERALL_BINDINGS, OVERALL_REFS
from ... import platform_files
from ...ir.drawing import sheet_template_key
from ..native import NativeOp, drawing_operation_failures
from . import bom as native_bom
from . import plate_hole_table
from .files import document_name, open_document
from .revision import record_table, set_text, table_args
from .shaft_drawing import VIEW, compile_shaft_drawing, verify_shaft_drawing
from .plate_drawing import check_ordinate, check_pitch, record_ordinate, record_pitch


def _overall_parameter(ref):
    return f"CADMCP_OV_DIM_{ref[-1].upper()}"


def overall_dimension_bindings(parameters):
    if OVERALL_BINDINGS not in parameters:
        return None
    if parameters[OVERALL_BINDINGS] != "1":
        raise ValueError("invalid Creo overall dimension binding marker")
    return {ref: json.loads(parameters[key]) for ref in sorted(OVERALL_REFS) if (key := _overall_parameter(ref)) in parameters}


# 规划视图类型 → Creo 模型命名视图（可由配置 view_map 覆盖）
CREO_VIEW = {"front": "FRONT", "back": "BACK", "top": "TOP", "bottom": "BOTTOM", "left": "LEFT",
             "right": "RIGHT", "iso": "TRIMETRIC"}
PROJECTED = {"top", "bottom", "left", "right"}  # 由主视图投影得到的视图
TITLE_PARAMS = {  # 图纸参数 → 标题栏字段（模板引用 &CADMCP_PART_NO:d 等图纸字段）
    "PART_NO": "part_no", "TITLE": "name", "MATERIAL": "material", "SCALE": "scale", "MASS": "mass",
    "DRAWN_BY": "designer", "CHECKED_BY": "checker", "DATE": "date", "REVISION": "revision"}

# 失败只记警告、不中断出图的 creoson 方法（其余 creoson 失败即终止；ext.* 一律只记警告）
NON_CRITICAL = {"drawing_create_proj_view", "drawing_regenerate", "drawing_list_views",
                "interface_export_pdf"}

VIEW_OPERATIONS = {"creoson.drawing_create_gen_view", "creoson.drawing_create_proj_view", "tk.drw.shaft_view"}
REQUIRED_DRAWING_OPERATIONS = VIEW_OPERATIONS | {
    "creoson.drawing_regenerate", "creoson.drawing_list_views",
    "tk.drw.dim", "tk.drw.note", "tk.drw.datum", "tk.drw.gtol", "tk.drw.surface_finish", "tk.drw.table",
    "tk.drw.section", "tk.drw.removed_section", "tk.drw.detail_view", "tk.drw.balloon", "tk.drw.readback",
    "tk.drw.native_bom_create", "tk.drw.native_bom_readback",
    "ext.cadmcp_show_dims", "ext.cadmcp_gdt", "ext.cadmcp_note", "ext.cadmcp_table", "ext.cadmcp_balloons",
    "ext.cadmcp_flat_pattern_view", "ext.cadmcp_section_view",
}
HOLE_PARAMETER_REFERENCE = re.compile(r"&(CADMCP_DIA_[A-Z0-9_]+):att_mdl\b", re.I)


def require_native_gtol(result: Any, expected: dict[str, Any]) -> int:
    if not isinstance(result, dict) or type(result.get("id")) is not int or result["id"] < 0:
        raise ValueError(f"Creo did not identify the native tolerance frame: {result}")
    value = result.get("value_mm")
    if (result.get("type") != expected["type"] or type(value) not in (int, float) or value <= 0
            or not math.isclose(value, expected["value"], rel_tol=1e-9, abs_tol=1e-9)
            or result.get("diameter") is not expected["diameter"] or result.get("datums") != expected["datums"]
            or result.get("attached") is not (expected["at"] is not None) or result.get("shown") is not True):
        raise ValueError(f"Creo tolerance frame readback differs from the planned frame: {result}")
    return result["id"]


def require_linked_hole_note(note: dict[str, Any], expected: dict[str, Any] | None = None) -> None:
    symbolic = note.get("symbolic_text", "")
    reference = HOLE_PARAMETER_REFERENCE.search(symbolic)
    actual = parse_through_hole_callout(note.get("text", ""), None)
    edges = note.get("circular_leader_diameters_mm")
    if not reference or not actual or not edges:
        raise ValueError(f"Creo 通孔标注需要原生孔径参数、已求值的毫米尺寸和圆边引线：{note}")
    diameter, count, circular = actual

    def same_diameter(value):
        return type(value) in (float, int) and math.isclose(diameter, value, rel_tol=5e-6, abs_tol=1e-5)

    if not all(same_diameter(edge) for edge in edges):
        raise ValueError(f"Creo 通孔标注和引线圆边的孔径不一致：{note}")
    if expected and (reference[1].upper() != expected["parameter"] or count != expected["count"]
                     or circular != expected["circular"] or not same_diameter(expected["mm"])):
        raise ValueError(f"Creo 通孔标注和计划不一致：{note}，计划 {expected}")


def _pt(xy: tuple[float, float], k: float) -> dict[str, float]:
    return {"x": round(xy[0] * k, 4), "y": round(xy[1] * k, 4), "z": 0.0}


def view_name(vtype: str) -> str:
    return f"V_{vtype.upper()}"


def detail_view_name(label: str) -> str:
    """局部放大图视图别名：I → V_DET_I"""
    return "V_DET_" + label


def section_view_name(label: str) -> str:
    """移出断面图视图名：A-A → V_SEC_A"""
    return "V_SEC_" + (label.split("-")[0] or "X")


def shaft_section_z(plan, v) -> float:
    """移出断面的轴向位置（IR Z，mm）：轴类主视图轴线水平、左端为 z=0（detailing 中断面图放在剖切位置正下方）。"""
    if getattr(v, "cut_z", None) is not None:  # 规划层定的剖切位置（断面图互相推开后不再在剖切位置正下方）
        return round(v.cut_z, 4)
    main = plan.views[0]
    return round((v.origin_on_sheet[0] - (main.origin_on_sheet[0] - main.size_mm[0] / 2)) / main.scale, 4)


def compile_drawing(plan, model_file: str, templates: dict[str, str] | None = None, sheet_unit_scale: float = 1.0,
                    view_map: dict[str, str] | None = None, toolkit: bool = False, *,
                    hole_parameters: dict[str, str] | None = None, shaft_part=None, plate_ordinates=None,
                    plate_pitches=None, plate_table=None, measured_plate=None) -> list[NativeOp]:
    """DrawingPlan → 操作计划。op 名 `creoson.<creopyson 方法>` / `ext.<扩展命令>` / `tk.<cadmcp_tk 命令>` / `warn`（仅提示）。
    toolkit=True：视图仍由 CREOSON 建，细节（尺寸/注释/符号/表格/剖视/球标）逐项走 cadmcp_tk（docs/CREO_TOOLKIT.md §3.3）；
    否则走粗粒度 CREOSON 扩展 ext.cadmcp_*。
    args 中的 "$drawing" / "$out_dir" 在执行时替换为 drawing_create 返回的图纸名 / 输出目录。"""
    templates = templates or {}
    vm = {**CREO_VIEW, **(view_map or {})}
    k = sheet_unit_scale
    model_path = Path(model_file)
    model = document_name(model_path.name)
    shaft = compile_shaft_drawing(plan, shaft_part, model) if toolkit and shaft_part is not None else None
    key = sheet_template_key(plan.sheet, plan.sheet_size)
    tpl = templates.get(key) or templates.get(f"drawing_{key}", "")
    ops: list[NativeOp] = [
        NativeOp("creoson.file_open", {"file_": model_path.name, "dirname": str(model_path.parent), "display": True,
                                       "activate": True}, "打开模型（图纸引用它）"),
    ]
    if not tpl:
        ops.append(NativeOp("warn", {"message": f"配置中没有图幅 {plan.sheet} 的 Creo 图纸模板"
                                                f"（templates.drawing_{key}），drawing_create 将失败"}))
    ops.append(NativeOp("creoson.drawing_create", {"template": tpl, "model": model, "drawing": plan.name or None,
                                                   "scale": plan.scale, "display": True, "activate": True},
                        f"图幅 {plan.sheet}；模板来自配置 templates.drawing_{key}"))
    if toolkit:
        ops.append(NativeOp("tk.drw.projection", {"drawing": "$drawing", "projection": plan.projection},
                            "在创建视图前设置并核对原生投影法"))
    for p, key in TITLE_PARAMS.items():
        ops.append(NativeOp("creoson.parameter_set", {"name": f"CADMCP_{p}", "value": str(plan.title_block.get(key, "")),
                                                      "file_": "$drawing", "type_": "STRING"},
                            f"模板标题栏用 &CADMCP_{p}:d 引用"))
    if plan.layout == "shaft" and not shaft:
        ops.append(NativeOp("warn", {"message": "轴类图主视图需轴线水平：creopyson 不能改视图朝向，"
                                                "请在起始件/模板中把 FRONT 命名视图定向为轴线水平"}))
        if getattr(plan, "shaft_axis", None):
            gaps = [(round(a[1][0], 1), round(b[0][0], 1)) for a, b in zip(plan.shaft_axis, plan.shaft_axis[1:])]
            ops.append(NativeOp("warn", {"message": "主视图轴线需在居中的直径文字处断开（图纸 x 区间 "
                                                    + "、".join(f"{a:g}–{b:g}" for a, b in gaps)
                                                    + " mm）：基准轴不能分段显示，请隐藏轴线后按此草绘中心线"}))
    if not toolkit and plan.projection != "first_angle":
        ops.append(NativeOp("warn", {"message": f"投影角 {plan.projection}：需模板 projection_type 与之一致，creopyson 无法设置"}))

    if plan.layout == "gear":
        return ops + _gear_view_ops(plan, model, vm, k, toolkit)
    if shaft:
        ops += shaft[0]
    front = next((v for v in plan.views if v.type == "front"), None)
    # 由剖视图替代的视图：扩展路径整体由扩展生成；TOOLKIT 路径先照常建投影视图，再由 drw.section 设为剖视
    replaced = set() if toolkit else {s.view for s in plan.sections if s.kind != "local"}
    for v in (() if shaft else plan.views):
        if toolkit and v.type == "section":  # 移出断面：沿轴线观察的一般视图，随后 drw.removed_section 设为断面
            ops.append(NativeOp("creoson.drawing_create_gen_view", {
                "model_view": vm.get("section", "TOP"), "point": _pt(v.origin_on_sheet, k), "drawing": "$drawing",
                "view": section_view_name(v.label), "sheet": 1, "model": model, "scale": v.scale},
                f"移出断面 {v.label}：沿轴线（IR Z）观察"))
            continue
        if v.type in ("section", "flat_pattern", "detail") or v.type in replaced:
            continue  # 局部放大图：TOOLKIT 路径由 tk.drw.detail_view 建（依附父视图），扩展路径暂不支持
        if v.type in PROJECTED and front is not None and "front" not in replaced and v.scale == front.scale:
            x, y = v.origin_on_sheet
            fx, fy = front.origin_on_sheet
            offset = (0.0, y - fy) if v.type in ("top", "bottom") else (x - fx, 0.0)
            ops.append(NativeOp("creoson.drawing_create_proj_view", {
                "parent_view": view_name("front"), "point": _pt(offset, k), "drawing": "$drawing",
                "view": view_name(v.type), "sheet": 1}, "投影视图：方向由相对主视图的位置决定，比例继承主视图"))
        else:
            ops.append(NativeOp("creoson.drawing_create_gen_view", {
                "model_view": vm[v.type], "point": _pt(v.origin_on_sheet, k), "drawing": "$drawing",
                "view": view_name(v.type), "sheet": 1, "model": model,
                "scale": v.scale * (0.5 if v.type == "iso" else 1)}, f"{v.type} 一般视图"))
    if toolkit:
        details = tk_detail_ops(plan, hole_parameters, native_shaft=bool(shaft), plate_ordinates=plate_ordinates,
                                plate_pitches=plate_pitches, plate_table=plate_table,
                                bom_template=templates.get("assembly_bom_table", ""))
        ops += details
        ops.append(NativeOp("creoson.drawing_regenerate", {"drawing": "$drawing"}, "更新图纸标题栏和视图"))
        if any(op.op == "tk.drw.native_bom_create" for op in details):
            expected = native_bom.expected_bom(plan, view_name(plan.views[0].type))
            ops.append(NativeOp("tk.drw.native_bom_readback", {"drawing": "$drawing", "expected_bom": expected},
                                "保存前回读重复区域与球标的实际组件关联"))
        if any({"expected_hole", "expected_ordinate", "expected_pitch"} & op.args.keys() for op in details):
            ops.append(NativeOp("tk.drw.annotations", {"drawing": "$drawing"}, "保存前核对参数化孔标注及圆边引线"))
        if shaft:
            ops.append(NativeOp("tk.drw.annotations", {"drawing": "$drawing", "section_view": VIEW,
                                                       "expected_shaft": shaft[1]}, "保存前核对剖视、关联尺寸和孔径"))
        if plate_table:
            ops.append(NativeOp("verify.plate_hole_table", {"view": plan.hole_table_view,
                                                            "plate": measured_plate, "box": plan.hole_table_box},
                                "保存前核对 Creo 孔表坐标、圆孔引线和表格范围"))
        ops.append(NativeOp("creoson.drawing_list_views", {"drawing": "$drawing"}, "回读视图名供 check_drawing 核对"))
        if any("overall_role" in op.args for op in details):
            ops.append(NativeOp("record.overall_dimension_bindings", {}))
        ops.append(NativeOp("creoson.file_save", {"file_": "$drawing"}, "保存 .drw"))
        ops.append(NativeOp("creoson.interface_export_pdf", {"file_": "$drawing", "dirname": "$out_dir",
                                                             "filename": f"{plan.name or Path(model).stem}.pdf"}, "导出 PDF"))
        return ops
    fv = next((v for v in plan.views if v.type == "flat_pattern"), None)
    if fv is not None:
        ops.append(NativeOp("ext.cadmcp_flat_pattern_view", {
            "drawing": "$drawing", "point": _pt(fv.origin_on_sheet, k), "scale": fv.scale, "view": "V_FLAT"},
            "钣金展开图：CREOSON 原生没有，需扩展（展开状态）"))
    for s in plan.sections:
        ops.append(NativeOp("ext.cadmcp_section_view", {
            "drawing": "$drawing", "label": s.label, "kind": s.kind, "parent": view_name(s.parent),
            "replaces": view_name(s.view), "cut_points_model": [list(p) for p in s.cut_points],
            "path": [list(p) for p in s.path], "half_from": s.half_from,
            "center": _pt(next((v.origin_on_sheet for v in plan.views if v.type == s.view), (0, 0)), k)},
            "剖视图/局部剖：需扩展创建剖截面 + 视图"))
    for v in plan.views:
        if v.type == "section":  # 移出断面图
            ops.append(NativeOp("ext.cadmcp_section_view", {
                "drawing": "$drawing", "label": v.label, "kind": "removed", "target": v.target,
                "parent": view_name("front"), "center": _pt(v.origin_on_sheet, k)}, "移出断面图"))
    if any(v.type == "detail" for v in plan.views):
        ops.append(NativeOp("warn", {"message": "局部放大图只在 TOOLKIT 路径生成（tk.drw.detail_view），扩展路径未建"}))
    ops.append(NativeOp("creoson.drawing_regenerate", {"drawing": "$drawing"}, "再生后视图才有边界"))

    # 尺寸：CREOSON 不能逐个建驱动/草绘尺寸 → 扩展"显示模型尺寸"
    sizing = [d for d in plan.dims if d.kind in ("linear", "ordinate", "diameter", "radius", "callout")]
    if sizing:
        ops.append(NativeOp("warn", {"message": f"{len(sizing)} 个尺寸/孔标注无法用 creopyson 创建，已规划扩展 "
                                                "cadmcp_show_dims（显示模型尺寸）；扩展不可用时图纸将没有尺寸"}))
        ops.append(NativeOp("ext.cadmcp_show_dims", {"drawing": "$drawing", "dims": [
            {"view": view_name(d.view), "kind": d.kind, "axis": d.axis, "value": d.value, "text": d.text,
             "ref": d.ref, "at_model": d.at, "extra": d.extra} for d in sizing]}, "显示模型尺寸 + 注释引线"))
    gdt = [d for d in plan.dims if d.kind in ("datum", "gtol", "roughness", "weld", "tag", "origin")]
    if gdt:
        ops.append(NativeOp("warn", {"message": f"{len(gdt)} 个基准/公差/粗糙度/焊缝/孔号标注依赖扩展 cadmcp_gdt"}))
        ops.append(NativeOp("ext.cadmcp_gdt", {"drawing": "$drawing", "items": [
            {"view": view_name(d.view), "kind": d.kind, "text": d.text, "ref": d.ref, "at_model": d.at,
             "extra": d.extra} for d in gdt]}, "基准/几何公差/粗糙度/焊缝符号"))
    # 注释：技术要求、"其余"粗糙度
    texts = list(plan.notes)
    sf = plan.title_block.get("surface_finish")
    if sf and plan.model_kind == "part":
        texts.insert(0, "其余 ∅√（不去除材料）" if sf in ("cast", "asis") else f"其余 √{sf} (√)")
    if texts:
        ops.append(NativeOp("ext.cadmcp_note", {"drawing": "$drawing", "text": "\n".join(texts),
                                                "anchor": "above_title_block"}, "技术要求 / 其余粗糙度"))
    if plan.revisions:
        ops.append(NativeOp("ext.cadmcp_note", {"drawing": "$drawing", "anchor": "left_of_title_block",
                                                "text": "更改记录：\n" + "\n".join(
                                                    f"{r.get('rev', '')}  {r.get('description', '')}  "
                                                    f"{r.get('date', '')}  {r.get('by', '')}" for r in plan.revisions)}))
    tables = []
    if plan.bom:
        tables.append(("bom", ["序号", "代号", "数量", "名称", "材料"], [
            [(d := bom_display(r))[0], d[1], d[3], d[2], d[4]] for r in plan.bom]))
    if plan.hole_table:
        tables.append(("hole_table", ["孔号", "X", "Y", "规格"],
                       [[r["tag"], f"{r['x']:g}", f"{r['y']:g}", r["size"]] for r in plan.hole_table]))
    if plan.cut_list:
        cols = ("item", "kind", "spec", "qty", "length_mm")
        tables.append(("cut_list", list(cols), [[r.get(c, "") for c in cols] for r in plan.cut_list]))
    for name, cols, rows in tables:
        ops.append(NativeOp("ext.cadmcp_table", {"drawing": "$drawing", "table": name, "columns": cols, "rows": rows,
                                                 "box": plan.hole_table_box if name == "hole_table" else None},
                            "Creo 表格（pfcTable）；creopyson 无表格 API"))
    if plan.balloons and plan.model_kind == "assembly":
        ops.append(NativeOp("ext.cadmcp_balloons", {"drawing": "$drawing", "balloons": plan.balloons}, "BOM 球标"))

    ops.append(NativeOp("creoson.drawing_list_views", {"drawing": "$drawing"}, "回读视图名供 check_drawing 核对"))
    ops.append(NativeOp("creoson.file_save", {"file_": "$drawing"}, "保存 .drw"))
    ops.append(NativeOp("creoson.interface_export_pdf", {"file_": "$drawing", "dirname": "$out_dir",
                                                         "filename": f"{plan.name or Path(model).stem}.pdf"}, "导出 PDF"))
    return ops


TITLE_W, TITLE_H = 180, 56  # 标题栏（与 render_svg 一致）
CUT_COLS = [("序号", 12), ("规格", 52), ("长度/尺寸", 36), ("数量", 14), ("备注", 66)]
HOLE_COLS = [("孔号", 14), ("X", 22), ("Y", 22), ("规格", 122)]


def _xy(p) -> list[float]:
    return [round(float(p[0]), 3), round(float(p[1]), 3)]


def _plain_number(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def _cols(cols) -> list[dict[str, Any]]:
    return [{"title": n, "width": w} for n, w in cols]


def _rows(rows) -> list[list[str]]:
    return [["" if v is None else (f"{v:g}" if isinstance(v, float) else str(v)) for v in r] for r in rows]


def _gear_view_ops(plan, model: str, vm: dict, k: float, toolkit: bool) -> list[NativeOp]:
    """齿轮（GB/T 4459.2）：左视图 = 沿轴线（IR Z）的端面一般视图；主视图 = 轴线水平的一般视图（RIGHT，
    TODO(实机核对) 命名视图朝向），再由 drw.section 过轴线与键槽设为全剖。"""
    main, end = plan.views[0], plan.views[1]
    ops = [NativeOp("creoson.drawing_create_gen_view", {
               "model_view": vm.get("section", "TOP"), "point": _pt(end.origin_on_sheet, k), "drawing": "$drawing",
               "view": view_name("left"), "sheet": 1, "model": model, "scale": end.scale}, "端面视图（沿轴线）"),
           NativeOp("creoson.drawing_create_gen_view", {
               "model_view": vm.get("gear_axial", "RIGHT"), "point": _pt(main.origin_on_sheet, k), "drawing": "$drawing",
               "view": view_name("front"), "sheet": 1, "model": model, "scale": main.scale}, "主视图（轴线水平）")]
    if not toolkit:
        ops.append(NativeOp("warn", {"message": "齿轮图的全剖、尺寸与参数表需 TOOLKIT 路径"}))
        return ops
    g = plan.gear_table
    R = plan.views[1].size_mm[0] / plan.views[1].scale / 2
    ops.append(NativeOp("tk.drw.section", {
        "drawing": "$drawing", "parent": view_name("left"), "replaces": view_name("front"), "label": "A", "kind": "full",
        "cut_points": [[0.0, -R - 5, 0.0], [0.0, R + 5, 0.0]], "center": _xy(main.origin_on_sheet)},
        "过轴线（YZ 平面，键槽在 +Y）的全剖"))
    ops += tk_detail_ops(plan)
    ops.append(NativeOp("tk.drw.table", {"drawing": "$drawing", "origin": _xy((g["origin"][0], g["origin"][1] - g["size"][1])),
                                         "columns": _cols(g["columns"]), "rows": _rows([list(r) for r in g["rows"]]),
                                         "row_height": g["row_height"], "header_bottom": False},
                        "齿轮参数表（图框右上角，表头在上）"))
    ops.append(NativeOp("creoson.drawing_regenerate", {"drawing": "$drawing"}, "更新图纸标题栏和视图"))
    ops.append(NativeOp("creoson.drawing_list_views", {"drawing": "$drawing"}, "回读齿轮图视图名"))
    ops.append(NativeOp("creoson.file_save", {"file_": "$drawing"}, "保存 .drw"))
    ops.append(NativeOp("creoson.interface_export_pdf", {"file_": "$drawing", "dirname": "$out_dir",
                                                         "filename": f"{plan.name or Path(model).stem}.pdf"}, "导出 PDF"))
    return ops


def tk_detail_ops(plan, hole_parameters: dict[str, str] | None = None, *, native_shaft=False, plate_ordinates=None,
                  plate_pitches=None, plate_table=None, bom_template="") -> list[NativeOp]:
    """DrawingPlan → 逐项 `tk.drw.*`。坐标全部是规划层已算好的图纸坐标（mm，左下角原点），与 SVG 预览一致：
    尺寸 sheet_pts/sheet_pos/orient，引线标注 extra["label"]，精度符号 sheet_at/sheet_pos，孔表 hole_table_box，
    修订表 revision_table_origin，球标 anchor/pos。缺坐标的项不发命令，汇总成一条 warn。"""
    from ...detailing import general_roughness_at, local_section_sheet
    ops: list[NativeOp] = []
    D = "$drawing"
    skipped: dict[str, int] = {}

    def skip(what: str) -> None:
        skipped[what] = skipped.get(what, 0) + 1

    sec_a = getattr(plan, "asm_section", None)
    if sec_a:  # 装配图主视图全剖：剖切面过主轴线（装配坐标 y = plane），轴/标准件不剖
        ops.append(NativeOp("tk.drw.section", {
            "drawing": D, "parent": view_name(sec_a["parent"]), "replaces": view_name(sec_a["view"]),
            "label": sec_a["label"] or "A", "kind": "full", "plane": {"normal": [0, 1, 0], "offset": sec_a["plane"]},
            "exclude_components": list(sec_a["exclude"])},
            "装配剖面（xsec）+ 排除零部件 TODO(实机核对)：组件剖面线方向/间隔、排除件"))
    # 剖视：先由 CREOSON 建好被替代的投影视图，这里设为 2D 剖视（首期 full/half；step/local 服务端报未实现）
    for s in plan.sections:
        if s.kind == "local":  # 在原视图上局部剖：边界 = 规划层波浪线区域（图纸 mm）
            loc = local_section_sheet(plan, s)
            if loc is None:
                skip("局部剖（缺区域几何）")
                continue
            ops.append(NativeOp("tk.drw.section", {
                "drawing": D, "parent": view_name(s.parent) if s.parent else "", "replaces": view_name(s.view),
                "label": s.label, "kind": "local", "cut_points": [list(p) for p in loc["cut_points"]],
                "boundary": [list(p) for p in loc["boundary"]]}, "局部剖：样条边界 + 剖截面"))
            continue
        ops.append(NativeOp("tk.drw.section", {
            "drawing": D, "parent": view_name(s.parent), "replaces": view_name(s.view), "label": s.label,
            "kind": s.kind, "cut_points": [list(p) for p in s.cut_points],
            "center": _xy(next((v.origin_on_sheet for v in plan.views if v.type == s.view), (0, 0)))},
            "剖截面 + 视图设为 2D 剖视"))
    for v in plan.views:  # 实心轴竖直横孔：主视图局部剖（剖截面过轴线，边界 = 孔周围矩形）
        for ls in v.local_sections:
            ops.append(NativeOp("tk.drw.section", {
                "drawing": D, "parent": "", "replaces": view_name(v.type), "label": "", "kind": "local",
                "cut_points": [[0.0, 0.0, 0.0], [0.0, 0.0, 1.0]], "boundary": [list(q) for q in ls["boundary"]]},
                f"{ls['name']} 局部剖；TODO(实机核对) 同一视图多处局部剖"))
    for v in plan.views:  # 空心轴/套类：主视图原位全剖（局部剖边界包住整个视图，剖截面过轴线）
        if v.full_section and not native_shaft:
            ops.append(NativeOp("tk.drw.section", {
                "drawing": D, "parent": "", "replaces": view_name(v.type), "label": "", "kind": "local",
                "cut_points": v.full_section["cut_points"], "boundary": [list(q) for q in v.full_section["boundary"]]},
                "原位全剖：边界 = 视图外框；TODO(实机核对) cut_points 取轴线两点时剖截面是否过轴线且垂直视线"))
    for v in plan.views:
        if v.type == "section":
            ops.append(NativeOp("tk.drw.removed_section", {
                "drawing": D, "view": section_view_name(v.label), "label": v.label.split("-")[0],
                "z": shaft_section_z(plan, v), "parent": view_name(plan.views[0].type)},
                "垂直轴线的剖截面 + 只显示切面"))
        elif v.type == "detail" and v.detail and "circle" in v.detail:
            ops.append(NativeOp("tk.drw.detail_view", {
                "drawing": D, "parent": view_name(plan.views[0].type), "view": detail_view_name(v.label),
                "circle": list(v.detail["circle"]), "center": _xy(v.origin_on_sheet), "scale": v.scale},
                f"局部放大图 {v.label}：父视图中圆形边界 → ProDrawingViewDetailCreate"))
        elif v.type == "flat_pattern":
            skip("钣金展开图")
    for v in plan.views:  # 孔/圆柱中心线：显示零件基准轴（轴类主视图也要轴线）
        if v.type in ("iso", "flat_pattern", "section") or plan.model_kind != "part":
            continue
        ops.append(NativeOp("tk.drw.show_axes", {"drawing": D, "view": view_name(v.type)}, "显示基准轴（孔中心线）"))

    for d in (() if native_shaft else plan.dims):
        ex = d.extra or {}
        vw = view_name(d.view)
        if d.view == "section":  # 断面图尺寸：按断面标签找视图；文字覆盖（槽宽 N9、d−t 须量到圆的远端）
            if not ex.get("section"):
                skip("断面图标注（未关联断面）")
                continue
            vw = section_view_name(ex["section"])
        elif d.view == "detail":
            vw = detail_view_name(ex.get("detail", ""))
        elif d.view == "flat_pattern":  # 展开图首期不建（见上），其标注一并跳过
            skip("展开图标注")
            continue
        if plan.layout == "gear" and d.kind in ("linear", "diameter") and not ex.get("pick_pts"):
            skip("分度线/分度圆尺寸（非模型几何）")
            continue
        if d.kind in ("linear", "diameter", "ordinate") and ex.get("sheet_pts"):
            p1, p2 = ex.get("pick_pts") or ex["sheet_pts"]  # pick_pts：原生选边点（与预览尺寸界线起点不同时）
            args = {"drawing": D, "view": vw, "kind": "ordinate" if d.kind == "ordinate" else "linear",
                    "p1": _xy(p1), "p2": _xy(p2), "at": _xy(dim_text_pos(ex)), "orient": ex.get("orient") or "aligned"}
            if d.kind == "linear" and d.ref in OVERALL_REFS:
                args["overall_role"] = d.view
            if association := (plate_ordinates or {}).get(d.ref):
                args["expected_ordinate"] = association
            if pitch := (plate_pitches or {}).get(d.ref):
                args.update(expected_pitch=pitch, symbol=pitch["symbol"],
                            pitch={key: pitch[key] for key in ("prefix", "suffix")})
            elif ex.get("reference"):  # 参考尺寸（封闭链开口环）：保留实测值、加括号
                args["text"] = "(@D)"
            elif d.kind == "diameter" or d.view == "section" or not _plain_number(d.text):  # Φ20k6 等：文字覆盖；纯数值保留 Creo 实测值
                args["text"] = d.text
                from ...detailing import split_deviation
                sp = split_deviation(d.text)
                if sp and split_deviation(sp[3]) is None:  # 极限偏差交给 Creo 原生公差显示（叠写），文字只留代号
                    args["text"] = sp[0] + sp[3]
                    args["tol"] = [float(sp[1]), float(sp[2])]
            lead = ex.get("dia_leader")
            if lead:  # 直径尺寸引出标注：尺寸只留尺寸线（文字覆盖为空格），引线 + 折线上的注释另画
                args.update(text=" ", at=_xy(lead["anchor"]))  # TODO(实机核对) 空格文字是否被 Creo 接受
                args.pop("tol", None)
            ops.append(NativeOp("tk.drw.dim", args, "坐标尺寸：基准边 + 要素边" if d.kind == "ordinate"
                                else "两条轮廓边上的点 → 线性尺寸", ref=d.ref))
            if lead:
                for sg in ((lead["anchor"], lead["elbow"]), (lead["elbow"], lead["end"])):
                    ops.append(NativeOp("tk.drw.line", {"drawing": D, "view": vw, "points": [_xy(q) for q in sg],
                                                        "font": "SOLIDFONT", "width": 0.0}, "直径尺寸引出标注：斜引线 + 折线"))
                ops.append(NativeOp("tk.drw.note", {"drawing": D, "view": vw, "text": d.text, "at": _xy(lead["text_at"])},
                                    "直径文字横写在折线上", ref=d.ref + ":text"))
        elif d.kind in ("callout", "radius", "diameter"):
            lb = ex.get("label")
            if not lb:
                skip(f"{d.kind} 标注（无引线布置）")
                continue
            args = {"drawing": D, "view": vw, "text": d.text + (f"\n{ex['sub']}" if ex.get("sub") else ""),  # 标准号第二行
                    "at": _xy(lb["text_at"]), "leader_to": _xy(lb["anchor"])}
            if (parameter := (hole_parameters or {}).get(d.ref)) and (diameter := ex.get("through_diameter")):
                count = diameter["count"]
                prefix = f"{count}×" if count > 1 else ""
                suffix = " 通 均布" if diameter["circular"] else " 通"
                args["text"] = f"{prefix}Φ&{parameter}:att_mdl mm{suffix}"
                args["expected_hole"] = {**diameter, "parameter": parameter}
            ops.append(NativeOp("tk.drw.note", args, "孔/圆角/倒角引线标注", ref=d.ref))
        elif d.kind in ("linear", "ordinate"):
            skip("坐标/定位尺寸（规划层未给图纸坐标）")
        elif d.kind == "chain":
            ops.append(NativeOp("tk.drw.line", {"drawing": D, "view": vw, "points": [_xy(q) for q in ex["sheet_pts"]],
                                                "font": "CTRLFONT", "width": 0.5}, "局部热处理部位：粗点画线"))
        elif d.kind in ("tag", "origin"):
            if "sheet_at" not in ex:
                skip("孔号")
                continue
            args = {"drawing": D, "text": d.text, "at": _xy(ex["sheet_at"]), "height": 2.5}
            if plate_table and d.view == plan.hole_table_view:
                args["plate_table_mark"] = True
                if d.kind == "tag":
                    tag = plate_table[d.text]
                    args.update(view=vw, leader_to=_xy(tag["leader_to"]), table_tag=tag["owner"])
            ops.append(NativeOp("tk.drw.note", args, "孔号 / 坐标原点", ref=d.ref))
        elif d.kind in ("datum", "gtol", "roughness", "weld"):
            if "sheet_at" not in ex or "sheet_pos" not in ex:
                skip(f"{d.kind} 符号（无图纸坐标）")
                continue
            at, pos = _xy(ex["sheet_at"]), _xy(gtol_frame_pos(ex) if d.kind == "gtol" else ex["sheet_pos"])
            if d.kind == "roughness" and ex.get("leader_segs"):  # 齿面 Ra：引线指向分度线（含实心箭头的填充线）
                for sg in ex["leader_segs"]:
                    ops.append(NativeOp("tk.drw.line", {"drawing": D, "view": vw, "points": [_xy(q) for q in sg],
                                                        "font": "SOLIDFONT", "width": 0.0}, "齿面粗糙度：引线指向分度线"))
            if d.kind == "roughness" and ex.get("ext_pts"):  # 齿面 Ra：分度线延长线（细点画线）；孔壁 Ra：轮廓延长线（细实线）
                ops.append(NativeOp("tk.drw.line", {"drawing": D, "view": vw, "points": [_xy(q) for q in ex["ext_pts"]],
                                                    "font": "SOLIDFONT" if ex.get("ext_solid") else "CTRLFONT", "width": 0.0},
                                    "粗糙度符号所在的延长线"))
            if d.kind == "datum":
                ops.append(NativeOp("tk.drw.datum", {"drawing": D, "view": vw, "at": at, "label": d.text},
                                    ref=d.ref))
            elif d.kind == "gtol":
                _, zone, *datums = ex["cells"]
                ops.append(NativeOp("tk.drw.gtol", {
                    "drawing": D, "view": vw, "at": None if ex.get("attach") == "callout" else at, "pos": pos,
                    "type": d.ref.split(":")[1].split("@")[0], "value": d.value, "diameter": zone.startswith("Φ"),
                    "datums": datums}, ref=d.ref))
            elif d.kind == "roughness":
                if ex.get("leader_pts") or ex.get("on_leader") or plan.layout == "gear" and ex.get("ext_pts"):  # 草绘的引线、孔径引出折线或轮廓延长线
                    ops.append(NativeOp("tk.drw.surface_finish", {"drawing": D, "view": vw, "at": None, "pos": pos,
                                                                  "ra": d.value, "removal": "required"}, ref=d.ref))
                elif ex.get("rot"):  # 标在尺寸线上（转 90°，无被选边线，自由放置）
                    ops.append(NativeOp("tk.drw.surface_finish", {"drawing": D, "view": vw, "at": None, "pos": pos,
                                                                  "ra": d.value, "removal": "required",
                                                                  "angle": float(ex["rot"])}, ref=d.ref))
                else:
                    ops.append(NativeOp("tk.drw.surface_finish", {"drawing": D, "view": vw, "at": at, "pos": pos,
                                                                  "ra": d.value, "removal": "required"}, ref=d.ref))
            else:  # 焊缝：TOOLKIT 无通用焊缝符号接口，用带引线注释
                text = (f"{d.text}{'/' + d.text if ex.get('both_sides') else ''} ◣{' ○' if ex.get('all_around') else ''}"
                        f"  {ex.get('count', 1)}处  {ex.get('process', '')}").strip()
                ops.append(NativeOp("tk.drw.note", {"drawing": D, "view": vw, "text": text, "at": pos, "leader_to": at},
                                    "焊缝：带引线注释", ref=d.ref))

    W, _ = plan.sheet_size
    x0, y0 = W - 5 - TITLE_W, 5.0
    if plan.hole_table and plan.hole_table_box:
        bx0, by0, *_ = plan.hole_table_box
        rows = [[r["tag"], r["x"], r["y"], r["size"]] for r in plan.hole_table]
        if plate_table:
            rows = [[tag, plate_hole_table.coordinate_text(x), plate_hole_table.coordinate_text(y), size]
                    for tag, x, y, size in rows]
        ops.append(NativeOp("tk.drw.table", {
            "drawing": D, "origin": _xy((bx0, by0)), "columns": _cols(HOLE_COLS), "row_height": 5,
            "rows": _rows(rows), "header_bottom": False}, "孔表（位置同 SVG 预览）",
            ref="plate_hole_table" if plate_table else None))
    if plan.gear_table and plan.layout != "gear":  # 齿轮轴参数表（齿轮零件图的表在 _gear_view_ops 里）
        g = plan.gear_table
        ops.append(NativeOp("tk.drw.table", {"drawing": D, "origin": _xy((g["origin"][0], g["origin"][1] - g["size"][1])),
                                             "columns": _cols(g["columns"]), "rows": _rows([list(r) for r in g["rows"]]),
                                             "row_height": g["row_height"], "header_bottom": False}, "齿轮参数表"))
    texts = list(plan.notes)
    if texts:  # 技术要求：首行在上，文字块左下角
        from ...detailing import notes_low, notes_x
        ops.append(NativeOp("tk.drw.note", {"drawing": D, "text": "\n".join(texts),
                                            "at": [notes_x(plan), y0 + (0 if notes_low(plan) else TITLE_H) + 11]},
                            "技术要求（避开视图时右移或放到标题栏左方，同 SVG）"))
    from ...detailing import notes_col_h
    above = y0 + TITLE_H + 12 + notes_col_h(plan)  # 标题栏上方表格的底边（同 render_svg）
    sf = plan.title_block.get("surface_finish")
    if sf and plan.model_kind == "part":
        gx, gy = general_roughness_at(plan)
        ops.append(NativeOp("tk.drw.note", {"drawing": D, "at": [gx, gy + 1],
                                            "text": "其余 ∅√（不去除材料）" if sf in ("cast", "asis") else f"其余 √{sf} (√)"},
                            "其余表面粗糙度"))
    if plan.cut_list:
        rows = []
        for r in sorted(plan.cut_list, key=lambda r: r["item"]):
            size = f"L={r['length_mm']:g}" if r.get("kind") == "member" else "×".join(f"{v:g}" for v in r.get("size_mm", []))
            note = "两端平切 90°" if r.get("kind") == "member" else ("焊后加工" if r.get("machined") else "")
            rows.append([r["item"], r.get("spec", ""), size, r.get("qty", ""), note])
        ops.append(NativeOp("tk.drw.table", {"drawing": D, "origin": [x0, above], "columns": _cols(CUT_COLS),
                                             "rows": _rows(rows), "row_height": 7, "header_bottom": True},
                            "切割清单（GB/T 10609.2 表头在下）"))
    for ln in getattr(plan, "lines", []):  # 齿轮段分度线（细点画线）/齿根线（细实线）：非模型几何
        ops.append(NativeOp("tk.drw.line", {"drawing": D, "points": [_xy(q) for q in ln["pts"]],
                                            "font": "CTRLFONT" if ln["style"] == "center" else "SOLIDFONT", "width": 0.0},
                            "齿轮段分度线/齿根线（GB/T 4459.2）"))
    for ax in getattr(plan, "axes", []):  # 装配图回转件轴线：细点画线
        ops.append(NativeOp("tk.drw.line", {"drawing": D, "points": [_xy(q) for q in ax["pts"]],
                                            "font": "CTRLFONT", "width": 0.25}, "回转件轴线（细点画线）"))
    use_native_bom = bool(plan.model_kind == "assembly" and plan.bom and bom_template)
    if use_native_bom:
        ops.append(NativeOp("tk.drw.native_bom_create", {"drawing": D, "view": view_name(plan.views[0].type),
                                                        "origin": [x0, above], "template": bom_template,
                                                        "instances": [b["instance"] for b in plan.balloons]},
                            "导入 Creo 重复区域明细表并显示关联球标"))
    elif plan.bom:
        rows = [bom_display(r) for r in sorted(plan.bom, key=lambda r: r["item"])]
        ops.append(NativeOp("tk.drw.table", {"drawing": D, "origin": [x0, above], "columns": _cols(BOM_COLS),
                                             "rows": _rows(rows), "row_height": 7, "header_bottom": True},
                            "明细表（GB/T 10609.2 表头在下，序号自下而上）"))
    if plan.revisions:
        ops.append(NativeOp("tk.drw.table", table_args(plan, D), "更改记录（标题栏左侧）", ref="revision_table"))
    if plan.balloons and plan.model_kind == "assembly" and not use_native_bom:
        main = view_name(plan.views[0].type)
        for b in plan.balloons:
            if "pos" not in b:
                skip("球标")
                continue
            ops.append(NativeOp("tk.drw.balloon", {"drawing": D, "view": main, "component": [b["instance"]],
                                                   "item": str(b["item"]), "at": _xy(b["anchor"]), "pos": _xy(b["pos"])}))
    if skipped:
        ops.append(NativeOp("warn", {"message": "TOOLKIT 出图未生成：" + "；".join(f"{k} ×{n}" for k, n in skipped.items())}))
    ops.append(NativeOp("tk.drw.readback", {"drawing": D}, "回读尺寸/注释/表格/符号数"))
    return ops


class CreoDrawingExecutor:
    """逐 op 调 creopyson Client；oplog 格式与 SW 执行器一致 {i, op, args, ok, error}。"""

    def __init__(self, client: Any, tk: Any = None):
        self.c = client
        self.tk = tk  # ToolkitClient；tk.* op 需要
        self.log: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self.readback: dict[str, Any] = {}
        self.drawing: str | None = None
        self.bom_table_id: int | None = None
        self.hole_table_id: int | None = None
        self.hole_table_marks: dict = {}
        self.out_dir = Path(".")

    def _sub(self, v: Any) -> Any:
        if v == "$drawing":
            return self.drawing
        if v == "$out_dir":
            return str(self.out_dir)
        if isinstance(v, dict):
            return {k: self._sub(x) for k, x in v.items()}
        return v

    def _drawing_name(self) -> str:
        d = self.drawing or ""
        return d[:-4] if d.lower().endswith(".drw") else d

    def _call(self, op: NativeOp) -> Any:
        args = {k: self._sub(v) for k, v in op.args.items()}
        if op.op == "warn":
            self.warnings.append(args["message"])
            return None
        kind, _, fn = op.op.partition(".")
        if op.op == "record.overall_dimension_bindings":
            bindings = self.readback.get("overall_dimension_bindings", {})
            for ref, binding in bindings.items():
                set_text(self.c, self.drawing, _overall_parameter(ref), json.dumps(binding, separators=(",", ":")))
            set_text(self.c, self.drawing, OVERALL_BINDINGS, "1")
            return {"recorded": len(bindings)}
        if kind == "verify" and fn == "plate_hole_table":
            marks = self.hole_table_marks
            origin = [note for note, (_, owner) in marks.items() if owner is None]
            if self.hole_table_id is None or len(origin) != 1:
                raise ValueError("Creo did not create the managed hole table and its origin mark")
            tags = {note: tuple(owner) for note, (_, owner) in marks.items() if owner is not None}
            registry = (self.hole_table_id, origin[0], args["view"], tags)
            state = plate_hole_table.read(self.tk, self._drawing_name(), registry)
            evidence = plate_hole_table.verify(state, registry, args["plate"])
            for note in state["notes"]:
                if math.dist(note["at_mm"], marks[note["id"]][0]) > 0.05:
                    raise ValueError("Creo hole table mark differs from the planned position")
            x0, y0, x1, y1 = state["box_mm"]
            left, bottom, right, top = args["box"]
            if abs(x0 - left) > 0.1 or abs(y0 - bottom) > 0.1 or x1 > right + 0.1 or y1 > top + 0.1:
                raise ValueError("Creo hole table does not fit its planned position")
            plate_hole_table.register(self.c, self.drawing, *registry)
            self.readback.update(evidence)
            return evidence
        if kind == "creoson":
            if fn == "file_open":
                path = Path(args.pop("dirname")) / args.pop("file_")
                return open_document(self.c, path, **args)
            if fn == "drawing_create":
                if not args.get("drawing"):
                    args.pop("drawing", None)  # 不指定则由 Creo 按模型名命名
            elif "drawing" in args:
                args["drawing"] = args["drawing"] or self.drawing
            return getattr(self.c, fn)(**args)
        if kind == "tk":  # cadmcp_tk（TOOLKIT 异步程序）
            if self.tk is None:
                raise RuntimeError("cadmcp_tk 未配置（config.yaml 中 creo 目标加 toolkit: {host, port}）")
            if args.get("drawing") is None or args.get("drawing") == self.drawing:
                args["drawing"] = self._drawing_name()
            args.pop("expected_hole", None)
            args.pop("expected_ordinate", None)
            args.pop("expected_pitch", None)
            args.pop("expected_shaft", None)
            args.pop("expected_bom", None)
            args.pop("table_tag", None)
            args.pop("overall_role", None)
            if fn == "drw.native_bom_create":
                template = Path(args.pop("template"))
                suffix = re.search(r"\.tbl(?:\.\d+)?$", template.name, re.I)
                if suffix is None:
                    raise ValueError("Creo assembly_bom_table must point to a .tbl file or its saved iteration")
                with TemporaryDirectory(dir=self.out_dir, prefix=".cadmcp-bom-") as directory:
                    staging = Path(directory)
                    copyfile(template, staging / ("cadmcp_bom" + suffix.group().lower()))
                    return self.tk.call(fn, **args, table_directory=staging.name)
            if fn == "drw.native_bom_readback":
                if self.bom_table_id is None:
                    raise ValueError("Creo did not identify the new native BOM table")
                args["table_id"] = self.bom_table_id
            return self.tk.call(fn, **args)
        if kind == "ext":  # CREOSON 自定义命令：command=cadmcp, function=<name>
            # creopyson Client._creoson_post(command, function, data=None, key_data=None)（0.7.8 源码核对）
            return self.c._creoson_post("cadmcp", fn.removeprefix("cadmcp_"), args)
        raise RuntimeError(f"unknown op {op.op!r}")

    def run(self, ops: list[NativeOp], out_dir: Path, name: str) -> dict[str, Any]:
        self.out_dir = out_dir
        status = "ok"
        linked_notes = {}
        linked_ordinates = {}
        linked_pitches = {}
        tolerance_ids = set()
        datum_ids = set()
        finish_ids = set()
        for i, op in enumerate(ops):
            t0 = time.perf_counter()
            rec: dict[str, Any] = {"i": i, "op": op.op, "args": op.args}
            if op.ref:
                rec["ref"] = op.ref
            try:
                res = self._call(op)
                rec["result"] = res
                if expected := op.args.get("expected_hole"):
                    note_id = res["id"]
                    if type(note_id) is not int or note_id in linked_notes:
                        raise ValueError(f"Creo did not identify the new hole callout {op.ref}: {res}")
                    linked_notes[note_id] = expected
                elif role := op.args.get("overall_role"):
                    native_id = res.get("id") if isinstance(res, dict) else None
                    if type(native_id) is not int or native_id < 0:
                        raise ValueError(f"Creo did not identify the native {op.ref} dimension")
                    self.readback.setdefault("overall_dimension_bindings", {})[op.ref] = {
                        "id": native_id, "role": role, "view": op.args["view"]}
                elif expected := op.args.get("expected_ordinate"):
                    native_id = res["id"]
                    if type(native_id) is not int or native_id < 0 or native_id in linked_ordinates:
                        raise ValueError(f"Creo did not identify the new plate ordinate {op.ref}: {res}")
                    view = op.args["view"]
                    linked_ordinates[native_id] = (view, expected["value"])
                    record_ordinate(self.c, self.drawing, native_id, expected, view)
                elif expected := op.args.get("expected_pitch"):
                    native_id = res["id"]
                    if type(native_id) is not int or native_id < 0 or native_id in linked_pitches or native_id in linked_ordinates:
                        raise ValueError(f"Creo did not identify the new hole-row pitch {op.ref}: {res}")
                    view = op.args["view"]
                    linked_pitches[native_id] = (view, expected)
                    record_pitch(self.c, self.drawing, native_id, expected, view)
                elif op.op == "tk.drw.datum":
                    native_id = res.get("id") if isinstance(res, dict) else None
                    if (type(native_id) is not int or native_id < 0 or native_id in datum_ids
                            or res.get("label") != op.args["label"] or res.get("shown") is not True
                            or res.get("attached") is not True):
                        raise ValueError(f"Creo did not verify the visible attached native datum {op.ref}: {res}")
                    datum_ids.add(native_id)
                elif op.op == "tk.drw.surface_finish":
                    native_id = res.get("id") if isinstance(res, dict) else None
                    value = roughness_um(res.get("roughness_text")) if isinstance(res, dict) else None
                    if (type(native_id) is not int or native_id < 0 or native_id in finish_ids
                            or value is None or not math.isclose(value, op.args["ra"], rel_tol=1e-9, abs_tol=1e-9)
                            or res.get("shown") is not True or res.get("attached") is not (op.args.get("at") is not None)):
                        raise ValueError(f"Creo did not verify the visible native surface finish {op.ref}: {res}")
                    finish_ids.add(native_id)
                elif op.op == "tk.drw.gtol":
                    native_id = require_native_gtol(res, op.args)
                    if native_id in tolerance_ids:
                        raise ValueError(f"Creo reused tolerance frame ID {native_id}")
                    tolerance_ids.add(native_id)
                elif op.op == "tk.drw.projection" and (not isinstance(res, dict) or res.get("projection") != op.args["projection"]):
                    raise ValueError(f"Creo did not verify the requested native projection: {res}")
                elif op.op == "tk.drw.annotations":
                    if shaft := op.args.get("expected_shaft"):
                        self.readback["shaft_drawing"], _ = verify_shaft_drawing(res, shaft)
                    notes = {note["id"]: note for note in res["note_details"]}
                    for note_id, expected in linked_notes.items():
                        require_linked_hole_note(notes.get(note_id, {}), expected)
                    for native_id, (view, value) in linked_ordinates.items():
                        check_ordinate(res["dimensions"], native_id, view, value)
                    for native_id, (view, expected) in linked_pitches.items():
                        check_pitch(res["dimensions"], native_id, view, expected)
                if op.op == "tk.drw.dim" and isinstance(res, dict) and res.get("tol_set") is False:
                    raise RuntimeError("Creo 未能设置计划要求的尺寸公差")
                if op.op == "tk.drw.table" and op.ref == "revision_table":
                    count = len(op.args["rows"])
                    record_table(self.c, self.drawing, res, count)
                    self.readback["revision_rows"] = count
                if op.op == "tk.drw.table" and op.ref == "plate_hole_table":
                    candidate = res.get("id")
                    if type(candidate) is not int or candidate < 0:
                        raise ValueError("Creo did not identify the new native hole table")
                    self.hole_table_id = candidate
                if op.op == "tk.drw.note" and op.args.get("plate_table_mark"):
                    candidate = res.get("id")
                    if type(candidate) is not int or candidate < 0 or candidate in self.hole_table_marks:
                        raise ValueError("Creo did not identify a distinct native hole table mark")
                    self.hole_table_marks[candidate] = (op.args["at"], op.args.get("table_tag"))
                if op.op == "tk.drw.native_bom_create":
                    candidate = res.get("id")
                    if type(candidate) is not int or candidate < 0:
                        raise ValueError(f"Creo did not identify the native BOM table: {res}")
                    self.bom_table_id = candidate
                    set_text(self.c, self.drawing, native_bom.TABLE_PARAMETER, candidate)
                    set_text(self.c, self.drawing, native_bom.BALLOONS_PARAMETER, int(bool(op.args["instances"])))
                if op.op == "tk.drw.native_bom_readback":
                    expected_bom = op.args["expected_bom"]
                    self.readback["native_bom"] = native_bom.verify(res, self.bom_table_id,
                                                                  balloons=bool(expected_bom["instances"]), expected=expected_bom)
                rec["ok"] = True
                if op.op == "creoson.drawing_create":
                    native_name = res if isinstance(res, str) and res else (
                        op.args.get("drawing") or Path(op.args["model"]).stem)
                    native_name = document_name(native_name)
                    self.drawing = native_name if native_name.lower().endswith(".drw") else native_name + ".drw"
                elif op.op == "tk.drw.readback" and isinstance(res, dict):
                    self.readback.update({k: res[k] for k in ("dims", "notes", "symbols", "tables") if k in res})
                elif op.op == "creoson.drawing_list_views":
                    self.readback["views"] = [v if isinstance(v, str) else str(v.get("name") or v.get("view", ""))
                                              for v in (res or [])]
            except Exception as e:  # noqa: BLE001
                rec.update(ok=False, error=f"{type(e).__name__}: {e}", trace=traceback.format_exc(limit=3))
                if op.op.startswith("ext."):
                    self.warnings.append(f"{op.op} 失败（CREOSON 扩展 cadmcp 未部署？）：{e}")
                elif op.op.startswith("tk."):
                    self.warnings.append(f"{op.op} 失败：{e}")
                critical = (op.op in ("tk.drw.projection", "tk.drw.annotations", "tk.drw.shaft_view", "tk.drw.native_bom_create",
                                      "tk.drw.native_bom_readback", "verify.plate_hole_table", "record.overall_dimension_bindings")
                            or op.ref == "plate_hole_table" or op.args.get("plate_table_mark")
                            or {"expected_hole", "expected_ordinate", "expected_pitch"} & op.args.keys()
                            or "shaft_rim" in op.args or "shaft_rims" in op.args
                            or op.op.startswith("creoson.") and op.op.partition(".")[2] not in NON_CRITICAL)
                if critical:
                    status = "errors"
                    rec["ms"] = round((time.perf_counter() - t0) * 1000)
                    self.log.append(rec)
                    break
                status = "warnings" if status == "ok" else status
            rec["ms"] = round((time.perf_counter() - t0) * 1000)
            self.log.append(rec)
        if status == "ok" and self.warnings:
            status = "warnings"
        (out_dir / f"{name}.oplog.json").write_text(json.dumps(self.log, ensure_ascii=False, indent=1, default=str),
                                                     encoding="utf-8")
        platform_files.record(out_dir / f"{name}.oplog.json")
        return {"status": status, "log": self.log}

    def drawing_failures(self, ops: list[NativeOp]) -> list[dict[str, Any]]:
        failures = drawing_operation_failures(ops, self.log, REQUIRED_DRAWING_OPERATIONS)
        if "views" in self.readback:
            actual = {view.casefold() for view in self.readback["views"]}
            for record in self.log:
                if record["ok"] and record["op"] in VIEW_OPERATIONS:
                    view = record["args"]["view"]
                    if view.casefold() not in actual:
                        failures.append({"op": "creoson.drawing_list_views", "view": view,
                                         "error": "Creo 再生后未回读到要求的视图"})
        return failures
