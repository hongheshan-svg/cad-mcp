"""装配序号排布与求解器。"""
from __future__ import annotations

import math
from typing import Any

from ..errors import CadError, SPEC_INVALID
from .base import _project, VIEW_AXES
from .geometry import _box_hit, _leader_enters_box, _leaders_cross, _seg_point_dist


BALLOON_R = 4.0       # 序号圆半径（图纸 mm，GB/T 4458.2 细实线圆）
BALLOON_GAP = 10.0    # 相邻序号中心距
BALLOON_OFF = 14.0    # 序号离视图外框距离


def balloon_edge_anchor(start, end, point):
    """以图纸坐标选取线段上的最近引出点，避开端点。"""
    vx, vy = end[0] - start[0], end[1] - start[1]
    length_sq = vx * vx + vy * vy
    if not length_sq:
        return start
    fraction = ((point[0] - start[0]) * vx + (point[1] - start[1]) * vy) / length_sq
    fraction = min(.98, max(.02, fraction))
    return start[0] + vx * fraction, start[1] + vy * fraction


def _count_entered(start, end, boxes) -> int:
    """引线穿过几个框：与逐个调用 _leader_enters_box 的结果相同，boxes 是 N×4 数组时批量算。"""
    if isinstance(boxes, list):
        return sum(_leader_enters_box(start, end, box) for box in boxes)
    import numpy as np

    first, last = np.zeros(len(boxes)), np.ones(len(boxes))
    alive = np.ones(len(boxes), dtype=bool)
    for axis in (0, 1):
        at, delta = start[axis], end[axis] - start[axis]
        lo, hi = boxes[:, axis], boxes[:, axis + 2]
        alive &= (max(at, end[axis]) > lo) & (min(at, end[axis]) < hi) & (hi > lo)
        if delta:
            t0, t1 = (lo - at) / delta, (hi - at) / delta
            first, last = np.maximum(first, np.minimum(t0, t1)), np.minimum(last, np.maximum(t0, t1))
        alive &= first < last
    return int(alive.sum())


def _count_covering(q, boxes) -> int:
    """点落在几个框（各放宽 1 mm）里。"""
    if isinstance(boxes, list):
        return sum(box[0] - 1 <= q[0] <= box[2] + 1 and box[1] - 1 <= q[1] <= box[3] + 1 for box in boxes)
    return int(((boxes[:, 0] - 1 <= q[0]) & (q[0] <= boxes[:, 2] + 1)
                & (boxes[:, 1] - 1 <= q[1]) & (q[1] <= boxes[:, 3] + 1)).sum())


BULK = 64  # 件数到这个量才用数组批量算；件少时逐个算更快


