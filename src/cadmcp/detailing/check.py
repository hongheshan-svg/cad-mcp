"""出图检查（check_drawing 及明细表、焊接图检查）。"""
from __future__ import annotations

import re
from typing import Any

from .. import general_tolerances
from ..errors import CadError
from ..ir.drawing import view_paper_bounds, view_paper_overflow
from .notes import _FIT_RE
from .base import check_revision_table, DrawingPlan, scale_label, SCALES, slot_note_plan, _view_box
from .geometry import _box_hit, dim_line_overlaps, _leader_enters_box
from .sheet_space import notes_box


def _bom_readback_issue(plan: DrawingPlan, rendered: dict[str, Any]) -> str | None:
    from ..native_bom import drawing_number

    # Some adapters return a validated native repeat region with its own
    # numbering. Its item numbers must be unique, but the part identifies
    # the matching planned row. Never substitute it for a failed bom_rows read.
    native_numbering = "bom_rows" not in rendered
    if native_numbering:
        native = rendered.get("native_bom")
        if (not isinstance(native, dict) or not native.get("table_id")
                or str(native.get("assembly", "")).casefold() != plan.model.casefold()):
            return "缺少明细表行回读"
        rows = native.get("rows")
    else:
        rows = rendered["bom_rows"]
    if not isinstance(rows, (list, tuple)) or not rows:
        return "明细表行回读为空或格式无效"
    want = {(r["item"], r["part_no"], r["qty"]) for r in plan.bom}
    by_number = {r["part_no"]: r["item"] for r in plan.bom}
    got, seen = set(), set()
    for index, row in enumerate(rows, 1):
        if native_numbering and isinstance(row, dict):
            row = (row.get("item"), row.get("part_no"), row.get("qty"))
        if not isinstance(row, (list, tuple)) or len(row) != 3:
            return f"明细表第 {index} 行格式无效"
        item, code, qty = row
        if not isinstance(code, str) or not code.strip():
            return f"明细表第 {index} 行代号无效"
        try:
            item, qty = drawing_number(str(item)), drawing_number(str(qty))
        except ValueError:
            return f"明细表第 {index} 行序号和数量须为正整数"
        if item in seen:
            return f"明细表序号 {item} 重复"
        seen.add(item)
        got.add((by_number.get(code, item) if native_numbering else item, code, qty))
    if len(got) != len(rows):
        return "明细表有重复行"
    if want != got:
        miss, extra = sorted(want - got, key=str), sorted(got - want, key=str)
        return f"图上明细表与装配 BOM 不一致，缺 {miss[:5]}，多/错 {extra[:5]}"
    return None


def check_bom_association(plan: "DrawingPlan", rendered: dict[str, Any] | None) -> list[dict[str, Any]]:
    """图上明细表、序号与方案（= 装配 BOM）是否一致：D011 明细表行、D012 序号缺失/重复/无对应行。"""
    out = []
    if rendered is None:
        return out
    if (plan.bom and rendered.get("bom_readback") == "unsupported"
            and "bom_rows" not in rendered and "native_bom" not in rendered):
        out.append({"rule": "D011", "severity": "warning", "message": "当前出图方式不支持明细表行回读",
                    "fix": "人工复核明细表或改用支持原生回读的模板"})
    elif plan.bom and (issue := _bom_readback_issue(plan, rendered)):
        out.append({"rule": "D011", "severity": "error", "message": issue,
                    "fix": "核对明细表原生回读、PartNo 属性和模板列，修正后重新出图"})
    if "balloon_items" in rendered and plan.balloons:
        items = [int(x) for x in rendered["balloon_items"] if str(x).isdigit()]
        want = {b["item"] for b in plan.balloons}
        miss = sorted(want - set(items))
        dup = sorted({i for i in items if items.count(i) > 1})
        orphan = sorted(set(items) - {int(r["item"]) for r in plan.bom}) if plan.bom else []
        if miss:
            out.append({"rule": "D012", "severity": "error", "message": f"序号 {miss} 没有标到图上",
                        "fix": "检查可见的组件几何和图面空位，必要时增加能显示该组件的视图"})
        if dup:
            out.append({"rule": "D012", "severity": "warning", "message": f"序号 {dup} 重复标注"})
        if orphan:
            out.append({"rule": "D012", "severity": "error", "message": f"序号 {orphan} 在明细表中没有对应行"})
    return out


