"""剖视图（与 CAD 无关）：选剖切位置（全剖 / 阶梯剖 / 半剖）、计算剖面几何（实体、孔腔、螺纹线）。

坐标约定：剖切面 ⟂ D 轴，视图内水平轴 H、竖直轴 Z（模型 z）。
- 主视图剖视（view="front"）：H=x，D=y，从 -Y 向 +Y 看；剖切线画在俯视图上。
- 左视图剖视（view="left"）：H=y，D=x，从 -X 向 +X 看；剖切线画在俯视图上。
几何以剖切面上的三维点输出，渲染/适配器用各自视图的投影即可（镜像由视图轴处理）。
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

AX = {"x": 0, "y": 1, "z": 2}
FRAME = {"front": ("x", "y"), "left": ("y", "x"), "side_section": ("x", "z")}  # 视图 → (H 轴, D 轴)
TOL = 0.5


@dataclass
class SectionPlan:
    label: str
    kind: str  # full | step | half | local
    view: str  # 被剖视替代的视图：front | left
    parent: str  # 画剖切线的视图
    path: list[tuple[float, float, float]]  # [(h0, h1, d)]：H 区间内在 D=d 处剖切
    half_from: float | None = None  # 半剖：H ≥ half_from 的一半剖开
    features: list[str] = field(default_factory=list)  # 剖到的特征
    geometry: dict[str, Any] = field(default_factory=dict)
    cut_points: list[tuple[float, float, float]] = field(default_factory=list)  # 剖切线（模型坐标，父视图平面上）
    bbox: Any = None  # 零件包围盒（视图投影用）
    wave_amp: float = 1.0  # 局部剖波浪线幅值（模型 mm；规划时按比例换算成图纸上约 1.2 mm）
    center: tuple[float, float] | None = None  # 独立剖视中心，图纸 mm
    counterbore_column: bool = False
    pointed_slot_cut: bool = False
    required: bool = False


def side_hole_section(p, spec, label, front, center):
    """Cut all lateral blind holes in their common XY plane, retaining the dimensioned top view."""
    from .ir.side_drills import drill_section, side_drill_clearances

    names = [h.name for h in p.holes]
    if spec.kind != "full" or spec.at or not names or sorted(spec.through) != sorted(names):
        raise ValueError("侧孔俯向全剖须用 through 指定全部侧孔组，不同时给 at")
    if len(label) != 1 or not "A" <= label <= "Z":
        raise ValueError("侧孔剖切符号须为单个大写字母")
    if any(t["name"].upper() == label for t in p.datums):
        raise ValueError("剖切字母与基准重名，请另选 label")
    checks = side_drill_clearances(p)
    holes = [(h, inst) for h in p.holes for inst in h.instances]
    if not holes or not checks or any(row["wall_mm"] <= 1e-6 for row in checks):
        raise ValueError("仅支持直拉伸实心轮廓上的独立侧盲孔")
    z = holes[0][1].xyz[2]
    if any(abs(inst.xyz[2] - z) > 1e-7 for _, inst in holes):
        raise ValueError("所有侧孔轴线必须共用一个 Z 高度")
    b = p.bbox
    geo = {k: [] for k in ("voids", "edges", "openings", "thin", "thick", "axes", "outline")}
    geo["solid"] = [[(x, y, z) for x, y in p.profile.outline]]
    for hole, inst in holes:
        points = [(x, y, z) for x, y in drill_section(hole, inst)]
        geo["voids"].append(points)
        geo["edges"].append(points)
        geo["openings"].append((points[0], points[-1]))
        end = tuple(c - n * (hole.depth + hole.drill_point_depth) for c, n in zip(inst.xyz, inst.normal, strict=True))
        geo["axes"].append((inst.xyz, end))
    # Clear the thickness text and the native section arrow's inward stroke.
    ext = 22 / front.scale
    return SectionPlan(label, "full", "side_section", "front", [(b.xmin, b.xmax, z)],
                       features=names, geometry=geo, bbox=b, center=center, required=True,
                       cut_points=[(b.xmin - ext, b.ymin, z), (b.xmax + ext, b.ymin, z)])


def _p3(view: str, h: float, d: float, z: float) -> tuple[float, float, float]:
    ha, da = FRAME[view]
    p = [0.0, 0.0, 0.0]
    p[AX[ha]], p[AX[da]], p[2] = h, d, z
    return tuple(p)


def _intervals(poly: list[tuple[float, float]], axis_scan: int, c: float) -> list[tuple[float, float]]:
    """多边形与直线（第 axis_scan 个坐标 = c）的交区间，返回另一坐标的区间。"""
    o = 1 - axis_scan
    xs = []
    n = len(poly)
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        if (a[axis_scan] - c) * (b[axis_scan] - c) < 0 or (a[axis_scan] == c and b[axis_scan] != c):
            if b[axis_scan] == a[axis_scan]:
                continue
            t = (c - a[axis_scan]) / (b[axis_scan] - a[axis_scan])
            xs.append(a[o] + t * (b[o] - a[o]))
    xs.sort()
    return [(xs[i], xs[i + 1]) for i in range(0, len(xs) - 1, 2) if xs[i + 1] - xs[i] > 1e-6]


def _clip(iv: list[tuple[float, float]], lo: float, hi: float) -> list[tuple[float, float]]:
    return [(max(a, lo), min(b, hi)) for a, b in iv if min(b, hi) - max(a, lo) > 1e-6]


def hole_profile(h) -> list[tuple[float, float]]:
    """孔沿轴向的 (深度, 半径) 折线：沉孔台阶 / 沉头锥 / 钻孔 / 盲孔 118° 钻尖。"""
    pts: list[tuple[float, float]] = []
    rd = h.drill / 2
    if h.cbore:
        start = 0.
        for diameter, reach in (h.cbore, *h.intermediate_recesses):
            pts.extend([(start, diameter/2), (reach, diameter/2)])
            start = reach
        pts.append((start, rd))
    elif h.csink:
        pts += [(0.0, h.csink / 2), ((h.csink / 2 - rd), rd)]  # 90° 沉头
    else:
        pts.append((0.0, rd))
    pts.append((h.depth, rd))
    if h.drill_point_exit_depth is not None:
        pts.append((h.drill_point_exit_depth, h.drill_point_exit_radius))
    elif not h.through:
        pts.append((h.depth + (h.drill_point_depth or rd / math.tan(math.radians(59))), 0.0))
    return pts


def _r_at(prof: list[tuple[float, float]], depth: float) -> float:
    for (d0, r0), (d1, r1) in zip(prof, prof[1:]):
        if d0 - 1e-9 <= depth <= d1 + 1e-9:
            return r0 if d1 - d0 < 1e-9 else r0 + (r1 - r0) * (depth - d0) / (d1 - d0)
    return 0.0


def _interesting(p) -> list[tuple[str, list[tuple[float, float]], str]]:
    """内部结构（值得剖开表达的特征）：(特征名, 各实例的 (H 坐标, D 坐标)-按主视图, 类型)。"""
    out = []
    for h in p.holes:
        inner = (h.cbore or h.csink or h.type == "tapped" or not h.through or h.face not in ("top", "bottom")
                 or h.tolerance)  # 配合孔（H7 等）剖开表达孔壁与倒角
        if inner and not h.slot:  # 前/后面上的孔（孔轴垂直剖切面）：剖切位置取孔深中点，而非孔口所在的零件表面
            # 左/右面上的孔（孔轴沿 H）：代表点取孔深中点，局部剖范围才盖住整段孔
            out.append((h.name, [(i.xyz[0] - i.normal[0] * h.depth / 2 if i.normal[0] else i.xyz[0],
                                  i.xyz[1] - i.normal[1] * h.depth / 2 if i.normal[1] else i.xyz[1])
                                 for i in h.instances], "hole"))
    for pk in p.pockets:
        if not pk["through"] and pk["face"] in ("top", "bottom"):
            u0, u1, v0, v1 = pk["profile"].bbox2d
            out.append((pk["name"], [((u0 + u1) / 2, (v0 + v1) / 2)], "pocket"))
    return out


LOCAL_SPAN = 0.35  # 内部结构集中在视图宽度的这个比例内 → 局部剖


def _local_range(p, view: str, reps: list[tuple[float, float]], lo_h: float, hi_h: float) -> tuple[float, float]:
    """局部剖区间：代表孔/型腔的 H 范围外扩半径 + 余量，不超出零件。reps = [(H 坐标, 半宽)]。"""
    m = 3.0 + 0.1 * (hi_h - lo_h) ** 0.5
    h0 = max(lo_h + 1, min(h - r for h, r in reps) - m)
    h1 = min(hi_h - 1, max(h + r for h, r in reps) + m)
    return h0, h1


def _half_width(p, name: str) -> float:
    for h in p.holes:
        if h.name == name:
            if h.instances and h.instances[0].normal[0]:  # 孔轴沿 H：半宽 = 半个孔深（含钻尖）
                return hole_profile(h)[-1][0] / 2
            return h.max_dia / 2
    for pk in p.pockets:
        if pk["name"] == name:
            u0, u1, _, _ = pk["profile"].bbox2d
            return (u1 - u0) / 2
    return 3.0


def needs_section(p) -> bool:
    return p.base_type == "extrude" and p.profile is not None and bool(_interesting(p))


def _perp_visible(p, sec: SectionPlan) -> bool:
    """主视图剖切：前/后面上的孔（孔轴垂直剖切面）各实例都须被所在段的剖切面切到（剖切位置在孔口与孔底之间），
    否则该实例在剖切面前方被移去，主视图上看不到它（其标注也无处指引）。"""
    hi_, di_ = AX[FRAME[sec.view][0]], AX[FRAME[sec.view][1]]
    for h in p.holes:
        for i in h.instances:
            if i.normal[di_] == 0:
                continue
            x = i.xyz
            seg = next((sg for sg in sec.path if sg[0] - 1e-6 <= x[hi_] <= sg[1] + 1e-6), None)
            if seg is None:
                if sec.kind == "local":
                    continue  # 局部剖之外保留外形
                return False
            depth = (seg[2] - x[di_]) * -i.normal[di_]
            if not 0 < depth < hole_profile(h)[-1][0]:
                return False
    return True


def counterbore_column_section(p, label: str = "A") -> SectionPlan | None:
    """Expose the axial shoulders of a front counterbore pattern in a left section."""
    if (not p.profile or p.profile.shape != "rect" or p.bosses or len(p.holes) != 1
            or any(not pocket["through"] or pocket["face"] not in ("left", "right") for pocket in p.pockets)):
        return None
    hole, = p.holes
    if hole.face != "front" or not hole.cbore or not hole.through or hole.slot or hole.at is not None:
        return None
    # Do not graze an adjacent column. On a tie, keep clear of the first
    # instance, which normally carries the hole callout.
    b = p.bbox
    counts = Counter(inst.xyz[0] for inst in hole.instances)
    xs = sorted(counts)
    radius = hole.max_dia / 2
    candidates = [x for i, x in enumerate(xs) if counts[x] >= 2 and b.xmin + radius < x < b.xmax - radius
                  and (i == 0 or x - xs[i - 1] > radius)
                  and (i + 1 == len(xs) or xs[i + 1] - x > radius)]
    if not candidates:
        return None
    first = hole.instances[0].xyz[0]
    x = max(candidates, key=lambda c: (counts[c], abs(c - first)))
    return SectionPlan(label, "full", "left", "front", [(b.ymin, b.ymax, x)],
                       features=[hole.name], counterbore_column=True)


def _arm(p):
    if (not p.pockets or not p.finishes or p.bosses or not p.profile
            or p.profile.shape != "polygon" or p.base_type != "extrude"):
        return None
    from .ir.arm_plate import arm_geometry

    try:
        faces, _, limits = arm_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes)
    except ValueError:
        return None
    return faces[2], limits


def _flange(p):
    from .ir.flange import resolved_flange

    return resolved_flange(p)


def auto_section(p, label: str = "A") -> SectionPlan | None:
    """自动选剖切（见 _auto_section）；前/后面孔会被剖掉的方案不用：改为不剖这些孔、只剖其余结构，仍不行则不剖。"""
    if not needs_section(p):
        return None
    if flange := _flange(p):
        y = flange["center"][1]
        if flange["bore"] is None:
            ys = Counter(i.xyz[1] for h in p.holes if h.cbore for i in h.instances)
            y = min(ys, key=lambda v: (-ys[v], abs(v-flange["center"][1]), v))
        names = [h.name for h in p.holes if any(abs(i.xyz[1]-y) < 1e-6 for i in h.instances)]
        return SectionPlan(label, "full", "front", "top", [(p.bbox.xmin, p.bbox.xmax, y)], features=names)
    if _arm(p):
        # An open step can be shown at any depth along the arm. Do not let
        # its centre compete against a cross bore which needs an axial cut.
        lateral = [(h, i) for h in p.holes if h.face == "left" for i in h.instances]
        if lateral:
            coords = Counter(i.xyz[1] for _, i in lateral)
            mid = sum(p.pockets[0]["profile"].bbox2d[2:])/2
            y = min(coords, key=lambda v: (-coords[v], abs(v-mid), v))
            names = [h.name for h, i in lateral if i.xyz[1] == y]
            return SectionPlan(label, "full", "front", "top", [(p.bbox.xmin, p.bbox.xmax, y)],
                               features=[p.pockets[0]["name"], *dict.fromkeys(names)])
    sec = _auto_section(p, label, _interesting(p))
    if sec is None or _perp_visible(p, sec):
        return sec
    di_ = AX[FRAME["front"][1]]
    perp = {h.name for h in p.holes if any(i.normal[di_] != 0 for i in h.instances)}
    rest = [f for f in _interesting(p) if f[0] not in perp]
    sec = _auto_section(p, label, rest) if rest else None
    return sec if sec is not None and _perp_visible(p, sec) else None


def _auto_section(p, label: str, feats) -> SectionPlan | None:
    """一个 D 位置能剖到所有内部结构 → 全剖；否则阶梯剖（最多 3 个位置）。"""
    view, (ha, da) = "front", FRAME["front"]
    hi_, di_ = AX[ha], AX[da]
    b = p.bbox
    lo_h, hi_h = (b.xmin, b.xmax)
    cands = sorted({round(pt[di_], 3) for _, pts, _ in feats for pt in pts})
    mid_d = (b.ymin + b.ymax) / 2

    def covers(c):
        return {n for n, pts, _ in feats if any(abs(pt[di_] - c) < TOL for pt in pts)}

    allf = {n for n, _, _ in feats}
    best = max(cands, key=lambda c: (len(covers(c)), -abs(c - mid_d)))
    if covers(best) == allf:
        from .ir.resolve import open_rect_pocket_axis

        # Equivalent tapped rows can graze an unrelated bore or pass through
        # an unrelated slot. Use the full capsule span,
        # including inclined end caps. Preserve the original cut if no clean
        # row exists, and never trade an axial cut for a near-axis match.
        if any(h.type == "tapped" and h.face in ("top", "bottom") for h in p.holes):
            spans = []
            for h in p.holes:
                if h.name in allf or h.face not in ("top", "bottom"):
                    continue
                for inst in h.instances:
                    a, b, r = h.capsule(inst)
                    spans.append((min(a[di_], b[di_]) - r, max(a[di_], b[di_]) + r))
            if spans:
                clean = [c for c in cands
                         if all(any(round(pt[di_], 3) == c for pt in pts) for _, pts, _ in feats)
                         and not any(lo - 1e-7 <= c <= hi + 1e-7 for lo, hi in spans)]
                if clean:
                    best = min(clean, key=lambda c: abs(c - mid_d))

        reps = []
        for n, pts, _ in feats:
            hs = [pt[hi_] for pt in pts if abs(pt[di_] - best) < TOL]
            reps.append((min(hs, key=lambda h: abs(h - (lo_h + hi_h) / 2)), _half_width(p, n)))
        h0, h1 = _local_range(p, view, reps, lo_h, hi_h)
        floor_requires_section = any("floor_thickness_tolerance" in pocket and open_rect_pocket_axis(p.profile, pocket) is None
                                     for pocket in p.pockets) or any(mark["kind"] == "pocket" for mark in p.roughness)
        # A floor witness needs a section edge even if the pocket fits in a local breakout.
        if h1 - h0 < LOCAL_SPAN * (hi_h - lo_h) and not floor_requires_section:
            return SectionPlan(label, "local", view, "", [(h0, h1, best)], features=sorted(allf))
        return SectionPlan(label, "full", view, "top", [(lo_h, hi_h, best)], features=sorted(allf))
    chosen, left = [best], allf - covers(best)
    while left and len(chosen) < 3:
        c = max(cands, key=lambda c: (len(covers(c) & left), -abs(c - mid_d)))
        if not covers(c) & left:
            break
        chosen.append(c)
        left -= covers(c)
    # 每个位置取其覆盖特征的 H 坐标，按 H 排序分段，转折点取相邻代表点中点
    # 每个特征只需剖到一个实例：先按各剖切位置候选实例的平均 H 排定次序，每个特征取离本位置均值最近的实例，
    # 使同一位置的特征在 H 上连成一段，转折最少
    def build(chosen):
        owner = {}
        for n, _, _ in feats:
            c_ = next((c for c in chosen if n in covers(c)), None)
            if c_ is not None:
                owner[n] = c_
        reps, foot = [], []  # foot：各被剖要素在 H 上的占位（中心, 半宽）
        for c in chosen:
            mine = [(n, [pt for pt in pts if abs(pt[di_] - c) < TOL]) for n, pts, _ in feats if owner.get(n) == c]
            mean = sum(pt[hi_] for _, ps in mine for pt in ps) / max(1, sum(len(ps) for _, ps in mine))
            for n, ps in mine:
                pt = min(ps, key=lambda q: abs(q[hi_] - mean))
                reps.append((pt[hi_], c))
                foot.append((pt[hi_], _half_width(p, n)))
        order = sorted(chosen, key=lambda c: sum(h for h, cc in reps if cc == c) / max(1, sum(1 for _, cc in reps if cc == c)))
        reps.sort(key=lambda r: (order.index(r[1]), r[0]))
        # 同一位置的代表点按 H 排序后，若不同位置区间交叠，退回按 H 全排序
        reps_h = sorted(reps)
        reps = reps if all(a[0] <= b[0] for a, b in zip(reps, reps[1:])) else reps_h
        segs: list[list[float]] = []
        for h, c in reps:
            if segs and segs[-1][2] == c:
                segs[-1][1] = h
            else:
                segs.append([h, h, c])
        path = []
        for i, (a, bb, c) in enumerate(segs):
            h0 = lo_h if i == 0 else (segs[i - 1][1] + a) / 2
            h1 = hi_h if i == len(segs) - 1 else (bb + segs[i + 1][0]) / 2
            path.append((h0, h1, c))
        # GB/T 4458.6：剖切面转折处不应与轮廓线重合——转折点落在被剖要素内（不同位置的要素在 H 上重叠）即不可用
        ok = not any(abs(h1 - h) < w + 1.0 for _, h1, _ in path[:-1] for h, w in foot)
        return path, ok

    # 不合规时在含主位置的子集中选剖到要素最多的一组；未剖到的多为简单孔，标注已说明深度
    from itertools import combinations
    subsets = [[best, *rest] for k in range(len(chosen) - 1, 0, -1) for rest in combinations(chosen[1:], k)]
    subsets.sort(key=lambda cs: -len(set().union(*(covers(c) for c in cs))))
    for cs in subsets:
        path, ok = build(cs)
        if ok:
            covered = set().union(*(covers(c) for c in cs))
            return SectionPlan(label, "step", view, "top", path, features=sorted(covered))
    return SectionPlan(label, "full", view, "top", [(lo_h, hi_h, best)], features=sorted(covers(best)))


def explicit_section(p, sp, label: str) -> SectionPlan:
    """用户指定：kind + at（D 坐标；阶梯剖多个）或 through（特征名，取其实例位置）。"""
    view = sp.view
    ha, da = FRAME[view]
    b = p.bbox
    lo_h, hi_h = (b.xmin, b.xmax) if ha == "x" else (b.ymin, b.ymax)
    lo_d, hi_d = (b.ymin, b.ymax) if da == "y" else (b.xmin, b.xmax)
    hi_, di_ = AX[ha], AX[da]
    pts: list[tuple[float, float]] = []
    widths: list[float] = []
    axial = False
    if sp.through:
        names = set(sp.through)
        for h in p.holes:
            if h.name in names:
                # A requested offset section through a patterned feature
                # must visit every centre, not just its first instance.
                group = h.instances if sp.kind == "step" and not sp.at else h.instances[:1]
                for inst in group:
                    center, radius = inst.xyz[hi_], h.max_dia / 2
                    if sp.kind == "step" and not sp.at and inst.normal[hi_] and not h.slot:
                        # Along the cut, reserve the axial extent from the entry
                        # face through the drill tip, not a diameter at the entry.
                        axial = True
                        radius = max(depth for depth, _ in hole_profile(h)) / 2
                        center -= inst.normal[hi_] * radius
                    pts.append((center, inst.xyz[di_]))
                    widths.append(radius)
        for pk in p.pockets:
            if pk["name"] in names:
                u0, u1, v0, v1 = pk["profile"].bbox2d
                c = ((u0 + u1) / 2, (v0 + v1) / 2, 0)
                pts.append((c[hi_], c[di_]))
                widths.append((u1 - u0) / 2 if hi_ == 0 else (v1 - v0) / 2)
    ats = [float(a) for a in (sp.at or [])] or [round(pt[1], 3) for pt in pts] or [(lo_d + hi_d) / 2]
    if sp.kind == "local":
        if not pts:
            raise ValueError("局部剖需要 through 指定要剖开的孔/型腔")
        h0, h1 = _local_range(p, view, list(zip([q[0] for q in pts], widths)), lo_h, hi_h)
        return SectionPlan(label, "local", view, "", [(h0, h1, ats[0])], features=sorted(sp.through))
    if sp.kind in ("full", "half") or len(set(ats)) == 1:
        path = [(lo_h, hi_h, ats[0])]
    else:
        hs = sorted(pts) if pts else [(lo_h + (hi_h - lo_h) * (i + 0.5) / len(ats), a) for i, a in enumerate(ats)]
        turns = [(a[0] + b[0]) / 2 for a, b in zip(hs, hs[1:])]
        if sp.kind == "step" and sp.through and not sp.at:
            spans = sorted(zip(pts, widths, strict=True))
            for i, ((_, c), (_, other_c)) in enumerate(zip(hs, hs[1:])):
                if abs(c - other_c) < 1e-8:
                    continue
                left = max(x + r for (x, _), r in spans[:i+1])
                right = min(x - r for (x, _), r in spans[i+1:])
                if axial:
                    turns[i] = (left + right) / 2
                if turns[i] - left < 1. or right - turns[i] < 1.:
                    raise ValueError("阶梯剖转折处与指定孔组或型腔重叠，调整剖视方向或改用明确的剖切位置")
        path = []
        for i, (h, c) in enumerate(hs):
            h0 = lo_h if i == 0 else turns[i - 1]
            h1 = hi_h if i == len(hs) - 1 else turns[i]
            if path and path[-1][2] == c:
                path[-1] = (path[-1][0], h1, c)
            else:
                path.append((h0, h1, c))
    kind = sp.kind if sp.kind != "step" or len(path) > 1 else "full"
    return SectionPlan(label, kind, view, "top", path, half_from=(lo_h + hi_h) / 2 if kind == "half" else None,
                       features=sorted(sp.through or []), required=True)


def _capsule_cut(a, b, radius, scan, offset):
    """Exact chord along H through a swept disk, including either rounded end."""
    if not min(a[scan], b[scan])-radius+1e-10 < offset < max(a[scan], b[scan])+radius-1e-10:
        return []
    h = 1-scan
    hits = []
    for point in (a, b):
        delta = offset-point[scan]
        if abs(delta) < radius:
            half = math.sqrt(radius**2-delta**2)
            hits.extend((point[h]-half, point[h]+half))
    dh, dd = b[h]-a[h], b[scan]-a[scan]
    if abs(dd) > 1e-10:
        scale = radius/math.hypot(dh, dd)
        for s in (-scale, scale):
            t = (offset-a[scan]-s*dh)/dd
            if 0 <= t <= 1:
                hits.append(a[h]-s*dd+t*dh)
    return [(min(hits), max(hits))] if hits and max(hits)-min(hits) > 1e-6 else []


def _pocket_intervals(profile, scan, offset):
    if profile.shape != "slot":
        return _intervals(profile.outline, scan, offset)
    # Slot.outline joins only the four tangent points, omitting the caps.
    data = profile.data
    x, y = data["center"]
    half = (data["length"]-data["width"])/2
    angle = math.radians(data["angle"])
    dx, dy = half*math.cos(angle), half*math.sin(angle)
    return _capsule_cut((x-dx, y-dy), (x+dx, y+dy), data["width"]/2, scan, offset)


def _through_slot_cuts(part, view, h0, h1, offset, out, first_edge, pockets):
    """Interrupt each shoulder at the clearance opening, retaining only real walls."""
    hi, di = (AX[axis] for axis in FRAME[view])
    slots = []
    for hole in part.holes:
        if not hole.slot or not hole.through or hole.face not in ("top", "bottom"):
            continue
        for inst in hole.instances:
            for lo, high in _capsule_cut(*hole.capsule(inst), di, offset):
                if min(high, h1)-max(lo, h0) <= 1e-6:
                    continue
                z = inst.xyz[2]
                bottom, top = sorted((z, z-inst.normal[2]*hole.depth))
                slots.append((lo, high, bottom, top))
    if not slots:
        return

    def trim(lines, rectangles):
        for line in lines:
            original = segments = list(zip(line, line[1:]))
            for rect in rectangles:
                segments = [piece for seg in segments for piece in _outside(seg, rect, hi)]
            if segments == original:
                yield line
            else:
                yield from ([a, b] for a, b in segments)

    # Work on this path segment only. A stepped section can cross unrelated
    # features at a different depth on the other side of the turn.
    out["edges"][first_edge:] = list(trim(out["edges"][first_edge:], slots))
    for lo, high, bottom, top in slots:
        a, b = max(h0, lo), min(h1, high)
        floor, ceiling = bottom, top
        for left, right, low, up in pockets:
            if left <= a and b <= right:
                if low <= floor < up:
                    floor = up
                if low < ceiling <= up:
                    ceiling = low
        if ceiling-floor <= 1e-6:
            continue
        left = [_p3(view, a, offset, z) for z in (floor, ceiling)]
        right = [_p3(view, b, offset, z) for z in (floor, ceiling)]
        out["voids"].append(left+right[::-1])
        if a == lo:
            out["edges"].extend(trim([left], pockets))
        if b == high:
            out["edges"].extend(trim([right], pockets))
        if floor == bottom:
            out["openings"].append([left[0], right[0]])
        if ceiling == top:
            out["openings"].append([left[1], right[1]])


def _slot_center_cut(hole, view, hi, di, h0, h1, offset, out):
    """Longitudinal section through the two cap axes of a blind slot."""
    if hole.through or hole.face not in ("top", "bottom"):
        return
    for inst in hole.instances:
        a, b, radius = hole.capsule(inst)
        if max(abs(a[di] - offset), abs(b[di] - offset)) > 1e-7:
            continue
        lo, high = sorted((a[hi], b[hi]))
        if lo - radius < h0 or high + radius > h1:
            continue
        z = inst.xyz[2]
        bottom = z - inst.normal[2] * hole.depth
        ridge = bottom - inst.normal[2] * hole.drill_point_depth
        edge = [(lo - radius, z), (lo - radius, bottom)]
        if hole.drill_point_depth:
            edge.extend([(lo, ridge), (high, ridge)])
        edge.extend([(high + radius, bottom), (high + radius, z)])
        line = [_p3(view, u, offset, v) for u, v in edge]
        out["edges"].append(line)
        out["voids"].append(line)
        out["openings"].append([line[0], line[-1]])
        if hole.drill_point_depth:
            out.setdefault("pointed_slots", []).append(line)


def _flare_section(pk, scan, d, h0, h1, z0, z1):
    """Intersect the parallel rounded profiles with the section plane, including mouth-only cuts."""
    data, flare = pk["profile"].data, pk["entry_flare"]
    radius = data["corner_radius"]
    half = (data["width"]/2 - radius, data["height"]/2 - radius)
    center = data["center"][1-scan]
    across = max(0., abs(d - data["center"][scan]) - half[scan])
    start = max(0., across-radius)
    if start >= flare["offset"]:
        return []
    # In a straight wall the slope is linear. A plane across the conical corner cuts a curve.
    steps = 12 if across else 1
    sign = 1 if pk["face"] == "top" else -1
    left, right = [], []
    for i in range(steps+1):
        delta = flare["offset"] - (flare["offset"]-start)*i/steps
        z = z1 - sign*flare["depth"]*(1-delta/flare["offset"])
        width = half[1-scan] + math.sqrt(max(0., (radius+delta)**2 - across**2))
        a, b = max(h0, center-width), min(h1, center+width)
        if a >= b:
            break
        left.append((a, z))
        right.append((b, z))
    else:
        if start == 0:
            left.append((a, z0))
            right.append((b, z0))
    return left + right[::-1]


def open_channel(pk, depth_axis, h0, h1, zlo, zhi):
    """Straight side cut through the viewing depth with one open edge."""
    faces = {0: ("left", "right"), 1: ("front", "back")}
    profile = pk["profile"]
    if (pk["face"] not in faces.get(depth_axis, ()) or not pk["through"] or pk.get("at") is not None
            or profile.shape != "rect" or profile.data.get("corner_radius")):
        return None
    a, b, low, high = profile.bbox2d
    if h0 < a < b < h1:
        if low <= zlo < high < zhi:
            return a, b, zlo, high
        if zlo < low < zhi <= high:
            return a, b, zhi, low
    return None


def _finished_contour(p, sec):
    """Exact full sections through a bevelled arm or coaxial disk."""
    if (sec.kind != "full" or len(sec.path) != 1 or sec.view not in ("front", "left")
            or not p.finishes or not p.profile or p.base_type != "extrude"):
        return None
    start, end, d = sec.path[0]
    if sec.view == "left" and p.pockets and start <= p.bbox.ymin and end >= p.bbox.ymax:
        from .ir.bevel_mass import bevel_section_outline

        if contour := bevel_section_outline(p, d):
            return contour
    if sec.view == "front" and (arm := _arm(p)):
        face, (root, tip, _, _) = arm
        if root < d < tip and start <= p.bbox.xmin and end >= p.bbox.xmax:
            return [(x, d, z) for x, _, z in face]
    if flange := _flange(p):
        u, v = flange["center"]
        if sec.view == "left":
            u, v = v, u
        r, hub, top = flange["plate"], flange["hub"], flange["total"]
        offset = abs(d-v)
        low, high, nose = flange["sizes"][:3]
        if ((offset > 1e-7 and flange["bore"] is not None) or offset >= min(r-low, hub-nose)
                or start > u-r+1e-7 or end < u+r-1e-7):
            return None
        right = [(r-low, 0.), (r, low), (r, p.thickness-high), (r-high, p.thickness),
                 (hub, p.thickness), (hub, top-nose), (hub-nose, top)]
        if offset > 1e-7:
            # An off-axis plane cuts a conical chamfer along a hyperbola.
            samples = [right[0]]
            for (a, za), (b, zb) in zip(right, right[1:]):
                n = 16 if a != b and za != zb else 1
                samples.extend((a+(b-a)*i/n, za+(zb-za)*i/n) for i in range(1, n+1))
            right = [(math.sqrt(x*x-offset*offset), z) for x, z in samples]
        return [_p3(sec.view, u+x, d, z) for x, z in right+[(-x, z) for x, z in reversed(right)]]
    if p.profile.shape == "circle" and not (p.pockets or p.bosses):
        from .ir.resolve import disk_rims

        sizes = disk_rims(p.profile, p.thickness, p.finishes, p.holes)
        radius = p.profile.data["diameter"]/2
        u, v = p.profile.data["center"]
        if sec.view == "left":
            u, v = v, u
        if not sizes or abs(d-v) > 1e-7 or start > u-radius+1e-7 or end < u+radius-1e-7:
            return None
        low, high = sizes
        right = [(radius-low, 0.), (radius, low), (radius, p.thickness-high), (radius-high, p.thickness)]
        points = right+[(-x, z) for x, z in reversed(right)]
        return [_p3(sec.view, u+x, d, z) for x, z in dict.fromkeys(points)]
    return None


def geometry(p, sec: SectionPlan) -> dict[str, Any]:
    """剖面几何：solid（剖面线区域）、voids（孔/型腔）、thin（螺纹大径等细实线）、thick（螺纹终止线）、
    axes（孔轴线）、outline（半剖未剖一半的外形）。均为剖切面上的三维点列。"""
    from .ir.opposed_seats import opposed_seats

    paired = opposed_seats(p.holes, p.thickness) if p.thickness else {}
    view = sec.view
    ha, da = FRAME[view]
    hi_, di_ = AX[ha], AX[da]
    zlo, zhi = (p.bbox.zmin, p.bbox.zmin + p.thickness) if p.thickness else (p.bbox.zmin, p.bbox.zmax)
    # voids：剖面线遮罩用的封闭轮廓；edges：孔腔要画的轮廓线（开口处不画）；openings：实体轮廓上要去掉的开口段
    out: dict[str, list] = {"solid": [], "voids": [], "edges": [], "openings": [], "thin": [], "thick": [],
                            "axes": [], "outline": []}
    outline = p.profile.outline
    scan = 1 if da == "y" else 0  # 外形 outline 坐标为 (x, y)
    path = sec.path
    if sec.kind == "half":
        path = [(max(h0, sec.half_from), h1, d) for h0, h1, d in path if h1 > sec.half_from]
        hmin = min(x for x, _, _ in sec.path)  # 未剖一半的外形：开口在中心线一侧
        out["outline"].append([_p3(view, h, path[0][2], z) for h, z in
                               ((sec.half_from, zlo), (hmin, zlo), (hmin, zhi), (sec.half_from, zhi))])
    pk_rects: list[tuple[float, float, float, float]] = []  # 被剖型腔在剖切面上的 (h0, h1, z0, z1)
    channel_walls, channels, cut_channels = {}, [], {}
    hole_edges: list[int] = []  # out["edges"] 中属于通孔孔壁的下标
    contour = _finished_contour(p, sec)
    flange = _flange(p) if contour else None
    for h0, h1, d in path:
        if contour:
            out["solid"].append(contour)
        else:
            for a, b in _clip(_intervals(outline, scan, d), h0, h1):
                out["solid"].append([_p3(view, a, d, zlo), _p3(view, b, d, zlo),
                                     _p3(view, b, d, zhi), _p3(view, a, d, zhi)])
        for bs in ([] if flange else p.bosses):
            for a, b in _clip(_intervals(bs["profile"].outline, scan, d), h0, h1):
                z0, z1 = bs["z0"], bs["z0"] + bs["height"]
                out["solid"].append([_p3(view, a, d, z0), _p3(view, b, d, z0), _p3(view, b, d, z1), _p3(view, a, d, z1)])
        first_edge, first_rect = len(out["edges"]), len(pk_rects)
        for pk in p.pockets:
            if contour:  # the contour already includes the reduced stock height
                continue
            if pk["face"] not in ("top", "bottom"):
                # A full-width transverse slot is open through the entire viewing
                # depth. Its mouth has no rear edge to draw across the opening.
                if sec.kind == "full" and (slot := open_channel(pk, di_, h0, h1, zlo, zhi)):
                    a, b, mouth, floor = slot
                    line = [_p3(view, u, d, z) for u, z in ((a, mouth), (a, floor), (b, floor), (b, mouth))]
                    out["voids"].append(line)
                    out["edges"].append(line)
                    out.setdefault("erase", []).append([line[0], line[-1]])
                    channels.append((pk["name"], line))
                    pk_rects.append((a, b, min(mouth, floor), max(mouth, floor)))
                continue
            z1 = pk["at"] if pk.get("at") is not None else zhi if pk["face"] == "top" else zlo
            z0 = z1 - pk["depth"] if pk["face"] == "top" else z1 + pk["depth"]
            if pk.get("entry_flare"):
                profile = _flare_section(pk, scan, d, h0, h1, z0, z1)
                if len(profile) >= 4:
                    line = [_p3(view, u, d, z) for u, z in profile]
                    out["voids"].append(line)
                    out["edges"].append(line)
                    out["openings"].append([line[0], line[-1]])
                    if profile[len(profile)//2][1] == z0:
                        a, b = profile[len(profile)//2-1][0], profile[len(profile)//2][0]
                        pk_rects.append((a, b, min(z0, z1), max(z0, z1)))
                continue
            for a, b in _clip(_pocket_intervals(pk["profile"], scan, d), h0, h1):
                A0, B0, B1, A1 = _p3(view, a, d, z0), _p3(view, b, d, z0), _p3(view, b, d, z1), _p3(view, a, d, z1)
                out["voids"].append([A0, B0, B1, A1])
                # A step inside a continuous pocket clips the floor twice.
                # Neither clipped end is a physical wall.
                edge = [A1, A0, B0, B1]
                if sec.kind == "step":
                    def continues(turn, index):
                        depths = [s[2] for s in sec.path if abs(s[index] - turn) < 1e-8]
                        return depths and all(
                            any(u < turn < v for u, v in _pocket_intervals(pk["profile"], scan, depth))
                            for depth in (d, *depths)
                        )
                    if continues(a, 1):
                        edge = edge[1:]
                    if continues(b, 0):
                        edge = edge[:-1]
                out["edges"].append(edge)
                out["openings"].append([A1, B1])
                pk_rects.append((min(a, b), max(a, b), min(z0, z1), max(z0, z1)))
        _through_slot_cuts(p, view, h0, h1, d, out, first_edge, pk_rects[first_rect:])
        for h in p.holes:
            if h.slot:
                _slot_center_cut(h, view, hi_, di_, h0, h1, d, out)
                continue
            base_profile = hole_profile(h)
            if flange and flange["bore"] is not None and h.face == "top":
                low, high = flange["sizes"][-2:]
                r = flange["bore"]
                base_profile = [(0., r+high), (high, r), (h.depth-low, r), (h.depth, r+low)]
            for inst in h.instances:
                prof = base_profile
                if peer := paired.get((h.name, inst.index)):
                    if h.face == "top":
                        continue
                    # One continuous void with two shoulders, no pilot lines inside either recess.
                    diameter, depth = peer[0].cbore
                    web_end = h.depth-depth
                    prof = base_profile[:-1]+[(web_end, h.drill/2), (web_end, diameter/2), (h.depth, diameter/2)]
                x = inst.xyz
                axis = [i for i in range(3) if inst.normal[i] != 0][0]
                if axis == hi_:  # 孔轴沿 H（左/右面上的孔）：孔段与剖切段有重叠即剖到
                    e = x[hi_] - inst.normal[hi_] * prof[-1][0]
                    if max(x[hi_], e) < h0 - 1e-6 or min(x[hi_], e) > h1 + 1e-6:
                        continue
                elif not (h0 - 1e-6 <= x[hi_] <= h1 + 1e-6):
                    continue
                inward = -inst.normal[axis]
                if axis == di_:  # 孔轴垂直剖切面：剖到的是圆截面
                    depth = (d - x[di_]) * inward
                    r = _r_at(prof, depth) if 0 <= depth <= prof[-1][0] else 0
                    if r > 0:
                        circ = [_p3(view, x[hi_] + r * math.cos(t), d, x[2] + r * math.sin(t))
                                for t in (2 * math.pi * k / 32 for k in range(32))]
                        out["voids"].append(circ)
                        out["edges"].append(circ + [circ[0]])
                    continue
                dist = abs(x[di_] - d)
                if dist >= max(r for _, r in prof):
                    continue

                def pt(depth, off, _x=x, _axis=axis, _in=inward):
                    q = list(_x)
                    q[_axis] += _in * depth
                    other = hi_ if _axis == 2 else 2
                    q[other] += off
                    q[di_] = d
                    return tuple(q)

                w = [(dd, math.sqrt(max(0.0, r * r - dist * dist))) for dd, r in prof]
                left = [pt(dd, -ww) for dd, ww in w]
                right = [pt(dd, ww) for dd, ww in w]
                out["voids"].append(left + right[::-1])
                out["openings"].append([left[0], right[0]])
                if w[-1][1] > 1e-6:  # 通孔：两端开口，两侧孔壁分开画
                    if sec.kind == "full" and axis == 2 and dist < 1e-7 and h.cbore and len(prof) == 4:
                        radius = h.cbore[0] / 2
                        for channel_id, (name, line) in enumerate(channels):
                            if (abs(line[0][2] - x[2]) < 1e-7 and line[0][hi_] < x[hi_] + radius
                                    and line[-1][hi_] > x[hi_] - radius):
                                cut_channels[channel_id] = (name, line)
                                for side in range(2):
                                    channel_walls[len(out["edges"]) + side] = (h.name, inst.index, side)
                    hole_edges += [len(out["edges"]), len(out["edges"]) + 1]
                    out["edges"] += [left, right]
                    out["openings"].append([left[-1], right[-1]])
                else:
                    out["edges"].append(left + right[::-1][1:])
                if dist < h.drill / 2:
                    out["axes"].append([pt(-2.0, 0.0), pt(prof[-1][0] + 2.0, 0.0)])
                if h.type == "tapped" and h.thread_depth:
                    rm = math.sqrt(max(0.0, (h.nominal / 2) ** 2 - dist * dist))
                    td = h.thread_depth
                    out["thin"] += [[pt(0, -rm), pt(td, -rm)], [pt(0, rm), pt(td, rm)]]
                    if not h.through or td < h.depth - 1e-6:
                        out["thick"].append([pt(td, -rm), pt(td, rm)])
    if pk_rects and hole_edges:  # 孔壁穿进被剖型腔的一段是空腔，不画
        keep = [pl for i, pl in enumerate(out["edges"]) if i not in hole_edges]
        for i in hole_edges:
            pl = out["edges"][i]
            if i in channel_walls:
                # A through bore starts at the shoulder. Its wall cannot run
                # through the wider counterbore. Exclude milled-away depths.
                group, index, side = channel_walls[i]
                pilot = pl[2]
                gaps = [(pilot, (*pilot[:2], pl[0][2]))]
                for rect in pk_rects:
                    gaps = [piece for gap in gaps for piece in _outside(gap, rect, hi_)]
                for a, b in gaps:
                    if a == pilot and abs(a[2] - b[2]) > 1e-7:
                        out.setdefault("channel_clearances", []).append(
                            dict(group=group, instance=index, side=side, points=[a, b]))
            for q1, q2 in zip(pl, pl[1:]):
                segs = [(q1, q2)]
                for r in pk_rects:
                    segs = [piece for sg in segs for piece in _outside(sg, r, hi_)]
                if i in channel_walls:
                    group, index, side = channel_walls[i]
                    for a, b in segs:
                        out.setdefault("channel_walls", []).append(
                            dict(group=group, instance=index, side=side, points=[a, b]))
                keep += [[a, b] for a, b in segs]
        out["edges"] = keep
        # An asymmetric groove can reverse while both projected hole walls
        # remain identical. Check its end steps as well as the shoulders.
        for name, line in cut_channels.values():
            for side, ends in enumerate((line[:2], line[-2:])):
                out.setdefault("channel_walls", []).append(
                    dict(group=name, instance=0, side=side, points=ends))
    if sec.kind == "local":
        _local_breaks(out, sec, view, zlo, zhi)
    if sec.kind == "half":  # 只保留剖开一半上的线
        keep = lambda pl: any(q[hi_] >= sec.half_from - 1e-6 for q in pl) and \
            not all(abs(q[hi_] - sec.half_from) < 1e-6 for q in pl)  # noqa: E731
        for k in ("edges", "openings", "thin", "thick", "axes"):
            out[k] = [pl for pl in out[k] if keep(pl) or k == "axes"]
        out["edges"] = [[q for q in pl if q[hi_] >= sec.half_from - 1e-6] for pl in out["edges"]]
        out["edges"] = [pl for pl in out["edges"] if len(pl) > 1]
    return out


def _additional_floor_voids(part):
    """Bounding boxes for swept voids that the section renderer omits."""
    from .ir.resolve import SIDE_AXIS, face_plane, face_point

    def sweep(face, uv_low, uv_high, start, end):
        return [face_point(face, uv, part.bbox, plane) for uv in (uv_low, uv_high) for plane in (start, end)]

    for pocket in part.pockets:
        face = pocket["face"]
        if face in SIDE_AXIS:
            u0, u1, v0, v1 = pocket["profile"].bbox2d
            plane = face_plane(face, part.bbox, pocket["at"])
            yield sweep(face, (u0, v0), (u1, v1), plane, plane - SIDE_AXIS[face][1] * pocket["depth"])
    for hole in part.holes:
        if hole.slot:
            for instance in hole.instances:
                a, b, r = hole.capsule(instance)
                axis, = [i for i, value in enumerate(instance.normal) if value]
                plane = instance.xyz[axis]
                low = tuple(min(x, y) - r for x, y in zip(a, b, strict=True))
                high = tuple(max(x, y) + r for x, y in zip(a, b, strict=True))
                yield sweep(hole.face, low, high, plane, plane - instance.normal[axis] * hole.depth)


def _floor_spans(part, pocket, sec, zlo, zhi):
    horizontal, depth = (AX[axis] for axis in FRAME[sec.view])
    eps = 1e-6
    extra_voids = list(_additional_floor_voids(part))
    for h0, h1, cut_at in sec.path:
        stock_spans = _clip(_intervals(part.profile.outline, depth, cut_at), h0, h1)
        opening = _pocket_intervals(pocket["profile"], depth, cut_at)
        spans = [span for lo, hi in stock_spans for span in _clip(opening, lo, hi)]
        # Cut away the horizontal footprint of any other void in the wall.
        # This is conservative at a conical tip or rounded hole corner.
        blockers = [(min(q[horizontal] for q in poly), max(q[horizontal] for q in poly)) for poly in sec.geometry["voids"]
                    if all(abs(q[depth] - cut_at) <= eps for q in poly)
                    and min(q[2] for q in poly) < zhi - eps and max(q[2] for q in poly) > zlo + eps]
        blockers += [(min(q[horizontal] for q in box), max(q[horizontal] for q in box)) for box in extra_voids
                     if min(q[depth] for q in box) - eps <= cut_at <= max(q[depth] for q in box) + eps
                     and min(q[2] for q in box) < zhi - eps and max(q[2] for q in box) > zlo + eps]
        for a, b in blockers:
            spans = [(x, y) for lo, hi in spans for x, y in ((lo, min(a, hi)), (max(b, lo), hi)) if y - x > eps]
        yield from ((lo, hi, cut_at) for lo, hi in spans)


def floor_witnesses(part, pocket, sec: SectionPlan) -> list[tuple[float, float, float]]:
    """Find an uninterrupted length of the cut wall between floor and back face."""
    if sec.kind not in {"full", "step"} or sec.view == "side_section":
        return []
    zlo, zhi = part.bbox.zmin, part.bbox.zmax
    if pocket["face"] == "top":
        zhi -= pocket["depth"]
    else:
        zlo += pocket["depth"]
    candidates = [(hi - lo, (lo + hi) / 2, cut_at) for lo, hi, cut_at in _floor_spans(part, pocket, sec, zlo, zhi)]
    if not candidates:
        return []
    _, at, cut_at = max(candidates)
    return [_p3(sec.view, at, cut_at, z) for z in (zlo, zhi)]


def _axial_counterbores(part, sec):
    """Require both shoulders and their adjoining walls on one continuous axial cut."""
    if sec.kind not in {"full", "step"} or sec.view not in {"front", "left"}:
        return []
    horizontal, depth = (AX[a] for a in FRAME[sec.view])
    edges = [(a, b) for line in sec.geometry.get("edges", ()) for a, b in zip(line, line[1:])]
    tol = 1e-6

    def present(a, b):
        return any((math.dist(a, u) <= tol and math.dist(b, v) <= tol)
                   or (math.dist(a, v) <= tol and math.dist(b, u) <= tol) for u, v in edges)

    result = []
    for hole in part.holes:
        if not hole.cbore or hole.slot or hole.intermediate_recesses:
            continue
        diameter, reach = hole.cbore
        radius = diameter / 2
        for inst in hole.instances:
            start = inst.xyz[horizontal]
            if inst.normal[horizontal]:
                ends = sorted((start, start - inst.normal[horizontal] * hole.depth))
            else:
                ends = (start - radius, start + radius)
            if inst.normal[depth] or not any(abs(inst.xyz[depth] - plane) <= tol
                                             and lo <= ends[0] + tol and hi >= ends[1] - tol
                                             for lo, hi, plane in sec.path):
                continue
            radial = 2 if inst.normal[horizontal] else horizontal
            profile = hole_profile(hole)[:4]
            walls = []
            for sign in (-1, 1):
                wall = [tuple(x - n * length + (sign * r if i == radial else 0)
                              for i, (x, n) in enumerate(zip(inst.xyz, inst.normal)))
                        for length, r in profile]
                if not all(present(a, b) for a, b in zip(wall, wall[1:])):
                    break
                walls.append(wall)
            if len(walls) == 2:
                result.append(dict(group=hole.name, index=inst.index, entry_mm=inst.xyz,
                                   normal=inst.normal, diameter_mm=diameter, depth_mm=reach,
                                   pilot_mm=hole.drill, shoulder_width_mm=(diameter - hole.drill) / 2,
                                   wall_points_mm=walls))
    return result


def section_scope(part, sections):
    """Expose the planner's feature choices and nominal floor segments, not CAD verification."""
    targets = {name for name, _, _ in _interesting(part)}
    selected = set()
    cuts = []
    for sec in sections:
        selected.update(sec.features)
        floors = []
        for pocket in part.pockets:
            if (pocket["through"] or pocket["face"] not in ("top", "bottom")
                    or pocket.get("at") is not None or not part.profile):
                continue
            points = floor_witnesses(part, pocket, sec)
            if points:
                floors.append(dict(pocket=pocket["name"], points_mm=points,
                                   thickness_mm=round(math.dist(*points), 6)))
        cuts.append(dict(label=sec.label, kind=sec.kind, view=sec.view, parent=sec.parent,
                         selected_features=sorted(sec.features), cut_points_mm=sec.cut_points,
                         nominal_floor_segments=floors, axial_counterbores=_axial_counterbores(part, sec)))
    counterbores = {hole.name for hole in part.holes if hole.cbore}
    shown = {instance["group"] for cut in cuts for instance in cut["axial_counterbores"]}
    return dict(cuts=cuts, unselected_internal_groups=sorted(targets - selected),
                counterbore_groups_without_axial_evidence=sorted(counterbores - shown))