def layout_balloons(bom: list[dict[str, Any]], a, view, sheet_size, avoid: list | None = None, *,
                    avoid_part_crossings: bool = True, forbid: list | None = None, slot_forbid: list | None = None,
                    frame_left_mm: float = 5.0, targets=None, dim_lines=()
                    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """序号排布（GB/T 4458.2）：序号沿主视图四周排成整齐的行/列，按顺时针方向依次编号；
    明细表序号随之重排（只进明细表、图上没有的件排在最后）。同一边内按引出点位置排序，引线不交叉。
    dim_lines：总体尺寸线，槽位整体分配时引线不得穿过。
    返回 (重新编号的 bom, 序号列表[item, instance, anchor, pos, side])。"""
    if view.type not in VIEW_AXES:
        return bom, []
    cx, cy = view.origin_on_sheet
    w, h = view.size_mm
    W, H = sheet_size
    sides = ("top", "right", "left")  # 顺时针：上边左→右、右边上→下、左边下→上

    def outside(side, along, offset=0.0):
        distance = BALLOON_OFF + offset
        if side == "top":
            return along, min(cy + h / 2 + distance, H - 12)
        if side == "right":
            return min(cx + w / 2 + distance, W - 12), along
        return max(cx - w / 2 - distance, frame_left_mm + 7), along

    def rect(inst):
        b = inst.world_bbox
        p0, p1 = _project(view, a, (b.xmin, b.ymin, b.zmin)), _project(view, a, (b.xmax, b.ymax, b.zmax))
        return min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1])

    instances = {inst.id: inst for inst in a.instances}
    targets = targets or {}
    for key, point in targets.items():
        if key not in instances:
            raise CadError(SPEC_INVALID, f"unknown balloon instance {key}")
        box = instances[key].world_bbox
        if not all(math.isfinite(v) and getattr(box, axis+"min")-1e-6 <= v <= getattr(box, axis+"max")+1e-6
                   for v, axis in zip(point, "xyz", strict=True)):
            raise CadError(SPEC_INVALID, f"balloon target outside instance {key}")
    rects = {name: rect(inst) for name, inst in instances.items()}
    flat = a.flattened() if hasattr(a, "flattened") else a  # 焊接件用的简化对象没有子装配
    if flat is not a:  # 子装配：引出点落在它最大的零件上（整体包络框中心可能是空处）
        for leaf in flat.instances:
            top = leaf.id.split("/", 1)[0]
            if "/" in leaf.id and top in rects:
                r_ = rect(leaf)
                cur = rects.get(f"__leaf__{top}")
                if cur is None or (r_[2] - r_[0]) * (r_[3] - r_[1]) > (cur[2] - cur[0]) * (cur[3] - cur[1]):
                    rects[f"__leaf__{top}"] = r_
        for name in list(instances):
            if f"__leaf__{name}" in rects:
                rects[name] = rects.pop(f"__leaf__{name}")
    area = {name: (x1 - x0) * (y1 - y0) for name, (x0, y0, x1, y1) in rects.items()}

    def bore_projection(inst):
        src = getattr(inst, "source", None)
        radius = max((sg[3] for sg in src.revolve), default=0.0) / 2 if src is not None else 0.0
        if radius <= 0:
            return None
        from ..ir.assembly_resolve import apply
        zs = [z for sg in src.revolve for z in sg[:2]]
        start, end = (_project(view, a, apply(inst.transform, (0.0, 0.0, z))) for z in (min(zs), max(zs)))
        return start, end, (radius + 0.5) * view.scale

    def in_bore(point, bore):
        if bore is None:
            return False
        (ax, ay), (bx, by), radius = bore
        length = math.hypot(bx - ax, by - ay)
        if length < 1e-6:
            return math.dist(point, (ax, ay)) < radius
        return abs((point[0] - ax) * (by - ay) - (point[1] - ay) * (bx - ax)) / length < radius

    clearances = _count_entered
    if len(rects) >= BULK:
        import numpy as np

        row_of = {name: k for k, name in enumerate(rects)}
        all_rects, all_areas = np.array(list(rects.values()), dtype=float), np.array([area[name] for name in rects])

    chosen: list[tuple[float, float]] = []
    pts = []
    for r in bom:
        if not r["instances"]:
            continue
        best, choice = None, None
        specified = [key for key in r["instances"] if key in targets]
        if len(specified) > 1:
            raise CadError(SPEC_INVALID, "multiple balloon targets in one BOM row")
        names = specified or (r["instances"] if avoid_part_crossings else r["instances"][:1])
        for name in names:
            x0, y0, x1, y1 = rects[name]
            if len(rects) >= BULK:
                others = np.arange(len(rects)) != row_of[name]
                obstacles = all_rects[others] if avoid_part_crossings else []
                covering = all_rects[others & (all_areas <= area[name] * 1.5)]
            else:
                obstacles = [box for other, box in rects.items() if other != name] if avoid_part_crossings else []
                covering = [box for other, box in rects.items() if other != name and area[other] <= area[name] * 1.5]
            bore = bore_projection(instances[name])
            # 同图号选择一个有清晰引出路径的实例。其余实例仍保留在明细表数量中。
            fractions = (0.5,) if specified else (0.5, 0.3, 0.7, 0.15, 0.85)
            for fu in fractions:
                for fv in fractions:
                    q = (_project(view, a, targets[name]) if specified else
                         (x0 + (x1 - x0) * fu, y0 + (y1 - y0) * fv))
                    cover = _count_covering(q, covering)
                    near = min((math.dist(q, point) for point in chosen), default=99.0)
                    dx, dy = (q[0] - cx) / max(w, 1), (q[1] - cy) / max(h, 1)
                    preferred = "top" if dy > abs(dx) else "right" if dx >= 0 else "left"
                    anchor_cost = (in_bore(q, bore), cover)
                    if best is not None and anchor_cost > best[:2]:
                        continue
                    for side in sides if avoid_part_crossings else (preferred,):
                        limit = W if side == "top" else H
                        minimum = frame_left_mm + 10 if side == "top" else 15
                        along = min(max(q[0 if side == "top" else 1], minimum), limit - 15)
                        end = outside(side, along)
                        if avoid_part_crossings:
                            spacing = (max(0.0, 8 - near), side != preferred, math.dist(q, end))
                        else:
                            edge = min(w / 2 - abs(q[0] - cx), h / 2 - abs(q[1] - cy))
                            spacing = (max(0.0, 8 - near) * 10 + edge * 0.05, False, 0)
                        if best is not None and (*anchor_cost, 0, *spacing) >= best:
                            continue
                        score = (*anchor_cost, clearances(q, end, obstacles), *spacing)
                        if best is None or score < best:
                            best = score
                            choice = {"row": r, "instance": name, "anchor": q, "side": side, "obstacles": obstacles}
        chosen.append(choice["anchor"])
        choice["anchor"] = tuple(round(coord, 2) for coord in choice["anchor"])
        pts.append(choice)

    order = []
    for side in sides:
        group = [p for p in pts if p["side"] == side]
        if side == "top":
            group.sort(key=lambda p: p["anchor"][0])
            along = [p["anchor"][0] for p in group]
            lo_lim, hi_lim = frame_left_mm + 10, W - 15.0
        else:
            group.sort(key=lambda p: -p["anchor"][1] if side == "right" else p["anchor"][1])
            along = [p["anchor"][1] for p in group]
            lo_lim, hi_lim = 15.0, H - 15.0
        n = len(group)
        if not n:
            continue
        span = BALLOON_GAP * (n - 1)
        mid = sum(along) / n
        start0 = min(max(mid - span / 2 if side == "top" else mid + span / 2, lo_lim + (0 if side == "top" else span)),
                     hi_lim - (span if side == "top" else 0))

        def place(start, offset=0.0):
            along = {"top": start, "right": start, "left": start - span}[side]
            gap = -BALLOON_GAP if side == "right" else BALLOON_GAP
            return [tuple(round(coord, 2) for coord in outside(side, along + k * gap, offset)) for k in range(n)]

        def clash(positions):
            parts, annotations = 0, 0
            for p, q in zip(group, positions):
                bb = (q[0] - 5, q[1] - 5, q[0] + 5, q[1] + 5)
                parts += clearances(p["anchor"], q, p["obstacles"])
                for o in avoid or []:
                    annotations += _box_hit(bb, o) > 0
                    annotations += o[3] - o[1] > 1 and o[2] - o[0] > 1 and _leader_enters_box(p["anchor"], q, o)
            return parts, annotations

        start, poss = start0, place(start0)
        cost = clash(poss)
        for shift in (6, -6, 12, -12, 18, -18, 24, -24, 30, -30):
            if cost == (0, 0):
                break
            st = min(max(start0 + shift, lo_lim + (0 if side == "top" else span)), hi_lim - (span if side == "top" else 0))
            cand = place(st)
            candidate_cost = clash(cand)
            if abs(shift) > 24 and candidate_cost != (0, 0):
                continue  # 远距平移（离引出点远、引线长）只在能完全让开时才用（总体尺寸外移后的尺寸界线）
            if candidate_cost < cost:
                start, poss, cost = st, cand, candidate_cost
        for offset in (12.0, 20.0):  # 整列无法平移时再往外移动
            if cost == (0, 0):
                break
            cand = place(start, offset)
            if (candidate_cost := clash(cand)) < cost:
                poss, cost = cand, candidate_cost
        for p, q in zip(group, poss):
            p["pos"] = q
            order.append(p)
    if _balloons_bad(order, sheet_size, forbid, avoid, frame_left_mm=frame_left_mm):
        order = _assign_balloon_slots(pts, view, sheet_size, list(forbid or []) + list(slot_forbid or []), list(avoid or []),
                                      frame_left_mm=frame_left_mm, dim_lines=dim_lines)
    new_bom, balloons, item = [], [], 1
    for p in order:
        p["row"]["item"] = item
        balloons.append({"item": item, "instance": p["instance"], "part_no": p["row"]["part_no"],
                         "anchor": p["anchor"], "pos": p["pos"], "side": p["side"], **({"overflow": True} if p.get("overflow") else {})})
        new_bom.append(p["row"])
        item += 1
    for r in bom:
        if not r["instances"]:
            r["item"] = item
            new_bom.append(r)
            item += 1
    return new_bom, balloons