def check_weldment_drawing(plan: "DrawingPlan", rendered: dict[str, Any]) -> list[dict[str, Any]]:
    """D013 切割清单与方案不一致（行数/数量/长度）；D014 焊缝符号没有全部标出。"""
    out = []
    if "cut_list_rows" in rendered and plan.cut_list:
        def key(spec_len: str, qty) -> tuple[int, float]:
            nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(spec_len))]  # 长度或板件最大边
            try:
                return int(float(qty)), round(max(nums), 0) if nums else 0.0
            except (TypeError, ValueError):
                return -1, 0.0
        want = sorted(key(r["length_mm"] if r["kind"] == "member" else max(r["size_mm"]), r["qty"]) for r in plan.cut_list)
        got = sorted(key(x[1], x[2]) for x in rendered["cut_list_rows"])
        if want != got:
            out.append({"rule": "D013", "severity": "error",
                        "message": f"图上切割清单与方案不一致：方案 {len(want)} 行（数量,长度）{want[:4]}，图上 {got[:4]}",
                        "fix": "检查零件切割清单属性（LENGTH/Description）与切割清单模板；SW 中可能需要更新切割清单"})
    if "weld_symbols" in rendered:
        need = sum(1 for d in plan.dims if d.kind == "weld")
        if rendered["weld_symbols"] < need:
            out.append({"rule": "D014", "severity": "error",
                        "message": f"焊缝符号 {rendered['weld_symbols']} 个，方案要求 {need} 个",
                        "fix": "查看 oplog 中 weld_symbol 的失败原因；已退回注释的会在 notes 中"})
    return out


