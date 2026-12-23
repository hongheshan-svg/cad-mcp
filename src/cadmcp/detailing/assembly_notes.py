"""总图上的就地说明（引线）、明细表备注、局部安装尺寸和整体验收要求。"""
from __future__ import annotations

from typing import Any

from ..errors import SPEC_INVALID, CadError
from ..ir.assembly_resolve import ResolvedAssembly
from .balloons import balloon_view_type
from .base import Dim, DrawingPlan, VIEW_AXES, ViewPlan, _project, _tbh, bom_above_h, vc, vrange
from .bom import bom_left_box
from .geometry import _box_hit, _leader_enters_box, _uv_sheet, text_width
from .notes import wrap_note
from .sheet_space import notes_box

TEXT_H, LINE_H, WRAP = 3.5, 5.0, 60.0


def _fail(message: str, a: ResolvedAssembly) -> CadError:
    return CadError(SPEC_INVALID, message, details={"instances": {i.id: i.source.part_no for i in a.instances}})


def _instance(a: ResolvedAssembly, name: str, where: str):
    found = [i for i in a.instances if i.id == name] or [i for i in a.instances if i.source.part_no == name]
    if len(found) != 1:
        raise _fail(f"{where}：{name} " + ("有多件，请填实例 ID" if found else "不在装配里"), a)
    return found[0]


def acceptance_notes(items: list[str]) -> list[str]:
    return ["整体验收："] + [line for n, text in enumerate(items, 1) for line in wrap_note(f"{n}) {' '.join(text.split())}")] \
        if items else []


def add_remarks(remarks: dict[str, str], bom: list[dict[str, Any]], a: ResolvedAssembly) -> None:
    for name, text in remarks.items():
        rows = [r for r in bom if name == r["part_no"] or name in r["instances"]]
        if len(rows) != 1:
            raise _fail(f"bom_remarks：{name} 不在明细表里", a)
        rows[0]["remark"] = " ".join(text.split())


def location_dims(requests, a: ResolvedAssembly, views: list[ViewPlan], taken: list[Dim]) -> list[Dim]:
    """局部安装尺寸：横向排在视图上方，纵向排在右侧，逐条外移。"""
    out, used = [], {}
    for d in taken:
        if (d.extra or {}).get("install"):
            key = d.view, d.extra["orient"]
            used[key] = used.get(key, 0) + 1
    for n, request in enumerate(requests, 1):
        where = f"location_dims[{n}]"
        view = next((v for v in views if v.type == request.view), None)
        if view is None:
            raise _fail(f"{where}：图上没有 {request.view} 视图", a)
        ha, va = VIEW_AXES[view.type]
        axis = next((x for x in (ha, va) if x[-1] == request.axis), None)
        if axis is None:
            raise _fail(f"{where}：{request.view} 视图看不到 {request.axis} 方向，换一个视图", a)
        ends = []
        for end in (request.start, request.end):
            box = a.bbox
            if end.part != "assembly":
                inst = _instance(a, end.part, where)
                if any(max(map(abs, row[:3])) < 1 - 1e-6 for row in inst.transform[:3]):
                    raise _fail(f"{where}：{end.part} 是斜装件，外侧边不是实测边", a)
                box = inst.world_bbox
            ends.append((getattr(box, request.axis + end.side), box))
        value = round(abs(ends[0][0] - ends[1][0]), 3)
        if value < 1e-3:
            raise _fail(f"{where}：两条边在同一位置，尺寸为 0", a)
        orient = "h" if axis is ha else "v"
        other = va if orient == "h" else ha
        pts = []
        for at, box in ends:
            u = dict(zip("xyz", (box.xmin, box.ymin, box.zmin))) | {request.axis: at}
            coordinate = vc((u["x"], u["y"], u["z"]), axis)
            low, high = vrange(box, other)
            # 取靠尺寸线一侧、离角点 1/10 处：点在边上，不在交点上
            far = high - (high - low) * .1
            uv = (coordinate, far) if orient == "h" else (far, coordinate)
            pts.append(tuple(round(c, 2) for c in _uv_sheet(view, a.bbox, uv)))
        k = used[view.type, orient] = used.get((view.type, orient), 0) + 1
        x, y = view.origin_on_sheet
        w, h = view.size_mm
        gap = 10 + 7 * (k - 1)
        pos = (round((pts[0][0] + pts[1][0]) / 2, 2), round(y + h / 2 + gap, 2)) if orient == "h" else (
            round(x + w / 2 + gap, 2), round((pts[0][1] + pts[1][1]) / 2, 2))
        out.append(Dim(view.type, "linear", axis, value, f"{value:g}", f"locate_{n}",
                       extra={"install": True, "sheet_pts": pts, "sheet_pos": pos, "orient": orient}))
    return out