def balloon_view_type(plan: "DrawingPlan") -> str:
    """序号所在视图（预览与 CAD 共用）：缺省为主视图。"""
    return plan.balloon_view or (plan.views[0].type if plan.views else "")


def _balloon_separation(bom, a, view) -> tuple[int, int]:
    """视图中各明细行能清楚引出的程度：(能引出的行数, 引出点相距 < 3 mm 的行对数)。
    某行能引出 = 它的某个实例投影框中心不落在别的（面积 ≤ 1.5 倍的）实例框内，即不被前后遮挡/包住。"""
    rect = {}
    for inst in a.instances:
        b = inst.world_bbox
        p0, p1 = _project(view, a, (b.xmin, b.ymin, b.zmin)), _project(view, a, (b.xmax, b.ymax, b.zmax))
        rect[inst.id] = (min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1]))
    area = {k: (r[2] - r[0]) * (r[3] - r[1]) for k, r in rect.items()}
    free, pts = 0, []
    for r in bom:
        best = None
        for name in r["instances"]:
            if name not in rect:
                continue
            x0, y0, x1, y1 = rect[name]
            q = ((x0 + x1) / 2, (y0 + y1) / 2)
            cover = any(o != name and area[o] <= area[name] * 1.5 and b[0] - 0.5 <= q[0] <= b[2] + 0.5
                        and b[1] - 0.5 <= q[1] <= b[3] + 0.5 for o, b in rect.items())
            if best is None or (not cover and best[0]):
                best = (cover, q)
        if best is None:
            continue
        free += not best[0]
        pts.append(best[1])
    close = sum(math.dist(p, q) < 3 for i, p in enumerate(pts) for q in pts[:i])
    return free, close