def check_drawing(plan: DrawingPlan, rendered: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """出图校验。rendered = 适配器回读的实际图纸内容（尺寸 ref 列表、视图列表等）；
    无回读时只校验方案本身。"""
    out = general_tolerances.drawing_note_findings(plan.notes)

    def f(rule, sev, msg, fix=None):
        d = {"rule": rule, "severity": sev, "message": msg}
        if fix:
            d["fix"] = fix
        out.append(d)

    texts = [d.text for d in plan.dims if d.text] + [r["size"] for r in plan.hole_table] + list(plan.notes)
    bare = sorted({m.group(0) for t in texts for m in _FIT_RE.finditer(t)})
    if bare:
        f("D032", "warning", f"配合代号缺极限偏差：{', '.join(bare[:6])}",
          "公差带超出内置 GB/T 1800.2 表（或 fit_deviations=false）：按标准查出上、下偏差补注，或改用表内公差带")
    for key in ("name", "part_no", "scale", "date"):
        if not plan.title_block.get(key):
            f("D001", "error", f"标题栏缺少 {key}")
    if plan.model_kind == "part" and not plan.title_block.get("material"):
        f("D001", "error", "标题栏缺少材料")
    if plan.model_kind == "part":
        from ..stock_conflict import drawing_findings

        out.extend(drawing_findings(plan.title_block.get("material", ""), plan.notes))
    try:
        slot_note_plan(plan)
    except CadError as exc:
        f("D029", "error", str(exc), "按实际投影视图核对槽孔角度，并将引线附着到唯一的端圆弧")
    for d in plan.dims:
        if "slot_angle_deg" not in (d.extra or {}):
            continue
        label = d.extra.get("label", {})
        if not label.get("anchor") or not label.get("elbow"):
            f("D029", "error", f"{d.ref} 槽孔缺少引线位置")
        elif any(_leader_enters_box(label["anchor"], label["elbow"], _view_box(v))
                 for v in plan.views if v.type != d.view and v.size_mm):
            f("D029", "error", f"{d.ref} 槽孔引线穿过其他视图", "调整视图间距或图幅")
    if (plan.title_block.get("designer") == "AI" and rendered and "design_signature" in rendered
            and rendered["design_signature"].get("status") != "verified"):
        f("D031", "error", "PDF 未证实 AI 位于设计人栏", "复核原生属性链接与设计栏相邻标签，重新导出检查")
    if not plan.title_block.get("designer"):
        f("D002", "warning", "标题栏未填设计人", "在 title_block 中填写 designer")
    if plan.scale <= SCALES[-1] and plan.model_kind == "part":
        f("D003", "warning", f"比例 {scale_label(plan.scale)} 过小，考虑拆分视图或加局部放大图")
    W, H = plan.sheet_size
    note_bounds = notes_box(plan) if plan.model_kind == "part" and plan.layout == "standard" else None
    if note_bounds and view_paper_overflow(note_bounds, plan.sheet_size):
        f("D027", "warning", "技术要求超出图幅", "调整图幅或按工艺条款分行后核对印刷 PDF")
    for v in plan.views:
        name = v.label or v.type
        try:
            bounds = view_paper_bounds(v.origin_on_sheet, v.size_mm)
        except ValueError:
            f("D004", "error", f"视图 {name} 的纸面坐标或尺寸无效")
            continue
        overflow = view_paper_overflow(bounds, plan.sheet_size)
        if overflow:
            out.append({"rule": "D004", "severity": "error", "view": v.type, "label": v.label,
                        "message": f"视图 {name} 超出图幅", "bounds_mm": list(bounds),
                        "sheet_size_mm": [W, H], "overflow_mm": overflow,
                        "fix": "调整图幅、比例或视图位置，使完整视图位于纸面内"})
        if note_bounds and _box_hit(note_bounds, bounds) > 0:
            out.append({"rule": "D027", "severity": "warning", "view": v.type,
                        "message": f"技术要求与视图 {name} 重叠", "bounds_mm": list(note_bounds),
                        "fix": "调整图幅或比例，按工艺条款分行后核对印刷 PDF"})
    expected = {d.ref for d in plan.dims}
    if rendered is not None and "dim_refs" in rendered:
        missing = expected - set(rendered["dim_refs"])
        if missing:
            f("D005", "error", f"{len(missing)} 个尺寸/标注未渲染到图纸：{sorted(missing)[:8]}")
    elif rendered is not None and "dim_count" in rendered:
        want = sum(1 for d in plan.dims if d.kind in ("linear", "ordinate"))
        if rendered["dim_count"] < want:
            f("D005", "warning", f"图纸上尺寸 {rendered['dim_count']} 个，方案要求 {want} 个，请人工核对",
              "查看 PDF；必要时补标")
    if rendered is not None:
        for problem in rendered.get("operation_failures", ()):
            fields = ("view", "replaces", "label", "ref", "table", "item")
            location = " / ".join(dict.fromkeys(str(problem[key]) for key in fields if key in problem))
            operation = f"{problem['op']}（{location}）" if location else problem["op"]
            out.append({"rule": "D024", "severity": "error", "native_operation": problem,
                        "message": f"原生出图操作 {operation} 失败。{problem['error']}",
                        "fix": "按视图或标注引用检查 oplog 中的选择点和错误，修复后重新出图"})
    if plan.missing_views:
        f("D010", "warning", f"有孔/型腔所在面缺少对应视图：{plan.missing_views}，已标在其他视图上",
          f"在 views 中加入 {plan.missing_views}")
    if rendered is not None and rendered.get("collisions"):
        c = rendered["collisions"]
        f("D009", "warning", f"{len(c)} 处标注文字重叠，如 {c[0][0]!r} 与 {c[0][1]!r}",
          "减少视图（views）、指定更大图幅（sheet）或调整孔位标注")
    if rendered is not None and rendered.get("crossings"):
        c = rendered["crossings"]
        f("D022", "warning", f"{len(c)} 处引线/尺寸线穿过标注文字，如 {c[0]!r}",
          "调整孔位标注或指定更大图幅（sheet）；人工核对")
    dl = dim_line_overlaps(plan)
    if dl:
        f("D023", "warning", f"{len(dl)} 处尺寸线共线重叠，如 {dl[0][0]!r} 与 {dl[0][1]!r}", "人工核对尺寸排行")
    if plan.model_kind == "part" and not any(d.kind == "linear" for d in plan.dims):
        f("D006", "error", "缺少总体尺寸")
    if plan.model_kind == "assembly" and not plan.bom:
        f("D007", "warning", "装配图没有明细表")
    if plan.model_kind == "assembly":
        for row in plan.bom:
            if str(row.get("title") or "").strip().casefold() in {"", "not specified", "未指定"}:
                f("D028", "warning", f"明细表第 {row.get('item')} 项 {row.get('part_no')} 缺少有效品名",
                  "核对实物、配置和零件属性，不能根据文件名自动认定采购品名")
    if rendered is not None and plan.model_kind == "assembly":
        out += check_bom_association(plan, rendered)
    if rendered is not None and plan.layout == "weldment":
        out += check_weldment_drawing(plan, rendered)
    if rendered is not None:
        out += check_revision_table(plan, rendered)
    out += [dict(finding) for finding in plan.extra_findings
            if finding["rule"] != "D018" or not (rendered or {}).get("hole_table_fits")]
    if plan.section_skipped:
        f("D015", "warning", "零件有沉孔/螺纹孔/盲孔/型腔等内部结构，主视图未剖开，只能靠虚线和标注表达",
          "sections 用 auto 或指定剖切位置")
    if rendered is not None and ("dim_refs" in rendered or "sections" in rendered):
        done = set(rendered.get("sections", [])) | {r[8:] for r in rendered.get("dim_refs", []) if r.startswith("section:")}
        for sec in plan.sections:
            if sec.label not in done:
                f("D016", "error", f"剖视图 {sec.label if sec.kind == 'local' else sec.label + '-' + sec.label} 未生成",
                  "查看 oplog 中 section_cut / broken_out_section 的失败原因")
    if rendered is not None and rendered.get("gdt_fallback"):
        fb = rendered["gdt_fallback"]
        f("D019", "warning", f"{len(fb)} 处精度符号未能生成原生符号，已用带引线注释代替：{', '.join(fb[:4])}",
          "查看 oplog 中 probe_gdt_constants 列出的常量名与 datum_tag/gtol/surface_finish 的失败原因，发回开发组")
    if rendered is not None and plan.hole_table and "hole_table_rows" in rendered:
        want = {(r["tag"], r["x"], r["y"]) for r in plan.hole_table}
        got = set()
        for r in rendered["hole_table_rows"]:
            try:
                got.add((str(r[0]), round(float(r[1]), 2), round(float(r[2]), 2)))
            except (TypeError, ValueError, IndexError):
                pass
        if want != got:
            f("D017", "error", f"孔表与孔位不一致：缺 {sorted(want - got)[:4]}，多/错 {sorted(got - want)[:4]}",
              "重新出图；检查表格写入（oplog 中 hole_table）")
    if plan.model_kind == "part" and not general_tolerances.has_dimension_note(plan.notes):
        f("D008", "warning", "未识别到明确的未注尺寸公差说明",
          "核对批准的适用标准或企业要求，注明等级或数值。待复核文字不能代替公差。")
    return out