def _text_boxes(plan: DrawingPlan) -> list[tuple[float, float, float, float]]:
    W, _ = plan.sheet_size
    out = [(W - 5 - 180 - 2, 0., W, 5 + _tbh(plan) + 12 + bom_above_h(plan) + 2)]
    for box in (notes_box(plan), bom_left_box(plan)):
        if box:
            out.append((box[0] - 2, box[1] - 2, box[2] + 2, box[3] + 2))
    if notes_box(plan) and not notes_box(plan)[0] < W - 5 - 182:  # 技术要求在标题栏上方，明细表叠在它上面
        out.append((W - 5 - 182, 0., W, 5 + _tbh(plan) + 12 + 5 * len(plan.notes) + bom_above_h(plan) + 2))
    for b in plan.balloons:
        if "pos" in b:
            x, y = b["pos"]
            out.append((x - 5, y - 5, x + 5, y + 5))
    for d in plan.dims:
        if pos := (d.extra or {}).get("sheet_pos"):
            half = text_width(d.text, TEXT_H) / 2 + 2
            h = (d.extra or {}).get("orient") != "v"
            out.append((pos[0] - (half if h else 5), pos[1] - (2 if h else half), pos[0] + (half if h else 2), pos[1] + (6 if h else half)))
    return out


def place_notes(plan: DrawingPlan, requests, a: ResolvedAssembly) -> bool:
    """给引线说明找空位；有一条放不下就返回 False（换大图幅重排）。"""
    view = next((v for v in plan.views if v.type == balloon_view_type(plan)), None)
    if view is None or view.type not in VIEW_AXES:
        view = next((v for v in plan.views if v.type in VIEW_AXES), None)
        if view is None:
            raise _fail("place_notes 需要一个正投影视图", a)
    W, H = plan.sheet_size
    texts = _text_boxes(plan)
    views = [(v.origin_on_sheet[0] - v.size_mm[0] / 2 - (18 if v.type in VIEW_AXES else 3),
              v.origin_on_sheet[1] - v.size_mm[1] / 2 - (14 if v.type in VIEW_AXES else 3),
              v.origin_on_sheet[0] + v.size_mm[0] / 2 + 3, v.origin_on_sheet[1] + v.size_mm[1] / 2 + 3) for v in plan.views]
    leaders = [(b["anchor"], b["pos"]) for b in plan.balloons if "pos" in b and "anchor" in b]
    balloon = {b["instance"]: b["anchor"] for b in plan.balloons if "anchor" in b}
    out: list[dict[str, Any]] = []
    for n, request in enumerate(requests, 1):
        inst = _instance(a, request.part, f"place_notes[{n}]")
        b = inst.world_bbox
        anchor = balloon.get(inst.id) or _project(view, a, ((b.xmin + b.xmax) / 2, (b.ymin + b.ymax) / 2, (b.zmin + b.zmax) / 2))
        lines = [line.strip() for line in wrap_note(request.text, WRAP)]
        w, h = max(text_width(line, TEXT_H) for line in lines) + 2, LINE_H * len(lines) + 1
        best = None
        for i in range(int((W - 10 - plan.frame_left_mm - w) // 4) + 1):
            for j in range(int((H - 14 - h) // 4) + 1):
                x, y = plan.frame_left_mm + 3 + 4 * i, 7 + 4 * j
                box = (x, y, x + w, y + h)
                if x + w > W - 7 or y + h > H - 7 or any(_box_hit(box, o) for o in (*texts, *views)):
                    continue
                end = (x if x > anchor[0] else x + w, y)
                score = abs(end[0] - anchor[0]) + abs(end[1] - anchor[1])
                if best and score >= best[0]:
                    continue
                if any(_leader_enters_box(anchor, end, o) for o in texts) or any(_leader_enters_box(p, q, box) for p, q in leaders):
                    continue
                best = score, box, end
        if best is None:
            return False
        _, box, end = best
        texts.append((box[0] - 1, box[1] - 1, box[2] + 1, box[3] + 1))
        leaders.append((anchor, end))
        out.append({"ref": f"place_note_{n}", "instance": inst.id, "view": view.type, "lines": lines,
                    "anchor": tuple(round(v, 2) for v in anchor), "end": tuple(round(v, 2) for v in end),
                    "box": tuple(round(v, 2) for v in box)})
    plan.place_notes = out
    return True
