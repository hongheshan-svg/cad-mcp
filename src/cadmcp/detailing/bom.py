"""装配明细表：容量、分栏、续页。"""
from __future__ import annotations

from typing import Any

from .base import bom_above_rows, BOM_ROW_H, REV_MAX_ROWS, rev_stacked, _tbh, TITLE_BLOCK_H
from .geometry import _box_hit
from .sheet_space import _balance_views, notes_col_h


BOM_COLS = [("序号", 12), ("代号", 44), ("名称", 54), ("数量", 14), ("材料", 56)]  # GB/T 10609.2 明细栏（简化）
BOM_W = sum(w for _, w in BOM_COLS)
REMARK_COLS = [("序号", 12), ("代号", 42), ("名称", 46), ("数量", 14), ("材料", 40), ("备注", 26)]  # 有备注时用，总宽相同


def bom_columns(rows: list[dict[str, Any]]) -> list[tuple[str, int]]:
    return REMARK_COLS if any(r.get("remark") for r in rows) else BOM_COLS
BOM_PAGE = (210.0, 297.0)  # 明细表续页：A4 竖放
BOM_PAGE_ROWS = int((BOM_PAGE[1] - 5 - (5 + TITLE_BLOCK_H)) // BOM_ROW_H) - 1  # 表头在上，下方配标题栏：32 行


def _bom_base_y(plan: "DrawingPlan") -> float:
    """标题栏上方明细表表头的下沿 y（标题栏 + 技术要求之上，同 render_svg）。"""
    return 5 + _tbh(plan) + 12 + notes_col_h(plan)


def bom_capacity_above(plan: "DrawingPlan") -> int:
    """标题栏上方（技术要求之上）能放的明细表行数（不含表头）：表顶离图框线 ≥ 2 mm，
    且不伸到横向与右侧栏重叠的视图（含下方 30 mm 尺寸带，同 _balance_moves）之下。"""
    W, H = plan.sheet_size
    top = H - 5 - 2
    col_x = W - 5 - 180
    for v in plan.views:
        cx, cy = v.origin_on_sheet
        vw, vh = v.size_mm
        # 主视图下方注总体尺寸（尺寸线在视图下 10 mm、数字到 11 mm：留 14 mm），其余视图留 4 mm；
        # 轴测图不算（_fit_iso_beside_column 会缩小让开右侧栏）
        if v.type != "iso" and cx + vw / 2 > col_x + 1:
            top = min(top, cy - vh / 2 - (14 if v is plan.views[0] else 4))
    return max(0, int((top - _bom_base_y(plan)) // BOM_ROW_H) - 1)


def _bom_left_y0(plan: "DrawingPlan") -> float:
    """标题栏左边续排的明细表表头下沿：贴下图框线；标题栏左侧有修订表时叠在修订表之上。"""
    n_rev = len(plan.revisions or [])
    if n_rev and not rev_stacked(plan.sheet_size[0]):
        return 5 + BOM_ROW_H * (min(n_rev, REV_MAX_ROWS) + 1)
    return 5.0


def bom_capacity_left(plan: "DrawingPlan") -> int:
    _, H = plan.sheet_size
    return max(0, int((H - 5 - 2 - _bom_left_y0(plan)) // BOM_ROW_H) - 1)


def bom_left_box(plan: "DrawingPlan") -> tuple[float, float, float, float] | None:
    """标题栏左边续排部分的占位（图纸 mm：x0, y0, x1, y1）。"""
    if plan.bom_layout != "left" or not plan.bom:
        return None
    W, _ = plan.sheet_size
    x1 = W - 5 - 180
    y0 = _bom_left_y0(plan)
    return (x1 - BOM_W, y0, x1, y0 + BOM_ROW_H * (len(plan.bom) - plan.bom_split + 1))


def bom_pages(plan: "DrawingPlan") -> int:
    if plan.bom_layout != "pages" or not plan.bom:
        return 0
    return -(-len(plan.bom) // BOM_PAGE_ROWS)


def bom_segments(plan: "DrawingPlan") -> list[dict[str, Any]]:
    """明细表各段（预览与 CAD 共用）：page 0 = 装配图本页，k ≥ 1 = 第 k 张续页（A4 竖放，图纸 mm）。
    x, y = 表头左下角；header "bottom"（本页，序号自下而上）或 "top"（续页，序号由上而下，y 为表头下沿）；
    rows 按序号排好；blank = 续页上补画的空行数（续页表格画满到标题栏）。"""
    if not plan.bom:
        return []
    W, _ = plan.sheet_size
    rows = sorted(plan.bom, key=lambda r: r["item"])
    if plan.bom_layout == "pages":
        out = []
        for k in range(bom_pages(plan)):
            chunk = rows[k * BOM_PAGE_ROWS:(k + 1) * BOM_PAGE_ROWS]
            out.append({"page": k + 1, "x": BOM_PAGE[0] - 5 - 180, "y": BOM_PAGE[1] - 5 - BOM_ROW_H,
                        "header": "top", "rows": chunk, "blank": BOM_PAGE_ROWS - len(chunk)})
        return out
    out = [{"page": 0, "x": W - 5 - 180, "y": _bom_base_y(plan), "header": "bottom",
            "rows": rows[:bom_above_rows(plan)], "blank": 0}]
    if plan.bom_layout == "left":
        b = bom_left_box(plan)
        out.append({"page": 0, "x": b[0], "y": b[1], "header": "bottom", "rows": rows[plan.bom_split:], "blank": 0})
    return out


def bom_sheet_count(plan: "DrawingPlan") -> int:
    return 1 + bom_pages(plan)


def sheet_label(n: int, k: int) -> str:
    return f"共 {n} 张 第 {k} 张"


def choose_bom_layout(plan: "DrawingPlan") -> None:
    """明细表排法（GB/T 10609.2）：标题栏上方放得下就全放上方；放不下时紧靠标题栏左边自下而上续排，
    但续排部分不得压视图（视图外扩 20 mm：尺寸、序号）；再不行按 A4 续页单独给出（主图不画明细表）。
    会按需重做视图上下居中（_balance_views 按右侧栏高度算）。"""
    n = len(plan.bom)
    plan.bom_layout, plan.bom_split = "above", 0
    cap = bom_capacity_above(plan)  # 视图尚在顶部（居中前）：右侧栏上方的最大余量
    if n <= cap:
        return
    saved = [v.origin_on_sheet for v in plan.views]
    if cap >= 1 and n <= cap + bom_capacity_left(plan):  # 左边续排须接在上方已有的行之后
        plan.bom_layout, plan.bom_split = "left", cap
        _balance_views(plan)
        lb = bom_left_box(plan)
        boxes = [(v.origin_on_sheet[0] - v.size_mm[0] / 2 - 20, v.origin_on_sheet[1] - v.size_mm[1] / 2 - 20,
                  v.origin_on_sheet[0] + v.size_mm[0] / 2 + 20, v.origin_on_sheet[1] + v.size_mm[1] / 2 + 20)
                 for v in plan.views]
        if lb[0] >= 7 and not any(_box_hit(lb, b) > 0 for b in boxes):
            return
        for v, o in zip(plan.views, saved):
            v.origin_on_sheet = o
    plan.bom_layout, plan.bom_split = "pages", 0
    _balance_views(plan)


def bom_display(r: dict[str, Any]) -> list[Any]:
    """明细栏一行（序号、代号、名称、数量、材料）。标准件按 GB/T 10609.2：代号栏填标准号，名称栏填名称+规格，
    材料栏填性能等级（螺钉 8.8 级等）；其余零件代号 = 图号，材料栏无材料时填规格。"""
    if r.get("standard"):
        grade = (r.get("properties") or {}).get("等级", "")
        return [r["item"], r["standard"], r["title"], r["qty"], f"{grade}级" if grade else ""]
    return [r["item"], r["part_no"], r["title"], r["qty"], r.get("material") or r.get("spec", "")]
