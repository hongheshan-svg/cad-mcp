"""出图标注全局排布求解（CAD 无关）：候选位置 + 冲突图 + CP-SAT。

各标注（尺寸数字、框格引线、剖切字母……）各给若干候选（对规划数据的一组改动），一次求出整张图的组合：
压线/压字（与出图检查同口径：文字被实线/圆穿过、文字互相重叠、点画线穿字）尽量少，其次离原位置近。
取代“挪一个 → 整张重画 → 再检查”的逐个重试：几样东西要同时让位的情况也解得出来。

候选的图元用差分得到：整张出一次图作基准；某标注取某候选时出图，与基准比，少了的是它原来的图元、多了的是新图元
（不用改渲染器，标注之间的联动——如 Ra 接在尺寸数字后——自动算进去）。结果必须整张出图检查完全干净才采用。"""
from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# 与出图检查（render_svg._Svg.crossings / collisions / dash_crossings）同口径
PAD = 0.4
W_HIT = 10  # 一处压线/压字
W_DASH = 1  # 点画线穿字


@dataclass
class Variant:
    patch: list[tuple[Any, str, Any]]  # (对象, 属性, 新值)：dim.extra / view.cut_letter 等
    cost: float = 0.0  # 离原位置的代价（同样无冲突时取小的）


@dataclass
class Item:
    key: str
    variants: list[Variant]  # 不含“保持原样”（自动加为第 0 个）
    owner: Any = None  # 可整个去掉来取原图元的标注（Dim，或连带移动的几个 Dim 的元组）；视图级的（剖切字母）为 None


@dataclass
class Prims:
    texts: list[tuple[str, tuple[float, float, float, float]]] = field(default_factory=list)
    segs: list[tuple[float, float, float, float]] = field(default_factory=list)  # 实线（引线/细实线/粗实线）
    circles: list[tuple[float, float, float]] = field(default_factory=list)
    dashes: list[tuple[float, float, float, float]] = field(default_factory=list)
    frames: list[tuple[float, float, float, float]] = field(default_factory=list)  # 几何公差框格外框（别的线/字不得侵入）

    def bbox(self):
        xs, ys = [], []
        for a, b, c, d in self.frames:
            xs += [a, c]
            ys += [b, d]
        for _, (a, b, c, d) in self.texts:
            xs += [a, c]
            ys += [b, d]
        for a, b, c, d in self.segs + self.dashes:
            xs += [a, c]
            ys += [b, d]
        for x, y, r in self.circles:
            xs += [x - r, x + r]
            ys += [y - r, y + r]
        return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def _key(kind: str, v) -> tuple:
    if kind == "t":
        return ("t", v[0], tuple(round(q, 2) for q in v[1]))
    return (kind, tuple(round(q, 2) for q in v))


def _snapshot(sv) -> Counter:
    c: Counter = Counter()
    for t in sv.texts:
        c[_key("t", t)] += 1
    for s in sv.leaders + sv.thins + sv.outlines:
        c[_key("s", s)] += 1
    for q in sv.circles:
        c[_key("c", q)] += 1
    for s in sv.dashes:
        c[_key("d", s)] += 1
    for f in getattr(sv, "frames", ()):
        c[_key("f", f)] += 1
    return c


def _prims(c: Counter) -> Prims:
    p = Prims()
    for k, n in c.items():
        if n <= 0:
            continue
        for _ in range(n):
            if k[0] == "t":
                p.texts.append((k[1], k[2]))
            elif k[0] == "s":
                p.segs.append(k[1])
            elif k[0] == "c":
                p.circles.append(k[1])
            elif k[0] == "f":
                p.frames.append(k[1])
            else:
                p.dashes.append(k[1])
    return p


def _hits(text_box, segs, circles, pad: float = PAD) -> bool:
    from .render_svg import _seg_hits_box
    x0, y0, x1, y1 = text_box
    bx0, by0, bx1, by1 = x0 + pad, y0 + pad, x1 - pad, y1 - pad
    if bx1 <= bx0 or by1 <= by0:
        return False
    for (ax, ay, cx, cy) in segs:
        if max(ax, cx) < bx0 or min(ax, cx) > bx1 or max(ay, cy) < by0 or min(ay, cy) > by1:
            continue
        if _seg_hits_box(ax, ay, cx, cy, bx0, by0, bx1, by1):
            return True
    for (cx, cy, r) in circles:
        dx = max(bx0 - cx, 0.0, cx - bx1)
        dy = max(by0 - cy, 0.0, cy - by1)
        far = max(abs(bx0 - cx), abs(bx1 - cx)) ** 2 + max(abs(by0 - cy), abs(by1 - cy)) ** 2
        if dx * dx + dy * dy < r * r < far:
            return True
    return False