def choose_balloon_view(bom, a, views, want: str = "auto"):
    """序号标在哪个视图：指定的视图，或 auto 时各明细行分得最开的正投影视图。主视图优先：
    别的视图要多出 ≥ 3 行且 ≥ 10% 能清楚引出（大装配从主视图看前后遮挡，如夹具板上成排的支座）才换。"""
    ortho = [v for v in views if v.type in VIEW_AXES]
    if want not in ("auto", "", None):
        return next((v for v in ortho if v.type == want), views[0])
    if views[0].type not in VIEW_AXES or len(bom) < 8:
        return views[0]

    def score(v):
        free, close = _balloon_separation(bom, a, v)
        return free - 0.5 * close
    s0 = score(views[0])
    best, bs = views[0], s0
    for v in ortho[1:]:
        if (sv := score(v)) > bs:
            best, bs = v, sv
    if best is not views[0] and bs - s0 >= max(3, 0.1 * len(bom)):
        return best
    return views[0]


def _balloons_bad(order: list[dict[str, Any]], sheet_size, forbid: list | None, avoid: list | None = None, *,
                  frame_left_mm: float = 5.0) -> bool:
    """逐边排布的结果不可用：序号圈相互重叠、圈出图框、圈压在禁区（标题栏/明细表栏）；
    装配图还有：引线相交、引线穿过别的序号圈、引线或序号圈压尺寸文字（avoid 中非细长的框）。"""
    W, H = sheet_size
    pos = [p["pos"] for p in order]
    for i, q in enumerate(pos):
        if not (frame_left_mm + BALLOON_R + 1 <= q[0] <= W - 5 - BALLOON_R - 1
                and 5 + BALLOON_R + 1 <= q[1] <= H - 5 - BALLOON_R - 1):
            return True
        if any(math.dist(q, r) < 2 * BALLOON_R + 1 for r in pos[:i]):
            return True
        bb = (q[0] - BALLOON_R - 1, q[1] - BALLOON_R - 1, q[0] + BALLOON_R + 1, q[1] + BALLOON_R + 1)
        if any(_box_hit(bb, f) > 0 for f in forbid or []):
            return True
    if forbid is not None:  # 装配图：引线穿过别的序号圈、引线相交（GB/T 4458.2 指引线互不相交）
        for i, p in enumerate(order):
            if any(_seg_point_dist(r, p["anchor"], p["pos"]) < BALLOON_R for k, r in enumerate(pos) if k != i):
                return True
            if any(_leaders_cross(p["anchor"], p["pos"], o["anchor"], o["pos"]) for o in order[:i]):
                return True
        texts = [b for b in avoid or [] if b[2] - b[0] > 1.5 and b[3] - b[1] > 1.5]
        for p in order:
            q = p["pos"]
            bb = (q[0] - BALLOON_R, q[1] - BALLOON_R, q[0] + BALLOON_R, q[1] + BALLOON_R)
            if any(_leader_enters_box(p["anchor"], q, t) or _box_hit(bb, t) > 0 for t in texts):
                return True
    return False


