"""整机包络检查：跨实例逐对、运动区间扫掠、禁区、产品取放、作用点和工位流向。CAD 无关。

只凭包络能下的结论（措辞固定，不得越级）：
E0 包络分离——包络数据正确的前提下，公称实体不相交；
E1 包络重叠——未决，不能判定干涉或不干涉；
S1 实体干涉——两件都是实心长方体、相对轴向对齐且重叠超过容差。

所有盒子是 [xmin,xmax,ymin,ymax,zmin,zmax]，长度 mm，矩阵是刚体 4×4。
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from .. import standards
from ..approach import _pair, _vector
from ..ir.assembly_resolve import apply, identity, matmul, motion_chain, motion_matrix, translate, world_box
from ..ir.resolve import Box
from ..process_order import ProcessRoute, check_process_order

TOL = 0.01  # 贴合容差
ANGLE_TOL_DEG = 1.0  # 作用点方向容差；目标可用 tolerance_deg 覆盖
MAX_PAIRS = 200_000  # 详细判定的对数上限（世界包围盒已分开的对不占名额）
MAX_ROWS = 5_000  # 总对数不超过它时，报告逐对列出包络分离的行
MAX_LISTED = 200  # 同一代码的 finding 条数上限

E0_TEXT = "包络数据正确的前提下，公称实体不相交"
E1_TEXT = "未决，不能判定干涉或不干涉"
S1_TEXT = "实体干涉"

_RANK = {"E0": 0, "T": 0.5, "E1": 1, "S1": 2}  # T：已声明的螺纹连接
_NOT_CHECKED = (
    ("solid_interference", "实体级干涉"), ("motion_timing", "动作时序"), ("human_safety", "人机安全"),
    ("piping", "管线"), ("tolerance_stack", "公差累积"), ("stiffness", "刚度"),
    ("tool_space", "螺钉工具空间"),
)
_AXES = {"X": (1.0, 0.0, 0.0), "Y": (0.0, 1.0, 0.0), "Z": (0.0, 0.0, 1.0)}


# ---------------- 几何 ----------------
@dataclass(eq=False)
class _Shape:
    """某一姿态下的一个盒子。"""
    name: str
    owner: str
    kind: str  # leaf | product | keepout
    solid: bool
    matrix: list
    key: tuple  # 盒子与姿态，相同则判定结果相同
    aabb: tuple  # 世界轴包围盒
    center: tuple
    axes: tuple  # 三个局部轴的世界方向
    half: tuple
    aligned: bool  # 局部轴与世界轴平行（世界包围盒即盒子本身）


def _unit_or_zero(x: float) -> bool:
    return abs(x) <= 1e-9 or abs(abs(x) - 1) <= 1e-9


def _shape(name: str, owner: str, kind: str, solid: bool, local: tuple, m: list) -> _Shape:
    box = world_box(m, Box(*local))
    axes = tuple(tuple(m[i][k] for i in range(3)) for k in range(3))
    return _Shape(
        name, owner, kind, solid, m,
        (local, tuple(round(m[i][j], 9) for i in range(3) for j in range(4))),
        (box.xmin, box.xmax, box.ymin, box.ymax, box.zmin, box.zmax),
        apply(m, tuple((local[i] + local[i + 1]) / 2 for i in (0, 2, 4))),
        axes, tuple((local[i + 1] - local[i]) / 2 for i in (0, 2, 4)),
        all(_unit_or_zero(v) for axis in axes for v in axis))


def _dot(a, b) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b) -> tuple:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _common(a: tuple, b: tuple) -> list[float]:
    """两个世界包围盒交集的三向尺寸。"""
    return [min(a[i + 1], b[i + 1]) - max(a[i], b[i]) for i in (0, 2, 4)]


def _hull(a: tuple, b: tuple) -> tuple:
    return tuple((min if i % 2 == 0 else max)(a[i], b[i]) for i in range(6))


def _judge(a: _Shape, b: _Shape, tol: float) -> tuple[str, str, Any]:
    """静态判定 → (grade, method, E0 为间隙 mm，否则为三向重叠 mm)。"""
    A, B = a.aabb, b.aabb
    gaps = [max(B[i] - A[i + 1], A[i] - B[i + 1]) for i in (0, 2, 4)]
    if max(gaps) >= -tol:
        return "E0", "world_aabb", math.hypot(*(max(0.0, g) for g in gaps))
    d = tuple(q - p for p, q in zip(a.center, b.center))
    rel = [[_dot(x, y) for y in b.axes] for x in a.axes]
    if all(_unit_or_zero(v) for row in rel for v in row):
        local = [abs(_dot(x, d)) - a.half[i] - sum(abs(rel[i][k]) * b.half[k] for k in range(3))
                 for i, x in enumerate(a.axes)]
        if max(local) >= -tol:
            return "E0", "obb_sat", math.hypot(*(max(0.0, g) for g in local))
        if a.aligned:
            overlap = _common(A, B)
        else:
            overlap = [min(-g, 2 * a.half[i], 2 * sum(abs(rel[i][k]) * b.half[k] for k in range(3)))
                       for i, g in enumerate(local)]
        return ("S1" if a.solid and b.solid else "E1"), "aligned_box", overlap
    widest = -math.inf
    for n in (*a.axes, *b.axes, *(_cross(x, y) for x in a.axes for y in b.axes)):
        length = math.hypot(*n)
        if length < 1e-9:
            continue
        sep = (abs(_dot(n, d)) - sum(h * abs(_dot(n, x)) for h, x in zip(a.half, a.axes))
               - sum(h * abs(_dot(n, x)) for h, x in zip(b.half, b.axes))) / length
        widest = max(widest, sep)
        if sep >= -tol:
            return "E0", "obb_sat", max(0.0, widest)
    return "E1", "obb_sat", _common(A, B)


def _axis_of(d) -> int | None:
    moved = [i for i in range(3) if abs(d[i]) > 1e-6]
    return moved[0] if len(moved) == 1 else None


def _swept(end: tuple, obstacle: tuple, d, axis: int) -> list[float]:
    """end 是运动件终点包围盒，沿 d 直线到达；返回整个区间上的三向间隙（负值为重叠）。"""
    offset = _vector([-round(d[i], 9) if i == axis else 0.0 for i in range(3)], 3)
    box = _vector([round(v, 9) for v in end], 6)
    other = _vector([round(v, 9) for v in obstacle], 6)
    return _pair(box, other, offset, axis)["axis_gaps_mm"]


def _candidates(shapes: list[_Shape], boxes: list[tuple], tol: float, wanted) -> list[tuple[_Shape, _Shape]]:
    """扫描排序。返回三向重叠都超过容差的对；其余对的包围盒已证明分开。"""
    if not shapes:
        return []
    axis = max((0, 2, 4), key=lambda i: max(x[i + 1] for x in boxes) - min(x[i] for x in boxes))
    j, k = (i for i in (0, 2, 4) if i != axis)
    order = sorted(range(len(shapes)), key=lambda n: boxes[n][axis])
    out = []
    for pos, n in enumerate(order):
        A, end = boxes[n], boxes[n][axis + 1] - tol
        for other in order[pos + 1:]:
            B = boxes[other]
            if B[axis] >= end:
                break
            if (B[axis + 1] - B[axis] > tol and A[j + 1] - B[j] > tol and B[j + 1] - A[j] > tol
                    and A[k + 1] - B[k] > tol and B[k + 1] - A[k] > tol and wanted(shapes[n], shapes[other])):
                a, b = shapes[n], shapes[other]
                out.append((a, b) if a.name < b.name else (b, a))
    out.sort(key=lambda p: (p[0].name, p[1].name))
    return out


def _cross_pair(a: _Shape, b: _Shape) -> bool:
    return a.owner != b.owner and not (a.kind == "product" and b.kind == "product")


def _cross_count(shapes) -> int:
    """跨实例叶子件对 + 叶子件与产品对。"""
    owners: dict[str, int] = {}
    products = 0
    for s in shapes:
        if s[1] == "product":
            products += 1
        else:
            owners[s[0]] = owners.get(s[0], 0) + 1
    leaves = sum(owners.values())
    return (leaves * leaves - sum(n * n for n in owners.values())) // 2 + leaves * products


# ---------------- 输入 ----------------
def _matrix(value) -> list | None:
    try:
        m = [[float(v) for v in row] for row in value]
    except (TypeError, ValueError):
        return None
    if len(m) != 4 or any(len(row) != 4 or not all(map(math.isfinite, row)) for row in m):
        return None
    for i in range(3):
        for j in range(3):
            if abs(sum(m[k][i] * m[k][j] for k in range(3)) - (i == j)) > 1e-6:
                return None
    return m


def _box(value) -> tuple | None:
    try:
        box = tuple(float(v) for v in value)
    except (TypeError, ValueError):
        return None
    if len(box) != 6 or not all(map(math.isfinite, box)) or any(box[i] >= box[i + 1] for i in (0, 2, 4)):
        return None
    return box


def _direction(value) -> tuple | None:
    """单位向量。接受 "X"/"+Z"/"-y" 或三个分量。"""
    if isinstance(value, str):
        text = value.strip().upper()
        sign = -1.0 if text.startswith("-") else 1.0
        axis = _AXES.get(text.lstrip("+-"))
        return tuple(sign * v + 0.0 for v in axis) if axis else None
    try:
        v = tuple(float(x) for x in value)
    except (TypeError, ValueError):
        return None
    length = math.hypot(*v) if len(v) == 3 else 0.0
    return tuple(x / length for x in v) if math.isfinite(length) and length > 1e-12 else None


def _state_rows(layout: Mapping, poses: Mapping) -> list[tuple[str, dict]]:
    """[(状态 id, {实例: 运动状态名})]，对应 layout.State；没有 states 时取位姿里的状态。"""
    if not layout.get("states"):
        return [(name, {}) for name in poses]
    return [(row["id"], dict(row.get("set") or {})) for row in layout["states"]]


def _point(value) -> tuple | None:
    """三个有限数（点坐标）。"""
    try:
        v = tuple(float(x) for x in value)
    except (TypeError, ValueError):
        return None
    return v if len(v) == 3 and all(map(math.isfinite, v)) else None


def _fraction(motion: Mapping, wanted: str | None) -> float | None:
    """与 posegraph 一致：实例指定的状态名该运动有就用，否则用 default。"""
    states = motion.get("states") or {}
    value = states.get(wanted if wanted in states else motion.get("default"))
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


class _Out:
    """finding 去重合并 + 每类条数上限。格式同 design/check.py 的 Findings。"""

    def __init__(self):
        self.rows: dict[tuple, dict] = {}

    def add(self, level, code, path, message, fix, state: str | None = None, *, objects=None, overlap=None):
        row = self.rows.setdefault((level, code, path, message), {"fix": fix, "states": []})
        if state is not None and state not in row["states"]:
            row["states"].append(state)
        if objects is not None:
            row["objects"] = sorted(objects)
        if overlap is not None:  # 多个状态取各向最大重叠
            old = row.get("overlap_mm", overlap)
            row["overlap_mm"] = [round(max(x, y), 3) for x, y in zip(old, overlap)]

    def findings(self):
        from .check import Findings  # 延迟导入：check 接入本模块时避免成环

        out, count, dropped = Findings(), {}, {}
        for (level, code, path, message), row in self.rows.items():
            count[code] = count.get(code, 0) + 1
            if count[code] > MAX_LISTED:
                dropped[code, level] = dropped.get((code, level), 0) + 1
                continue
            if row["states"]:
                message += f"（状态：{'、'.join(row['states'])}）"
            out.add(level, code, path, message, row["fix"])
            if "objects" in row:  # 结构化字段：确认项的稳定键用
                out[-1].update(objects=row["objects"], states=row["states"],
                               **({"overlap_mm": row["overlap_mm"]} if "overlap_mm" in row else {}))
        for (code, level), n in dropped.items():
            out.add(level, "listing_truncated", "machine", f"{code} 另有 {n} 条未逐条列出，完整清单见 report",
                    "按 report 逐条复核")
        return out


class _Report:
    """相同结论按 (check, a, b, grade, method) 合并，状态列在一起。"""

    def __init__(self):
        self.rows: dict[tuple, dict] = {}

    def add(self, check, state, a, b, grade, value, method):
        key = (check, a, b, grade, method)
        field = "gap_mm" if grade == "E0" else "overlap_mm" if grade in ("E1", "S1", "T") else None
        row = self.rows.get(key)
        if row is None:
            row = self.rows[key] = {"check": check, "state": [], "a": a, "b": b, "grade": grade, "method": method}
        if state is not None and (not row["state"] or row["state"][-1] != state):
            row["state"].append(state)
        if field and value is not None:
            old = row.get(field)
            if field == "gap_mm":
                value = round(value, 3)
                row[field] = value if old is None else min(old, value)
            else:
                value = [round(v, 3) for v in value]
                row[field] = value if old is None else [max(x, y) for x, y in zip(old, value)]


# ---------------- 主入口 ----------------
def check_machine(layout: Mapping, poses: Mapping, instances: Mapping, products: Mapping, *,
                  max_pairs: int = MAX_PAIRS, tol: float = TOL,
                  expected: Mapping[tuple[str, str], str] | None = None) -> tuple[list[dict], list[dict]]:
    """整机包络检查 → (findings, report)。

    layout: placements/states/targets/keepouts/access/flow（见各检查）；poses: {状态: {实例或"产品@工位": 4×4}}；
    instances: {实例: {leaves, motions, action_points}}；products: {id: {bbox}}。
    access 的 direction 是世界方向；targets 的 point_mm、direction 在产品坐标系，direction 是该处向外的法向，
    作用点矩阵的 +Z 是作用方向，两者应相对。
    expected: {(实体名, 实体名)（按名字排序）: 说明}，重叠属预期的实体对，单列一类，不算分离也不算未决。
    """
    expected = expected or {}
    out, report = _Out(), _Report()
    states = _state_rows(layout, poses)

    # 实体清单：(名字, owner, kind, solid, 局部盒, 相对 owner 的矩阵, 随动运动名)
    specs: list[tuple] = []
    declared: list[tuple] = []  # (owner, kind, name)，含几何无效的，用于对数统计
    broken: set[str] = set()  # 至少一个状态没查到的实体

    def bad(name, path, what):
        broken.add(name)
        out.add("error", "bad_geometry", path, f"{name} 的{what}无效，未检查", "改正包围盒或矩阵")

    for inst, data in instances.items():
        for i, leaf in enumerate(data.get("leaves") or []):
            name = f"{inst}/{leaf['path']}"
            declared.append((inst, "leaf", name))
            box, m = _box(leaf.get("bbox")), _matrix(leaf.get("matrix") or identity())
            if box is None or m is None:
                bad(name, f"instances.{inst}.leaves[{i}]", "包围盒或矩阵")
                continue
            specs.append((name, inst, "leaf", bool(leaf.get("solid_is_box")), box, m, leaf.get("moves_with")))
    placements = layout.get("placements") or []
    for i, row in enumerate(placements):
        name = f"{row['product']}@{row['station']}"
        if any(d[2] == name for d in declared):
            continue
        declared.append((name, "product", name))
        data = products.get(row["product"]) or {}
        box = _box(data.get("bbox"))
        if box is None:
            bad(name, f"placements[{i}]", "产品包围盒")
            continue
        specs.append((name, name, "product", bool(data.get("solid_is_box")), box, identity(), None))

    # 各状态下的位姿
    cache_shape: dict[tuple, _Shape] = {}

    def shape(name, owner, kind, solid, local, m) -> _Shape:
        key = (name, local, tuple(v for row in m[:3] for v in row))
        if key not in cache_shape:
            cache_shape[key] = _shape(name, owner, kind, solid, local, m)
        return cache_shape[key]

    scenes: list[tuple[str, dict[str, _Shape], dict[str, list], dict[str, tuple]]] = []
    for state, settings in states:
        pose = poses.get(state) or {}
        frames: dict[str, list] = {}
        for owner in [*instances, *(d[2] for d in declared if d[1] == "product")]:
            if owner not in pose:
                out.add("error", "pose_missing", f"poses.{owner}", f"{owner} 没有位姿，相关项未检查",
                        "在位姿求解结果里补齐该实例或产品", state)
                broken.update(d[2] for d in declared if d[0] == owner)
                continue
            m = _matrix(pose[owner])
            if m is None:
                out.add("error", "bad_geometry", f"poses.{owner}", f"{owner} 的位姿矩阵不是刚体变换，相关项未检查",
                        "改正位姿", state)
                broken.update(d[2] for d in declared if d[0] == owner)
                continue
            frames[owner] = m
        fractions: dict[str, tuple] = {}  # "实例.运动" → (比例, 实例坐标系位移)
        for inst, data in instances.items():
            for name, motion in (data.get("motions") or {}).items():
                key = f"{inst}.{name}"
                f = _fraction(motion, settings.get(inst))
                axis = _direction(motion.get("axis"))
                rotary = motion.get("kind") == "rotary"
                travel = motion.get("angle_deg" if rotary else "travel_mm")
                if (f is None or axis is None or not isinstance(travel, (int, float)) or not math.isfinite(travel)
                        or (rotary and _point(motion.get("center")) is None)):
                    out.add("error", "state_invalid", f"instances.{inst}.motions.{name}",
                            f"运动 {key} 的状态、轴或行程无法解释，随动件未检查", "改正状态名、axis 或 travel_mm", state)
                    continue
                fractions[key] = (f, motion_matrix(dict(motion, axis=axis), f) if rotary
                                  else translate(*(f * travel * v for v in axis)))
        own = dict(fractions)  # 各级自身的位移；串联运动再按链逐级合成
        for inst, data in instances.items():
            rows = data.get("motions") or {}
            for name, motion in rows.items():
                key = f"{inst}.{name}"
                if not motion.get("rides_on") or key not in own:
                    continue
                try:
                    chain = motion_chain(rows, name)
                except ValueError as exc:
                    out.add("error", "state_invalid", f"instances.{inst}.motions.{name}",
                            f"运动 {key}：{exc}，随动件未检查", "改正 rides_on", state)
                    fractions.pop(key, None)
                    continue
                if any(f"{inst}.{n}" not in own for n in chain):
                    fractions.pop(key, None)
                    continue
                m = own[f"{inst}.{chain[0]}"][1]
                for n in chain[1:]:
                    m = matmul(m, own[f"{inst}.{n}"][1])
                fractions[key] = (own[key][0], m)
        for inst, wanted in settings.items():
            motions = (instances.get(inst) or {}).get("motions") or {}
            if not any(wanted in (m.get("states") or {}) for m in motions.values()):
                out.add("error", "state_invalid", "layout.states", f"{inst} 没有运动状态 {wanted}，随动件未检查",
                        "改成该实例已有的运动状态名", state)
                for name in motions:
                    fractions.pop(f"{inst}.{name}", None)
        shapes: dict[str, _Shape] = {}
        for name, owner, kind, solid, local, rel, moves in specs:
            if owner not in frames:
                continue
            m = frames[owner]
            if moves:
                if f"{owner}.{moves}" not in fractions:
                    if moves not in (instances[owner].get("motions") or {}):
                        out.add("error", "state_invalid", f"instances.{owner}.leaves",
                                f"{name} 随动的运动 {moves} 不存在，未检查", "改正 moves_with")
                    broken.add(name)
                    continue
                m = matmul(m, fractions[f"{owner}.{moves}"][1])
            shapes[name] = shape(name, owner, kind, solid, local, matmul(m, rel))
        scenes.append((state, shapes, frames, fractions))
    if not states:
        out.add("error", "state_invalid", "layout.states", "没有任何状态，几何未检查", "给出状态和位姿")
        broken.update(d[2] for d in declared)

    total = _cross_count(declared)
    worst: dict[tuple[str, str], str] = {}
    unchecked: set[tuple[str, str]] = set()
    verdicts: dict[tuple, tuple] = {}
    seen: set[tuple[str, str]] = set()
    list_all = total <= MAX_ROWS

    def note(a: str, b: str, grade: str):
        if _RANK[grade] > _RANK.get(worst.get((a, b)), -1):
            worst[a, b] = grade

    def within_budget(budget: set, pair: tuple) -> bool:
        if pair not in budget:
            if len(budget) >= max_pairs:
                return False
            budget.add(pair)
        return True

    # 1、2 逐状态跨实例比较
    for state, shapes, _, _ in scenes:
        items = list(shapes.values())
        near = _candidates(items, [s.aabb for s in items], tol, _cross_pair)
        judged = set()
        for a, b in near:
            pair = (a.name, b.name)
            judged.add(pair)
            if not within_budget(seen, pair):
                unchecked.add(pair)
                continue
            key = (a.name, a.key, b.name, b.key)
            if key not in verdicts:
                verdicts[key] = _judge(a, b, tol)
            grade, method, value = verdicts[key]
            if grade != "E0" and pair in expected:
                note(*pair, "T")
                report.add("thread", state, *pair, "T", value, method)
                out.add("warning", "threaded_joint", f"machine.pairs[{a.name}|{b.name}]", expected[pair],
                        "工程师确认螺纹规格和旋合长度", state)
                continue
            note(*pair, grade)
            report.add("pair", state, *pair, grade, value, method)
            if grade == "E1":
                out.add("pending", "envelope_unresolved", f"machine.pairs[{a.name}|{b.name}]",
                        f"{a.name} 与 {b.name} 包络重叠：{E1_TEXT}", "工程师在实体模型上复核", state,
                        objects=pair, overlap=value)
            elif grade == "S1":
                out.add("error", "solid_interference", f"machine.pairs[{a.name}|{b.name}]",
                        f"{a.name} 与 {b.name} {S1_TEXT}，三向重叠 {[round(v, 3) for v in value]} mm",
                        "移动机构或改件", state)
        if list_all:
            for i, a in enumerate(items):
                for b in items[i + 1:]:
                    x, y = (a, b) if a.name < b.name else (b, a)
                    if _cross_pair(a, b) and (x.name, y.name) not in judged:
                        report.add("pair", state, x.name, y.name, "E0", _judge(x, y, tol)[2], "world_aabb")

    keepouts = _keepout_shapes(layout, scenes, shape, out)

    # 3 相邻状态之间的直线运动
    sweep_seen: set[tuple[str, str]] = set()
    sweep_skipped = 0
    moves_of = {s[0]: s[6] for s in specs}
    for (s0, before, _, f0), (s1, after, _, f1) in pairwise(scenes):
        span = f"{s0}→{s1}"
        bodies = {n: (before[n], after[n]) for n in after if n in before}
        for name, (old, new) in keepouts.get((s0, s1), {}).items():
            bodies[name] = (old, new)
        motion: dict[str, tuple] = {}  # 名字 → (位移, 轴, 驱动运动)
        turning: set[str] = set()
        for name, (old, new) in bodies.items():
            if any(abs(x - y) > 1e-9 for u, v in zip(old.axes, new.axes) for x, y in zip(u, v)):
                turning.add(name)
                continue
            d = tuple(q - p for p, q in zip(old.center, new.center))
            if max(map(abs, d)) > 1e-6:
                moves = moves_of.get(name)
                drive = None
                if moves:  # 驱动它的是链上本区间内真正动了的那些运动
                    rows_ = (instances.get(new.owner) or {}).get("motions") or {}
                    try:
                        links = motion_chain(rows_, moves)
                    except ValueError:
                        links = [moves]
                    changed = [n for n in links if abs(f0.get(f"{new.owner}.{n}", (0,))[0]
                                                       - f1.get(f"{new.owner}.{n}", (0,))[0]) > 1e-12]
                    drive = ",".join(f"{new.owner}.{n}" for n in changed) or None
                motion[name] = (d, _axis_of(d), drive)
        for name in sorted(turning):
            sweep_skipped += 1
            out.add("pending", "sweep_not_checked", f"machine.motion[{name}]",
                    f"{name} 在运动区间内有回转，扫掠未检查", "工程师复核运动空间", span, objects=[name])
            report.add("sweep", span, name, None, "not_checked", None, "rotation")
        for name, (d, axis, _) in sorted(motion.items()):
            if axis is None:
                sweep_skipped += 1
                out.add("pending", "sweep_not_checked", f"machine.motion[{name}]",
                        f"{name} 斜向平移，扫掠未检查", "工程师复核运动空间", span, objects=[name])
                report.add("sweep", span, name, None, "not_checked", None, "oblique")
        if not motion:
            continue
        ordered = {name: pair[1] for name, pair in bodies.items() if name not in turning
                   and (name not in motion or motion[name][1] is not None)}
        boxes = [_hull(bodies[name][0].aabb, s.aabb) for name, s in ordered.items()]

        def moving_pair(a, b, motion=motion):
            if a.name not in motion and b.name not in motion:
                return False
            if "keepout" in (a.kind, b.kind):
                keep, other = (a, b) if a.kind == "keepout" else (b, a)
                return other.kind == "leaf" and other.owner != keep.owner
            return _cross_pair(a, b)

        unsynced: set[tuple[str, str]] = set()
        for a, b in _candidates(list(ordered.values()), boxes, tol, moving_pair):
            pair = (a.name, b.name)
            ma, mb = motion.get(a.name), motion.get(b.name)
            if ma and mb:
                same = max(abs(x - y) for x, y in zip(ma[0], mb[0])) <= 1e-6
                if same and not (ma[2] and mb[2] and ma[2] != mb[2]):
                    continue  # 同位移随动，相对静止，端点状态已比较
                unsynced.add(pair)
                report.add("sweep", span, *pair, "not_checked", None, "unsynchronized")
                continue
            if not within_budget(sweep_seen, pair):
                unchecked.add(pair)
                continue
            mover, fixed = (a, b) if ma else (b, a)
            d, axis, _ = motion[mover.name]
            gaps = _swept(mover.aabb, fixed.aabb, d, axis)
            keep = "keepout" in (a.kind, b.kind)
            if max(gaps) >= -tol:
                if not keep:
                    note(*pair, "E0")
                report.add("sweep", span, *pair, "E0", math.hypot(*(max(0.0, g) for g in gaps)), "swept_aabb")
                continue
            if not (mover.aligned and fixed.aligned):
                sweep_skipped += 1
                out.add("pending", "sweep_not_checked", f"machine.pairs[{a.name}|{b.name}]",
                        f"{a.name} 与 {b.name}：姿态未轴向对齐且扫掠包围盒重叠，扫掠未检查", "工程师复核运动空间", span,
                        objects=pair)
                report.add("sweep", span, *pair, "not_checked", None, "not_axis_aligned")
                continue
            grade = "S1" if a.solid and b.solid else "E1"
            common = _common(_hull(bodies[mover.name][0].aabb, mover.aabb), fixed.aabb)
            report.add("sweep", span, *pair, grade, common, "swept_aabb")
            if not keep:
                note(*pair, grade)
            # 端点状态已经报过同一结论时不重复
            both_active = True
            ends = [verdicts.get((a.name, bodies[a.name][i].key, b.name, bodies[b.name][i].key)) for i in (0, 1)]
            if keep:  # 只在禁区生效的端点上算"已经报过"
                zone = a.name if a.kind == "keepout" else b.name
                active = [i for i, s in enumerate((s0, s1)) if zone in keepouts[s]]
                both_active = len(active) == 2
                ends = [_judge(bodies[a.name][i], bodies[b.name][i], tol) for i in active]
            if any(v and v[0] == grade for v in ends):
                continue
            # 禁区只在一端生效时，途中是否受限取决于时序，不能定为错误
            level = "error" if grade == "S1" and both_active else "pending"
            said = S1_TEXT if grade == "S1" else f"扫掠包络重叠：{E1_TEXT}"
            out.add(level, "sweep_interference" if level == "error" else "sweep_unresolved",
                    f"machine.pairs[{a.name}|{b.name}]", f"运动途中 {a.name} 与 {b.name} {said}",
                    "改行程、让位或复核动作顺序", span, objects=pair, overlap=common)
        if unsynced:
            sweep_skipped += len(unsynced)
            names = "、".join(sorted({n for p in unsynced for n in p if n in motion})[:8])
            out.add("pending", "sweep_not_checked", "machine.motion",
                    f"多处同时运动且不同步，运动件之间 {len(unsynced)} 对扫掠未检查（{names}）",
                    "给出时序后复核", span)

    _check_keepouts(keepouts, scenes, tol, max_pairs, out, report)
    _check_access(layout, scenes, tol, max_pairs, out, report)
    _check_targets(layout, instances, scenes, out, report)
    _check_flow(layout, scenes, out, report)
    tools = _check_tools(instances, scenes, shape, out, report)

    # 8 固定未查项
    for key, label in _NOT_CHECKED:
        if key == "tool_space" and tools:
            label = (f"螺钉工具空间的其余部分：只按包络查了 {tools} 个内六角螺钉头沿轴线的扳手短臂直段；扳手回转、套筒和棘轮、"
                     "螺母扳手、未建实体的机构间连接螺钉、装配顺序")
        out.add("pending", "not_checked", f"machine.not_checked.{key}", f"未检查：{label}", "工程师人工复核")
        report.add("not_checked", None, label, None, "not_checked", None, "not_implemented")

    # 汇总
    unresolved = sum(g == "E1" for g in worst.values())
    interfering = sum(g == "S1" for g in worst.values())
    threaded = sum(g == "T" for g in worst.values())
    intact = [d for d in declared if d[2] not in broken]
    open_pairs = total - _cross_count(intact)  # 含没查到实体的对
    owner = {d[2]: d[:2] for d in declared}

    def counted(pair):
        return all(n in owner for n in pair) and not any(n in broken for n in pair)

    open_pairs += sum(counted(p) and worst.get(p) in (None, "E0") for p in unchecked)
    open_pairs -= sum(g != "E0" and (p[0] in broken or p[1] in broken)
                      for p, g in worst.items() if all(n in owner for n in p))
    separated = total - unresolved - interfering - threaded - open_pairs
    text = f"包络级：分离 {separated} 对，未决 {unresolved} 对，实体干涉 {interfering} 对；实体级未检查"
    if threaded:
        text += f"；已声明螺纹连接 {threaded} 对（包络重叠属预期）"
    if open_pairs:
        text += f"；另有 {open_pairs} 对没有查完"
    if sweep_skipped:
        text += f"；运动区间另有 {sweep_skipped} 项未检查"
    if unchecked:
        out.add("pending", "pairs_truncated", "machine.pairs",
                f"对数超过上限 {max_pairs}，有 {len(unchecked)} 对没有查完", "提高 max_pairs 或分区检查")
    out.add("warning", "envelope_summary", "machine",
            text + f"。分离指{E0_TEXT}。同一实例内部未比较（由模板自检负责），产品之间未比较；"
            "运动扫掠只查状态列表中相邻的两个状态", "按未决和未查清单复核")
    rows = list(report.rows.values())
    rows.insert(0, {"check": "summary", "state": [s for s, _ in states], "a": None, "b": None, "grade": None,
                        "method": text, "total": total, "separated": separated, "unresolved": unresolved,
                        "interfering": interfering, "threaded": threaded, "unchecked": open_pairs, "separated_rows_listed": list_all})
    return list(out.findings()), rows


# ---------------- 4 禁区 ----------------
def _keepout_shapes(layout, scenes, shape, out) -> dict:
    """{状态: {名: _Shape}}，另加 {(s0, s1): {名: (前, 后)}} 供扫掠用（只收不动的禁区）。"""
    result: dict = {}
    known = [s for s, *_ in scenes]
    frames_of: dict[str, dict[str, _Shape]] = {s: {} for s in known}
    at_any: dict[str, dict[str, _Shape]] = {s: {} for s in known}
    for i, row in enumerate(layout.get("keepouts") or []):
        path = f"keepouts[{i}]"
        box, frame = _box(row.get("box_mm")), row.get("frame") or "W"
        if box is None:
            out.add("error", "bad_geometry", path, f"禁区 {row.get('id')} 的 box_mm 无效，未检查", "改正 box_mm")
            continue
        for s in set(row.get("states") or []) - set(known):
            out.add("error", "state_invalid", path, f"禁区 {row.get('id')} 引用了不存在的状态 {s}", "改正状态名")
        for state, _, frames, _ in scenes:
            m = identity() if frame == "W" else frames.get(frame)
            if m is None:
                out.add("error", "pose_missing", path, f"禁区 {row.get('id')} 的坐标系 {frame} 没有位姿，未检查",
                        "改正 frame 或补齐位姿", state)
                continue
            name = f"禁区:{row.get('id')}"
            body = shape(name, frame, "keepout", True, box, m)
            at_any[state][name] = body
            if not row.get("states") or state in row["states"]:
                frames_of[state][name] = body
    result.update(frames_of)
    for s0, s1 in pairwise(known):
        result[s0, s1] = {
            name: (at_any[s0][name], body) for name, body in at_any[s1].items()
            if name in at_any[s0] and at_any[s0][name].key == body.key
            and (name in frames_of[s0] or name in frames_of[s1])}
    return result


def _check_keepouts(keepouts, scenes, tol, max_pairs, out, report):
    budget: set = set()
    skipped: set = set()
    size = max((len(keepouts.get(s, {})) * len(shapes) for s, shapes, *_ in scenes), default=0)
    for state, shapes, *_ in scenes:
        for name, keep in keepouts.get(state, {}).items():
            for leaf in shapes.values():
                if leaf.kind != "leaf" or leaf.owner == keep.owner:
                    continue
                grade, method, value = _judge(keep, leaf, tol)
                if grade == "E0":
                    if size <= MAX_ROWS:
                        report.add("keepout", state, name, leaf.name, grade, value, method)
                    continue
                if (name, leaf.name) not in budget:
                    if len(budget) >= max_pairs:
                        skipped.add((name, leaf.name))
                        continue
                    budget.add((name, leaf.name))
                report.add("keepout", state, name, leaf.name, grade, value, method)
                if grade == "S1":
                    out.add("error", "keepout_intrusion", f"machine.keepouts[{name}|{leaf.name}]",
                            f"{leaf.name} 侵入{name}", "移出禁区", state)
                else:
                    out.add("pending", "keepout_unresolved", f"machine.keepouts[{name}|{leaf.name}]",
                            f"{leaf.name} 与{name}包络重叠：{E1_TEXT}", "工程师在实体模型上复核", state,
                            objects=[name, leaf.name], overlap=value)
    if skipped:
        out.add("pending", "pairs_truncated", "machine.keepouts",
                f"禁区比较超过上限 {max_pairs}，有 {len(skipped)} 对没有查完", "提高 max_pairs 或分区检查")


# ---------------- 5 产品取放 ----------------
def _check_access(layout, scenes, tol, max_pairs, out, report):
    rows = layout.get("access") or []
    if rows:
        out.add("pending", "not_checked", "machine.not_checked.hand_space", "未检查：产品取放的手和夹爪空间",
                "工程师人工复核")
    budget = 0
    for i, row in enumerate(rows):
        name = f"{row.get('product')}@{row.get('station')}"
        path = f"access[{i}]"
        direction, travel = _direction(row.get("direction")), row.get("travel_mm")
        if direction is None or not isinstance(travel, (int, float)) or not math.isfinite(travel) or travel <= 0:
            out.add("error", "access_invalid", path, f"{name} 的取放方向或行程无效，未检查", "改正 direction、travel_mm")
            continue
        d = tuple(travel * v for v in direction)
        axis = _axis_of(d)
        wanted = row.get("states") or ([row["state"]] if row.get("state") else [s for s, *_ in scenes])
        for state in set(wanted) - {s for s, *_ in scenes}:
            out.add("error", "state_invalid", path, f"取放引用了不存在的状态 {state}", "改正状态名")
        for state, shapes, *_ in scenes:
            if state not in wanted:
                continue
            start = shapes.get(name)
            if start is None:
                out.add("error", "access_invalid", path, f"{name} 没有放置或位姿，取放未检查", "补齐放置与位姿", state)
                continue
            if axis is None or not start.aligned:
                out.add("pending", "access_not_checked", path, f"{name} 斜向取放或姿态未轴向对齐，未检查",
                        "工程师复核取放空间", state, objects=[name])
                report.add("access", state, name, None, "not_checked", None, "oblique")
                continue
            lo, hi = 2 * axis, 2 * axis + 1
            end = tuple(v + d[n // 2] for n, v in enumerate(start.aabb))
            for other in shapes.values():
                if other.name == name:
                    continue
                if budget >= max_pairs:
                    out.add("pending", "pairs_truncated", "machine.access",
                            f"取放比较超过上限 {max_pairs}，部分没有查完", "提高 max_pairs 或分区检查")
                    return
                gaps = _swept(end, other.aabb, d, axis)
                sep = max(gaps)
                distance = math.hypot(*(max(0.0, g) for g in gaps))
                if sep > tol:
                    if len(shapes) * len(rows) <= MAX_ROWS:
                        report.add("access", state, name, other.name, "E0", distance, "swept_aabb")
                    continue
                budget += 1
                where = f"machine.access[{name}|{other.name}]"
                if sep >= -tol:  # 贴着
                    behind = (other.aabb[hi] <= start.aabb[lo] + tol if d[axis] > 0
                              else other.aabb[lo] >= start.aabb[hi] - tol)
                    exempt = behind and gaps[axis] >= -tol
                    report.add("access", state, name, other.name, "E0", distance,
                               "exempt_support" if exempt else "sweep_contact")
                    if not exempt:
                        out.add("pending", "access_contact", where,
                                f"{name} 取放途中与 {other.name} 贴面接触（不是自由移动）",
                                "改取放方向，或确认允许拖着支承面移动", state, objects=[name, other.name])
                elif not other.aligned:
                    out.add("pending", "access_not_checked", where,
                            f"{other.name} 未轴向对齐且扫掠包围盒重叠，取放未检查", "工程师复核取放空间", state,
                            objects=[name, other.name])
                    report.add("access", state, name, other.name, "not_checked", None, "not_axis_aligned")
                else:
                    grade = "S1" if start.solid and other.solid else "E1"
                    common = _common(_hull(start.aabb, end), other.aabb)
                    report.add("access", state, name, other.name, grade, common, "swept_aabb")
                    out.add("error" if grade == "S1" else "pending",
                            "access_interference" if grade == "S1" else "access_unresolved", where,
                            f"{name} 取放途中与 {other.name} "
                            + (S1_TEXT if grade == "S1" else f"扫掠包络重叠：{E1_TEXT}"),
                            "改取放方向或让位", state, objects=[name, other.name], overlap=common)


# ---------------- 螺钉工具空间 ----------------
def _check_tools(instances, scenes, shape, out, report) -> int:
    """内六角扳手短臂沿螺钉轴线放入的直段（首个状态）。返回查了几个螺钉头。

    扳手尺寸见 standards.SOCKET_HEAD。包络被占只报未决：实体可能让得开，也可能靠装配顺序避开。"""
    if not scenes:
        return 0
    _, shapes, _, _ = scenes[0]
    checked, blocked = 0, []
    for inst, data in instances.items():
        for leaf in data.get("leaves") or []:
            tool, head = leaf.get("tool"), shapes.get(f"{inst}/{leaf['path']}")
            if not tool or head is None:
                continue
            _, _, s = standards.SOCKET_HEAD[tool["size"]]
            corners, reach = standards.HEX_KEY[s]
            box, k, sign = leaf["bbox"], tool["axis"], tool["sign"]
            face = box[2 * k + 1] if sign > 0 else box[2 * k]
            space = []
            for a in range(3):
                mid = (box[2 * a] + box[2 * a + 1]) / 2
                space += sorted((face, face + sign * reach)) if a == k else [mid - corners / 2, mid + corners / 2]
            key = shape(f"扳手:{head.name}", inst, "leaf", False, tuple(space), head.matrix)
            own = f"{inst}/{leaf['path'].rpartition('/')[0]}"
            checked += 1
            hits = []
            for other in shapes.values():
                if other.kind != "leaf" or other.name in (head.name, own):
                    continue
                grade, method, value = _judge(key, other, TOL)
                if grade != "E0":
                    hits.append(other.name)
                    report.add("tool_space", None, head.name, other.name, "E1", value, method)
            if hits:
                blocked.append(f"{head.name}（{tool['size']}，被 {'、'.join(sorted(hits)[:3])} 挡）")
    if blocked:
        out.add("pending", "tool_space_blocked", "machine.tool_space",
                f"{len(blocked)} 个内六角螺钉头沿轴线放不下扳手短臂（包络级，{E1_TEXT.replace('干涉', '遮挡')}）："
                + "；".join(blocked), "工程师确认装配顺序可避开，或让位、换螺钉位置")
    return checked


# ---------------- 6 作用点 ----------------
def _check_targets(layout, instances, scenes, out, report):
    for i, row in enumerate(layout.get("targets") or []):
        path, tid = f"targets[{i}]", row.get("id")
        inst, _, point = str(row.get("action", "")).partition(".")
        action = ((instances.get(inst) or {}).get("action_points") or {}).get(point)
        matrix = _matrix(action.get("matrix")) if action else None
        aim, normal = row.get("point_mm"), _direction(row.get("direction"))
        limit = row.get("tolerance_mm")
        if (matrix is None or normal is None or not isinstance(limit, (int, float)) or limit < 0
                or not isinstance(aim, (list, tuple)) or len(aim) != 3):
            out.add("error", "target_invalid", path, f"目标 {tid} 的作用点、坐标、方向或公差无效，未检查",
                    "改正 action、point_mm、direction、tolerance_mm")
            continue
        states = [row["state"]] if row.get("state") else [s for s, *_ in scenes]
        found = {s[0]: s for s in scenes}
        product = f"{row.get('product')}@{row.get('station')}"
        for state in states:
            scene = found.get(state)
            frames, fractions = (scene[2], scene[3]) if scene else ({}, {})
            moves = action.get("moves_with")
            if (inst not in frames or product not in frames
                    or (moves and f"{inst}.{moves}" not in fractions)):
                out.add("error", "target_invalid", path,
                        f"目标 {tid}：状态 {state} 下缺 {inst}、{product} 或随动运动，未检查", "补齐状态、放置和位姿")
                continue
            m = frames[inst]
            if moves:
                m = matmul(m, fractions[f"{inst}.{moves}"][1])
            m = matmul(m, matrix)
            goal = apply(frames[product], tuple(aim))
            miss = math.dist([m[k][3] for k in range(3)], goal)
            outward = tuple(_dot(frames[product][k][:3], normal) for k in range(3))
            cos = max(-1.0, min(1.0, -sum(m[k][2] * outward[k] for k in range(3))))
            angle = math.degrees(math.acos(cos))
            far = miss > limit + 1e-9
            skew = angle > row.get("tolerance_deg", ANGLE_TOL_DEG) + 1e-9
            report.rows["target", tid, state] = {
                "check": "target", "state": [state], "a": row.get("action"), "b": product, "grade": "fail" if far or skew else "pass",
                "gap_mm": round(miss, 3), "angle_deg": round(angle, 3), "method": "point_and_axis"}
            if far:
                out.add("error", "target_offset", path,
                        f"目标 {tid}：作用点偏差 {miss:.3f} mm，超过 {limit} mm", "改机构位姿或行程", state)
            if skew:
                out.add("error", "target_direction", path,
                        f"目标 {tid}：作用方向与目标法向偏离相对方向 {angle:.2f}°", "改机构朝向", state)


# ---------------- 7 工位流向 ----------------
def _check_flow(layout, scenes, out, report):
    first: dict[str, str] = {}
    for row in layout.get("placements") or []:
        first.setdefault(row["station"], f"{row['product']}@{row['station']}")
    order = [s if isinstance(s, str) else s["id"] for s in layout.get("stations") or []]
    order = [s for s in order if s in first] if order else list(first)
    if len(order) < 2:
        return
    flow = layout.get("flow")
    if not flow:
        out.add("pending", "flow_missing", "flow", "有多个工位但没有给工件流向，工位顺序未检查", "给出 flow.direction")
        return
    points = {}
    for station in order:
        for _, _, frames, _ in scenes:
            if first[station] in frames:
                points[station] = [float(frames[first[station]][k][3]) for k in range(3)]
                break
    direction = _direction(flow.get("direction"))
    try:
        result = check_process_order(
            ProcessRoute(basis="layout.flow", direction=list(direction or (0.0, 0.0, 0.0)), stations=order), points)
    except ValueError:
        out.add("error", "flow_invalid", "flow", "flow.direction 或工位名无效，工位顺序未检查", "改正流向和工位名")
        return
    for issue in result["issues"]:
        where = "→".join(issue[k] for k in ("before", "after") if k in issue) or issue.get("station")
        out.add("error", "flow_order", "flow", f"工位 {where} 没有沿流向严格递增（{issue['code']}）", "调整工位位置或顺序")
    for pair in result["pairs"]:
        report.add("flow", None, pair["before"], pair["after"],
                   "pass" if pair["advance_mm"] is not None and pair["advance_mm"] > 0 else "fail", None,
                   f"advance_mm={pair['advance_mm']}")