def _frame_hits(fb, segs, texts) -> bool:
    """别的线穿进框格（整段在框格外框上/内的是框格自己的格线，不算）或别的字压到框格（同 render_svg）。"""
    from .render_svg import _seg_hits_box
    x0, y0, x1, y1 = fb
    bx0, by0, bx1, by1 = x0 + 0.3, y0 + 0.3, x1 - 0.3, y1 - 0.3

    def inside(px, py):
        return x0 - 0.05 <= px <= x1 + 0.05 and y0 - 0.05 <= py <= y1 + 0.05
    for (a, b, c, d) in segs:
        if max(a, c) < bx0 or min(a, c) > bx1 or max(b, d) < by0 or min(b, d) > by1:
            continue
        if not (inside(a, b) and inside(c, d)) and _seg_hits_box(a, b, c, d, bx0, by0, bx1, by1):
            return True
    for _, (tx0, ty0, tx1, ty1) in texts:
        if tx0 < bx1 and bx0 < tx1 and ty0 < by1 and by0 < ty1 \
                and not (x0 - 0.2 <= tx0 and tx1 <= x1 + 0.2 and y0 - 0.2 <= ty0 and ty1 <= y1 + 0.2):
            return True
    return False


def _overlap(a, b) -> bool:
    ox = min(a[2], b[2]) - max(a[0], b[0])
    oy = min(a[3], b[3]) - max(a[1], b[1])
    if ox <= 0 or oy <= 0:
        return False
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return small > 0 and ox * oy > 0.15 * small


def conflict(a: Prims, b: Prims, same: bool = False) -> int:
    """a 与 b 之间的冲突代价（b 的线穿 a 的字、a 的线穿 b 的字、两边文字重叠、点画线穿字）；same：a 自身内部。"""
    n = 0
    for _, box in a.texts:
        if _hits(box, b.segs, b.circles):
            n += W_HIT
        elif _hits(box, b.dashes, []):
            n += W_DASH
    if not same:
        for _, box in b.texts:
            if _hits(box, a.segs, a.circles):
                n += W_HIT
            elif _hits(box, a.dashes, []):
                n += W_DASH
        for _, ba in a.texts:
            for _, bb in b.texts:
                if _overlap(ba, bb):
                    n += W_HIT
        n += W_HIT * sum(_frame_hits(fb, b.segs, b.texts) for fb in a.frames)
        n += W_HIT * sum(_frame_hits(fb, a.segs, a.texts) for fb in b.frames)
        n += W_HIT * sum(_near(fa, fb) for fa in a.frames for fb in b.frames)  # 框格间距 < 1 mm
    else:
        ts = a.texts
        for i in range(len(ts)):
            for j in range(i + 1, len(ts)):
                if _overlap(ts[i][1], ts[j][1]):
                    n += W_HIT
    return n


def _near(a, b, gap: float = 1.0) -> bool:
    return a is not None and b is not None and not (a[2] + gap < b[0] or b[2] + gap < a[0]
                                                     or a[3] + gap < b[1] or b[3] + gap < a[1])


class _NoCheck:
    """取图元时跳过出图检查（文字压线、文字互压、点画线穿字占单次出图约一半时间，求解只要图元）。"""

    def __enter__(self):
        from .render_svg import _Svg
        self.old = (_Svg.crossings, _Svg.collisions, _Svg.dash_crossings)

        def none(self_, *a, **k):
            self_.crossing_boxes = []
            return []
        _Svg.crossings = _Svg.collisions = _Svg.dash_crossings = none
        return self

    def __exit__(self, *exc):
        from .render_svg import _Svg
        _Svg.crossings, _Svg.collisions, _Svg.dash_crossings = self.old
        return False


def _apply(patch):
    old = [(o, k, getattr(o, k)) for o, k, _ in patch]
    for o, k, v in patch:
        setattr(o, k, v)
    return old


def _undo(old):
    for o, k, v in reversed(old):
        setattr(o, k, v)


def _gather(plan, p, items: list[Item], base: Counter, hot: list, radius: float):
    """各标注各候选的图元（差分）。只留原图元离冲突处 radius 以内的标注（视图级的都留）。"""
    from .render_svg import render
    own0: list[Counter] = []
    for it in items:
        c0: Counter = Counter()
        if it.owner is not None:
            owners = it.owner if isinstance(it.owner, tuple) else (it.owner,)
            keep_dims = list(plan.dims)
            plan.dims[:] = [o for o in plan.dims if not any(o is w for w in owners)]
            try:
                render(plan, p)
                c0 = base - _snapshot(render._last)
            finally:
                plan.dims[:] = keep_dims
        own0.append(c0)
    keep_items, keep_P = [], []
    for it, c0 in zip(items, own0):
        if it.owner is not None:
            bb = _prims(c0).bbox() if c0 else None
            if bb is not None and not any(_near(bb, h, radius) for h in hot):
                continue
        diffs: list = [None] * (len(it.variants) + 1)
        for v, var in enumerate(it.variants, 1):
            old = _apply(var.patch)
            try:
                render(plan, p)
                now = _snapshot(render._last)
            except Exception:  # noqa: BLE001  候选出图出错：不选它
                now = None
            finally:
                _undo(old)
            if now is not None:
                removed = base - now
                diffs[v] = (removed, now - base)
                if it.owner is None:
                    c0 = c0 | removed  # 视图级标注（剖切符号）：各候选“少了的”并集当原图元
        ps: list = [_prims(c0)] + [None if dv is None else _prims((c0 - dv[0]) + dv[1]) for dv in diffs[1:]]
        keep_items.append((it, c0))
        keep_P.append(ps)
    return keep_items, keep_P