BALLOON_RING = 11.0  # 第二圈序号离第一圈（与第一圈错开半格，引线从两圈之间穿出）


def _assign_balloon_slots(pts: list[dict[str, Any]], view, sheet_size, forbid: list, avoid: list,
                          rings: int = 0, *, frame_left_mm: float = 5.0, dim_lines=()) -> list[dict[str, Any]]:
    """序号槽位整体分配（大装配：一边一行排不下时）。视图四周两圈槽位（上边左→右、右边上→下、下边、左边；
    第二圈错开半格），去掉出图框、压禁区/其他标注的槽位；最小费用指派（引线长 + 穿零件/穿尺寸 + 第二圈/下边加价），
    再逐边按引出点顺序重排、两两交换消除引线交叉与引线穿序号圈。按顺时针（上→右→下→左）返回排好的序号。
    槽位不够时多余的序号仍按原位（由出图检查报出，规划层换大图幅）。"""
    W, H = sheet_size
    cx, cy = view.origin_on_sheet
    w, h = view.size_mm
    lo_x, hi_x = frame_left_mm + BALLOON_R + 3, W - 5 - BALLOON_R - 3
    lo_y, hi_y = 5 + BALLOON_R + 3, H - 5 - BALLOON_R - 3
    off = {"top": BALLOON_OFF, "right": BALLOON_OFF, "bottom": BALLOON_OFF + 12, "left": BALLOON_OFF}
    blocked = forbid + [b for b in avoid if b[2] - b[0] > 1.5 and b[3] - b[1] > 1.5]  # 文字框（细长的尺寸线可压引线）
    vbox = (cx - w / 2 - 2, cy - h / 2 - 2, cx + w / 2 + 2, cy + h / 2 + 2)
    rings = rings or 2
    slots = []  # (side, ring, along, (x, y))
    for ring in range(rings):
        for side in ("top", "right", "bottom", "left"):
            d = off[side] + ring * BALLOON_RING
            if side in ("top", "bottom"):
                y = cy + h / 2 + d if side == "top" else cy - h / 2 - d
                if not lo_y <= y <= hi_y:
                    continue
                xs = [cx + (k + ring / 2) * BALLOON_GAP for k in range(-200, 201)]
                cand = [(x, y) for x in xs if lo_x <= x <= hi_x]
            else:
                x = cx + w / 2 + d if side == "right" else cx - w / 2 - d
                if not lo_x <= x <= hi_x:
                    continue
                y_top = cy + h / 2 + off["top"] - BALLOON_GAP  # 竖列夹在上、下两行之间：角上不与横行相撞
                y_bot = cy - h / 2 - off["bottom"] + BALLOON_GAP
                ys = [cy + (k + ring / 2) * BALLOON_GAP for k in range(-200, 201)]
                cand = [(x, y) for y in ys if max(lo_y, y_bot) <= y <= min(hi_y, y_top)]
            for q in cand:
                bb = (q[0] - BALLOON_R - 1, q[1] - BALLOON_R - 1, q[0] + BALLOON_R + 1, q[1] + BALLOON_R + 1)
                if _box_hit(bb, vbox) > 0 or any(_box_hit(bb, f) > 0 for f in blocked):
                    continue
                if any(math.dist(q, s_[3]) < 2 * BALLOON_R + 1.5 for s_ in slots):
                    continue
                slots.append((side, ring, q[1] if side in ("right", "left") else q[0], q))
    n, m = len(pts), len(slots)
    if not n:
        return pts
    if n > m:  # 槽位不够：标记溢出（规划层换大图幅重排）
        for p in pts:
            p["overflow"] = True
        return pts
    texts = [b for b in avoid if b[2] - b[0] > 1.5 and b[3] - b[1] > 1.5]

    import numpy as np
    S = np.array([sl[3] for sl in slots])  # m × 2

    known: dict[tuple, float] = {}  # 引出点和槽位在这次分配里不变，同一对只算一次

    def cost(p, j):
        side, ring, _, q = slots[j]
        a_ = p["anchor"]
        if (value := known.get((id(p), j))) is not None:
            return value
        c = math.dist(a_, q) + 25 * ring + (8 if side == "bottom" else 0)
        c += 60 * _count_entered(a_, q, p["obstacles"])
        c += 200 * sum(_leader_enters_box(a_, q, t) for t in texts)
        known[id(p), j] = c
        return c
    res = _solve_balloon_slots(pts, slots, cost, S)
    if res is not None and res[1]:  # 求解限时内没消净：逐个挪到空槽位（精确检查：不相交、不擦圈、不被擦）
        res = (res[0], _repair_grazes(res[0], pts, slots, cost))
    if res is not None and res[1]:  # 仍擦圈：擦圈改硬约束再解一次
        hard = _solve_balloon_slots(pts, slots, cost, S, hard_graze=True)
        if hard is not None and not hard[1]:
            res = hard
    # 求解有时限，各平台停下时的可行解不同，可能留下穿过总体尺寸线的引线：先挪到空槽位，挪不开就禁止穿过再解一次
    def crosses(i, j):
        return any(_leaders_cross(pts[i]["anchor"], slots[j][3], *line) for line in dim_lines)
    if res is not None and not res[1] and not _clear_dim_lines(res[0], pts, slots, cost, crosses):
        strict = _solve_balloon_slots(pts, slots, cost, S, hard_graze=True, forbidden=crosses, start=res[0])
        if strict is not None and not strict[1]:
            res = strict
    if (res is None or res[1]) and rings < 4:  # 两圈排不下（引线擦圈）：最多四圈（外圈错开半格，引线从内圈之间穿出）
        return _assign_balloon_slots(pts, view, sheet_size, forbid, avoid, 4, frame_left_mm=frame_left_mm, dim_lines=dim_lines)
    if res is None:
        for p in pts:
            p["overflow"] = True
        return pts
    pick, grazing = res
    if grazing:  # 仍有引线擦过序号圈：标记溢出（规划层换大图幅重排）
        for p in pts:
            p["overflow"] = True
    order_key = {"top": 0, "right": 1, "bottom": 2, "left": 3}
    out = []
    for i, p in enumerate(pts):
        side, ring, along, q = slots[pick[i]]
        p["pos"], p["side"] = tuple(round(c, 2) for c in q), side
        # 顺时针：上边 x 增、右边 y 减、下边 x 减、左边 y 增
        key = (order_key[side], {"top": along, "right": -along, "bottom": -along, "left": along}[side])
        out.append((key, p))
    out.sort(key=lambda t: t[0])
    return [p for _, p in out]