def floor_surface_point(part, pocket, sec: SectionPlan):
    """Pick a point on the exposed floor edge with room to miss adjacent cut edges."""
    if sec.kind not in {"full", "step"}:
        return None
    floor = (pocket["at"] if pocket["at"] is not None else part.bbox.zmax) - pocket["depth"]
    horizontal = AX[FRAME[sec.view][0]]
    bound = pocket["profile"].bbox2d
    lo, hi = bound[horizontal * 2:horizontal * 2 + 2]
    stock_bounds = ((part.bbox.xmin, part.bbox.xmax), (part.bbox.ymin, part.bbox.ymax))[horizontal]
    # Center the witness on an open channel. In an enclosed cavity prefer the
    # first quarter so that the center is available for width or depth dimensions.
    open_across = lo <= stock_bounds[0] and hi >= stock_bounds[1]
    preferred = lo + (.5 if open_across else .25) * (hi - lo)
    candidates = []
    for a, b, cut_at in _floor_spans(part, pocket, sec, floor - .02, floor):
        if b - a <= .2:
            continue
        clearance = min(1., (b - a) / 4)
        at = min(max(preferred, a + clearance), b - clearance)
        candidates.append((abs(at - preferred), a - b, at, cut_at))
    if not candidates:
        return None
    _, _, at, cut_at = min(candidates)
    return _p3(sec.view, at, cut_at, floor)