def solve(plan, p, items: list[Item] | Callable[[], list[Item]], score: Callable[[], int], time_limit: float = 2.0,
          log: list | None = None, radius: float = 15.0, max_variants: int = 150) -> bool:
    """求整张图的候选组合；整张出图检查完全干净才采用（返回 True）。score() = 当前规划整张出图的检查分。
    items 可以是无参函数：有冲突才调用生成候选。"""
    from ortools.sat.python import cp_model

    from .render_svg import render
    t0 = time.time()
    n0 = score()
    if n0 == 0:
        return False
    if callable(items):  # 候选有冲突才生成（多数图排完就干净）
        items = items()
    if not items:
        return False
    items = [Item(it.key, sorted(it.variants, key=lambda v: v.cost)[:max_variants], it.owner) for it in items]
    _, out0 = render(plan, p)
    sv0 = render._last
    base = _snapshot(sv0)
    bad = set(out0["crossings"]) | {t for c in out0["collisions"] for t in c} | set(out0.get("dash_crossings") or [])
    hot = [b for t, b in sv0.texts if t in bad]  # 有冲突的文字框：只让附近的标注参与（远处的动了也没用）
    if "框格" in bad:  # 线穿框格、字压框格、框格贴框格：框格也是冲突处
        hot += list(getattr(sv0, "frames", ()))
    with _NoCheck():
        kept, P = _gather(plan, p, items, base, hot, radius)
    if not kept:
        return False
    items = [it for it, _ in kept]
    allown: Counter = Counter()
    for _, c0 in kept:
        allown |= c0
    bg = _prims(base - allown)
    # 一元代价（与背景、与自身）与两两代价（包围盒不相邻的跳过）
    unary = [[None if q is None else conflict(q, bg) + conflict(q, q, same=True) for q in ps] for ps in P]
    bbs = [[None if q is None else q.bbox() for q in ps] for ps in P]
    pair: dict[tuple[int, int, int, int], int] = {}
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            for a, qa in enumerate(P[i]):
                if qa is None:
                    continue
                for b, qb in enumerate(P[j]):
                    if qb is None or not _near(bbs[i][a], bbs[j][b]):
                        continue
                    c = conflict(qa, qb)
                    if c:
                        pair[(i, a, j, b)] = c
    m = cp_model.CpModel()
    x = [[m.new_bool_var(f"x{i}_{v}") if q is not None else None for v, q in enumerate(ps)] for i, ps in enumerate(P)]
    obj = []
    for i, it in enumerate(items):
        m.add_exactly_one([b for b in x[i] if b is not None])
        for v, b in enumerate(x[i]):
            if b is None:
                continue
            cost = 0.0 if v == 0 else it.variants[v - 1].cost
            obj.append((1000 * unary[i][v] + round(10 * cost)) * b)
    for (i, a, j, b), c in pair.items():
        y = m.new_bool_var("")
        m.add_bool_or([x[i][a].Not(), x[j][b].Not(), y])  # 两个都选 → 记冲突
        obj.append(1000 * c * y)
    m.minimize(sum(obj))
    s_ = cp_model.CpSolver()
    s_.parameters.max_deterministic_time = time_limit  # 确定性时间：同一张图不论机器忙闲都得到同一个解
    s_.parameters.max_time_in_seconds = 10 * time_limit  # 墙钟兜底
    s_.parameters.num_workers = 1  # 结果可重复（多线程不稳定）
    st = s_.solve(m)
    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return False
    chosen = [next(v for v, b in enumerate(x[i]) if b is not None and s_.value(b)) for i in range(len(items))]
    olds = [_apply(items[i].variants[v - 1].patch) for i, v in enumerate(chosen) if v]
    n1 = score()
    if log is not None:
        log.append({"n0": n0, "n1": n1, "items": len(items), "cands": sum(len(ps) for ps in P), "pairs": len(pair),
                    "pred": s_.objective_value / 1000, "status": s_.status_name(st), "t": round(time.time() - t0, 2),
                    "moved": [items[i].key for i, v in enumerate(chosen) if v]})
    if n1 == 0:  # 只收整张干净的解：部分变好时撤回，交给后面的逐个重试从原样处理（它们不管点画线压字，
        return True  # 收了“压线没了、点画线还压着”的半成品反而修不干净）
    for old in reversed(olds):
        _undo(old)
    score()  # 撤回后重出一次：后面的逐个重试会直接读 render._last（最后一次出图），不能留着候选方案那张
    return False