DIM_LINE_COST = 60.0  # 引线每少穿一条总体尺寸线，单独挪动最多多花的代价（与穿过一个零件相当），超过就整体重解


def _slot_clear(pick: dict[int, int], pts, slots, i: int, j: int) -> bool:
    """序号 i 放到槽位 j：引线不与其他引线相交，不擦别的序号圈，自己的圈也不被别的引线擦到。"""
    lim = BALLOON_R + 0.6
    a, q = pts[i]["anchor"], slots[j][3]
    for k, slot in pick.items():
        if k == i:
            continue
        a2, q2 = pts[k]["anchor"], slots[slot][3]
        if _leaders_cross(a, q, a2, q2) or _seg_point_dist(q2, a, q) < lim or _seg_point_dist(q, a2, q2) < lim:
            return False
    return True


def _clear_dim_lines(pick: dict[int, int], pts, slots, cost, crosses) -> bool:
    """把引线穿过总体尺寸线的序号挪到不穿的空槽位，按费用从低到高试。全部让开返回 True。"""
    clear = True
    for i in sorted(pick):
        if not crosses(i, pick[i]):
            continue
        used = set(pick.values())
        for j in sorted((j for j in range(len(slots)) if j not in used), key=lambda j: cost(pts[i], j)):
            if cost(pts[i], j) > cost(pts[i], pick[i]) + DIM_LINE_COST:
                clear = False
                break
            if not crosses(i, j) and _slot_clear(pick, pts, slots, i, j):
                pick[i] = j
                break
        else:
            clear = False
    return clear