def cuts_off_stock_height(sec: SectionPlan) -> bool:
    """Whether either Z extreme has no material edge in the cut."""
    if sec.kind not in {"full", "step"} or sec.view == "side_section":
        return False
    horizontal, depth = (AX[axis] for axis in FRAME[sec.view])

    def spans(contours, z):
        for contour in contours:
            points = [point for point in contour if abs(point[2] - z) < 1e-6]
            if len(points) >= 2:
                positions = [point[horizontal] for point in points]
                yield points[0][depth], min(positions), max(positions)

    for extreme in (sec.bbox.zmin, sec.bbox.zmax):
        openings = sorted(spans(sec.geometry["openings"], extreme))
        has_edge = False
        for depth_at, lo, hi in spans(sec.geometry["solid"], extreme):
            for opening_depth, start, end in openings:
                if abs(depth_at - opening_depth) < 1e-6 and start <= lo + 1e-6:
                    lo = max(lo, end)
            if hi - lo > 1e-6:
                has_edge = True
                break
        if not has_edge:
            return True
    return False


def _outside(seg, rect, hi_: int) -> list:
    """线段（三维点，剖切面上）在 (H, Z) 矩形 rect 之外的部分。"""
    a, b = seg
    h0, h1, z0, z1 = rect
    ah, az, bh, bz = a[hi_], a[2], b[hi_], b[2]
    dh, dz = bh - ah, bz - az
    t0, t1 = 0.0, 1.0
    for p_, q_ in ((-dh, ah - h0), (dh, h1 - ah), (-dz, az - z0), (dz, z1 - az)):
        if abs(p_) < 1e-12:
            if q_ <= 1e-9:  # 平行且在矩形外（含边界）：整段在外
                return [seg]
            continue
        t = q_ / p_
        if p_ < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
    if t1 - t0 <= 1e-9:
        return [seg]
    lerp = lambda t: tuple(a[i] + (b[i] - a[i]) * t for i in range(3))  # noqa: E731
    out = []
    if t0 > 1e-9:
        out.append((a, lerp(t0)))
    if t1 < 1 - 1e-9:
        out.append((lerp(t1), b))
    return out