def _repair_grazes(pick: dict[int, int], pts, slots, cost) -> int:
    """序号槽位指派的局部修补：引线擦过（< R + 0.6）别的序号圈时，把擦圈的引线或被擦的序号挪到空槽位，
    新位置须与所有引线不相交、引线不擦任何序号圈、序号圈不被别的引线擦到；按费用从低到高试。返回剩余擦圈数。"""
    lim = BALLOON_R + 0.6

    def seg(i):
        return pts[i]["anchor"], slots[pick[i]][3]

    def ok(i, j):
        return _slot_clear(pick, pts, slots, i, j)

    def grazes():
        return [(i, k) for i in pick for k in pick if i != k and _seg_point_dist(seg(k)[1], *seg(i)) < lim]
    for _ in range(3 * len(pick)):
        bad = grazes()
        if not bad:
            return 0
        used = set(pick.values())
        moved = False
        for i, k in bad:
            for who in (i, k):
                for j in sorted((j for j in range(len(slots)) if j not in used), key=lambda j: cost(pts[who], j)):
                    if ok(who, j):
                        pick[who] = j
                        moved = True
                        break
                if moved:
                    break
            if moved:
                break
        if not moved:
            return len(bad)
    return len(grazes())


def _solve_balloon_slots(pts, slots, cost, S, per_anchor: int = 30, time_limit: float = 3.0, hard_graze: bool = False,
                         forbidden=None, start=None) -> tuple[dict[int, int], int] | None:
    """序号槽位指派（CP-SAT）。每个引出点的候选 = 费用最低的 per_anchor 个槽位 ∪ 纯距离最短匹配用到的槽位
    （最短总长的点—槽匹配必不交叉，作初始解，保证“引线不相交”这条硬约束有解）；每槽至多一个序号；
    引线擦过（< R + 0.6）被占用的槽位圈为软约束（重罚）；目标：总费用最小。
    forbidden(i, j)：这些槽位不作候选；start：从这个指派开始找（缺省从最短距离匹配开始）。返回 (指派, 仍擦圈的引线数)，求解失败返回 None。"""
    import numpy as np
    from ortools.graph.python import linear_sum_assignment as lsa
    from ortools.sat.python import cp_model
    n, m = len(pts), len(slots)
    A0 = np.array([p["anchor"] for p in pts], dtype=float)
    dist0 = np.linalg.norm(A0[:, None, :] - S[None, :, :], axis=2)
    h = lsa.SimpleLinearSumAssignment()
    for i in range(m):  # 方阵：补零费用的虚拟点
        for j in range(m):
            h.add_arc_with_cost(i, j, int(dist0[i, j] * 100) if i < n else 0)
    if h.solve() != h.OPTIMAL:
        return None
    base = {i: h.right_mate(i) for i in range(n)}
    cand = []  # (i, j, cost)
    for i, p in enumerate(pts):
        cs = sorted((cost(p, j), j) for j in range(m) if forbidden is None or not forbidden(i, j))[:per_anchor]
        js = {j for _, j in cs}
        if forbidden is None or not js:
            js.add(base[i])
        cand += [(i, j, cost(p, j)) for j in sorted(js)]
    md = cp_model.CpModel()
    x = [md.new_bool_var("") for _ in cand]
    by_i: dict[int, list] = {}
    by_j: dict[int, list] = {}
    for v, (i, j, _) in zip(x, cand):
        by_i.setdefault(i, []).append(v)
        by_j.setdefault(j, []).append(v)
        md.add_hint(v, (start or base)[i] == j)
    for i in range(n):
        md.add_exactly_one(by_i[i])
    for vs in by_j.values():
        md.add_at_most_one(vs)
    A = np.array([pts[i]["anchor"] for i, _, _ in cand], dtype=float)
    B = S[[j for _, j, _ in cand]]
    obj = [int(c * 100) * v for v, (_, _, c) in zip(x, cand)]
    graze = []
    for k, (i, j, _) in enumerate(cand):  # 引线擦过被占用的槽位圈：软约束
        d = B[k] - A[k]
        P = S - A[k]
        t = np.clip((P @ d) / ((d @ d) or 1e-9), 0, 1)
        dist = np.linalg.norm(P - t[:, None] * d[None, :], axis=1)
        for l in np.nonzero(dist < BALLOON_R + 0.6)[0]:
            if l != j and l in by_j:
                if hard_graze:
                    md.add(x[k] + sum(by_j[l]) <= 1)
                    continue
                g = md.new_bool_var("")
                md.add(x[k] + sum(by_j[l]) <= 1 + g)
                obj.append(500000 * g)
                graze.append(g)
    D = B - A

    def cross(u, v):
        return u[..., 0] * v[..., 1] - u[..., 1] * v[..., 0]
    for k, (i, j, _) in enumerate(cand):  # 引线两两不相交（不同序号、不同槽位）：硬约束
        hit = (cross(D[k], A - A[k]) * cross(D[k], B - A[k]) < 0) & (cross(D, A[k] - A) * cross(D, B[k] - A) < 0)
        for k2 in np.nonzero(hit)[0]:
            if k2 > k and cand[k2][0] != i and cand[k2][1] != j:
                md.add_bool_or([x[k].Not(), x[k2].Not()])
    md.minimize(sum(obj))
    sv = cp_model.CpSolver()
    sv.parameters.max_deterministic_time = time_limit  # 同一张图结果可重复
    sv.parameters.max_time_in_seconds = 10 * time_limit
    sv.parameters.num_workers = 1
    st = sv.solve(md)
    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):  # 超时/无解：退回最短距离匹配（不相交，可能擦圈）
        return None if hard_graze else (base, max(1, len(graze)))
    return {i: j for v, (i, j, _) in zip(x, cand) if sv.value(v)}, sum(sv.value(g) for g in graze)