def _wave(h: float, d: float, view: str, z0: float, z1: float, amp: float, phase: float) -> list:
    """波浪线（局部剖分界，GB/T 4457.4 细实线）：沿 z 方向的正弦折线。"""
    n = max(1, round((z1 - z0) / (7 * amp)))  # 每个周期约 7 倍幅值
    k = 12 * n
    return [_p3(view, h + amp * math.sin(phase + 2 * math.pi * n * i / k), d, z0 + (z1 - z0) * i / k) for i in range(k + 1)]


def _local_breaks(out: dict[str, list], sec: SectionPlan, view: str, zlo: float, zhi: float) -> None:
    """局部剖：实体两端的竖直边换成波浪线（细实线，不画成轮廓），region 为擦除原视图的区域。"""
    h0, h1, d = sec.path[0]
    hi_ = AX[FRAME[view][0]]
    a = sec.wave_amp

    def span(h):  # 波浪线只画在实体上：贴着该端的实体（板 + 凸台）的高度范围
        zs = [q[2] for poly in out["solid"] if any(abs(q[hi_] - h) < 1e-6 for q in poly) for q in poly]
        return (min(zs), max(zs)) if zs else (zlo, zhi)
    w0, w1 = _wave(h0, d, view, *span(h0), a, 0.0), _wave(h1, d, view, *span(h1), a, math.pi)

    def h_at(w, z):  # 波浪线在高度 z 处的 H
        for q0, q1 in zip(w, w[1:]):
            if q0[2] - 1e-9 <= z <= q1[2] + 1e-9:
                t = 0 if q1[2] == q0[2] else (z - q0[2]) / (q1[2] - q0[2])
                return q0[hi_] + t * (q1[hi_] - q0[hi_])
        return w[-1][hi_]

    solids = []
    for poly in out["solid"]:
        hs = [q[hi_] for q in poly]
        zs = [q[2] for q in poly]
        a_, b_, z0, z1 = min(hs), max(hs), min(zs), max(zs)
        left = [q for q in w0 if z0 - 1e-9 <= q[2] <= z1 + 1e-9] if abs(a_ - h0) < 1e-6 else \
            [_p3(view, a_, d, z0), _p3(view, a_, d, z1)]
        right = [q for q in w1 if z0 - 1e-9 <= q[2] <= z1 + 1e-9] if abs(b_ - h1) < 1e-6 else \
            [_p3(view, b_, d, z0), _p3(view, b_, d, z1)]
        if abs(a_ - h0) < 1e-6:
            left = [_p3(view, h_at(w0, z0), d, z0)] + left + [_p3(view, h_at(w0, z1), d, z1)]
        if abs(b_ - h1) < 1e-6:
            right = [_p3(view, h_at(w1, z0), d, z0)] + right + [_p3(view, h_at(w1, z1), d, z1)]
        solids.append(right + left[::-1])  # 下 → 右侧上行 → 上 → 左侧下行
    out["solid"] = solids
    out["breaks"] = [w0, w1]
    out["region"] = [w0 + w1[::-1]]


def cut_line(p, sec: SectionPlan, scale: float = 1.0) -> list[tuple[float, float, float]]:
    """父视图上的剖切线，两端在图纸上伸出外形 6 mm（模型 mm = 6/比例），
    使 5 mm 长的起止粗短画整段落在轮廓外、不与轮廓线相交（GB/T 4458.6）。局部剖剖切位置明显，不画剖切符号。"""
    if sec.kind == "local":
        return []
    ha, da = FRAME[sec.view]
    z = p.bbox.zmax
    ext = 6.0 / (scale or 1.0)
    if sec.view == "left" and sec.parent == "front" and sec.kind == "full":
        x = sec.path[0][2]
        return [(x, p.bbox.ymin, p.bbox.zmin - ext), (x, p.bbox.ymin, z + ext)]
    pts = []
    for i, (h0, h1, d) in enumerate(sec.path):
        a = h0 - (ext if i == 0 else 0)
        b = h1 + (ext if i == len(sec.path) - 1 else 0)
        pts.append(_p3(sec.view, a, d, z))  # 首段起点 / 阶梯转折点
        pts.append(_p3(sec.view, b, d, z))
    return pts
