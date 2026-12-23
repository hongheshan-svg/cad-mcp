"""位姿求解：接地 + 接口配对 → 每个运动状态下各机构实例和产品在 W 中的位姿。CAD 无关。

接口坐标系 P：原点在基准，Z 为外法向。配对 a–b：
    T_b = T_a · P_a · 平移(dx, dy, gap) · Rz(clock) · Rx(180°) · P_b⁻¹
W 和 absolute 也当作图上的边，因此多个定位来源与闭环用同一套残差检查。

输入：
    frames["实例.接口"] = {matrix: 相对实例装配原点的 4×4, dof: "fixed"|"planar", moves_with: 运动名|None}
    motions[实例][运动名] = {axis: 实例坐标系单位向量, travel_mm, states: {状态名: 0..1}, default: 状态名}
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..errors import SPEC_INVALID, CadError
from ..ir.assembly import AssemblySpec
from ..ir.assembly_resolve import (Mat, chain_matrix, component_frames, euler_xyz, identity, invert_rigid, matmul,
                                   motion_chain, rotate_xyz, same_frame, translate)
from ..ir.resolve import ResolvedRef
from .layout import Layout
from .model import Concept

WORLD = "W"
TOL_MM = 1e-3
TOL_DEG = 1e-4
CHECK_TOL = 1e-6


def _chain(*matrices: Mat) -> Mat:
    out = identity()
    for m in matrices:
        out = matmul(out, m)
    return out


def _frame(origin: list[float], rotate: list[float]) -> Mat:
    return matmul(translate(*origin), rotate_xyz(*rotate))


def _datum(origin: list[float], normal: list[float], x_dir: list[float]) -> Mat:
    z = [v / math.hypot(*normal) for v in normal]
    x = [v / math.hypot(*x_dir) for v in x_dir]
    y = [z[1] * x[2] - z[2] * x[1], z[2] * x[0] - z[0] * x[2], z[0] * x[1] - z[1] * x[0]]
    return [*([x[i], y[i], z[i], float(origin[i])] for i in range(3)), [0.0, 0.0, 0.0, 1.0]]


def _joint(offset: list[float] | None, gap: float, clock: float | None) -> Mat:
    """两个接口坐标系之间的相对位姿；Rz(clock)·Rx(180°) 即 rotate_xyz(180, 0, clock)。"""
    dx, dy = offset or (0.0, 0.0)
    return matmul(translate(dx, dy, gap), rotate_xyz(180.0, 0.0, clock or 0.0))


def residual(a: Mat, b: Mat) -> tuple[float, float]:
    """两个位姿之差：(原点距离 mm, 相对转角 °)。"""
    r = matmul(invert_rigid(a), b)
    sin = math.hypot(r[2][1] - r[1][2], r[0][2] - r[2][0], r[1][0] - r[0][1]) / 2
    cos = (r[0][0] + r[1][1] + r[2][2] - 1) / 2
    return math.dist([a[i][3] for i in range(3)], [b[i][3] for i in range(3)]), math.degrees(math.atan2(sin, cos))


def placement_of(pose: Mat) -> dict[str, list[float]]:
    """位姿 → 装配规格 Placement 的 offset、rotate（相对 ASM.CS_Origin、对齐组件 CS_Origin）。

    用 component_frames 回算自检，任一矩阵元素差超过 1e-6 抛 CadError。"""
    out = dict(offset=[pose[i][3] + 0.0 for i in range(3)], rotate=list(euler_xyz(pose)))
    spec = AssemblySpec.model_validate(dict(
        name="pose_check", part_no="POSE-CHECK", title="pose check",
        components=[dict(id="c", source="part:c", place=out)]))
    refs = {"c": {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0.0, 0.0, 0.0))}}
    [(_, _, back)] = list(component_frames(spec, {}, refs))
    if not same_frame(pose, back, CHECK_TOL):
        raise CadError(SPEC_INVALID, "位姿无法用 offset + rotate 精确表达（回算差超过 1e-6）",
                       details={"pose": pose, "placement": out, "back": back})
    return out


@dataclass(frozen=True)
class _Edge:
    u: str
    v: str
    kind: str  # ground | absolute | mate
    label: str
    path: str
    planar: bool = False

    @property
    def order(self) -> tuple[int, str]:
        return (("ground", "absolute", "mate").index(self.kind), self.label)


def _check_frames(out: Any, frames: dict, motions: dict, used: dict[str, str]) -> None:
    """used: 接口引用 → 引用它的路径。"""
    for ref, path in sorted(used.items()):
        inst = ref.partition(".")[0]
        row = frames.get(ref)
        if row is None:
            out.add("error", "pose_unknown_port", path, f"接口 {ref} 没有坐标系",
                    f"可用接口：{sorted(frames)}")
            continue
        m = row["matrix"]
        cols = [[m[i][j] for i in range(3)] for j in range(3)]
        det = sum(cols[0][i] * (cols[1][(i + 1) % 3] * cols[2][(i + 2) % 3]
                                - cols[1][(i + 2) % 3] * cols[2][(i + 1) % 3]) for i in range(3))
        if any(abs(sum(p * q for p, q in zip(cols[i], cols[j])) - (i == j)) > 1e-6
               for i in range(3) for j in range(3)) or det < 0 or row["dof"] not in ("fixed", "planar"):
            out.add("error", "pose_bad_frame", path, f"接口 {ref} 的坐标系不是右手刚体坐标系，或 dof 非法",
                    "修正接口定义")
        if name := row.get("moves_with"):
            rows = motions.get(inst, {})
            try:
                chain = motion_chain(rows, name) if name in rows else []
            except ValueError as exc:
                out.add("error", "pose_bad_motion", path, f"{inst} 的运动 {name}：{exc}", "修正运动定义")
                continue
            motion = rows.get(name)
            if motion is None:
                out.add("error", "pose_unknown_motion", path, f"接口 {ref} 随运动 {name}，但 {inst} 没有该运动",
                        "补充运动定义")
            else:
                for link in (rows[n] for n in chain):
                    if (abs(math.hypot(*link["axis"]) - 1) > 1e-6
                            or not all(map(math.isfinite, [link["angle_deg"], *link["center"]]
                                           if link.get("kind") == "rotary" else [link["travel_mm"]]))
                            or link["default"] not in link["states"]
                            or any(not 0 <= v <= 1 for v in link["states"].values())):
                        out.add("error", "pose_bad_motion", path,
                                f"{inst} 的运动 {name}：axis 须为单位向量，states 取 0..1 且包含 default", "修正运动定义")
                        break


def solve(layout: Layout, concept: Concept, frames: dict[str, dict], motions: dict[str, dict]) -> dict[str, Any]:
    """返回 {poses: {状态: {实例 | "产品@工位": 4×4}}, findings, tree}。

    某状态有任何 error 时 poses 里没有该状态；结构性错误（引用、自由度、不可达）使全部状态都没有。"""
    from .check import Findings  # 延迟导入：check 接入本模块后避免循环

    out = Findings()
    instances = sorted(i.id for i in concept.instances)
    known = set(instances)
    interfaces = {frozenset((p.a, p.b)) for p in concept.interfaces}

    def instance_ok(name: str, path: str) -> bool:
        if name not in known:
            out.add("error", "pose_unknown_instance", path, f"实例 {name} 不在方案里", f"可用实例：{instances}")
        return name in known

    used: dict[str, str] = {}
    edges: list[_Edge] = []
    ground = layout.ground
    if instance_ok(ground.port.partition(".")[0], "layout.ground.port"):
        used[ground.port] = "layout.ground.port"
        edges.append(_Edge(WORLD, ground.port.partition(".")[0], "ground", f"ground:{ground.port}", "layout.ground"))
    absolutes = {a.instance: a for a in layout.absolute}
    for i, row in enumerate(layout.absolute):
        path = f"layout.absolute[{i}]"
        if instance_ok(row.instance, path + ".instance"):
            edges.append(_Edge(WORLD, row.instance, "absolute", f"absolute:{row.instance}", path))
            out.add("warning", "pose_absolute", path, f"{row.instance} 用绝对位姿定位：{row.basis}",
                    "优先改成接口配对；保留则由工程师确认")

    def dofs(planar: bool, offset: list | None, clock: float | None, path: str, what: str) -> bool:
        if planar:
            missing = (["dx", "dy"] if offset is None else []) + (["clock"] if clock is None else [])
            if missing:
                out.add("error", "pose_underconstrained", path, f"{what} 缺自由度：{'、'.join(missing)}",
                        "给出 offset_mm 和 clock_deg 及依据（为零也要写）")
            return not missing
        if any(offset or ()) or clock:
            out.add("error", "pose_overconstrained", path,
                    f"{what} 两端都是 fixed，却给了非零 offset_mm={offset} clock_deg={clock}",
                    "去掉 offset_mm、clock_deg，或修改接口定义")
            return False
        return True

    mates: dict[str, Any] = {}
    mated: set[frozenset] = set()
    for i, mate in enumerate(layout.mates):
        path = f"layout.mates[{i}]"
        ends = (mate.a, mate.b)
        a, b = (e.partition(".")[0] for e in ends)
        label = f"{mate.a}~{mate.b}"
        if not all([instance_ok(a, path + ".a"), instance_ok(b, path + ".b")]):
            continue
        used.update({mate.a: path + ".a", mate.b: path + ".b"})
        if a == b:
            out.add("error", "pose_mate_self", path, f"{label} 两端是同一实例", "配对到另一实例")
            continue
        if frozenset(ends) not in interfaces:
            out.add("error", "pose_mate_not_interface", path, f"{label} 不是方案里的接口配对",
                    "改成 concept.interfaces 里的一条，或先在方案里补上")
            continue
        mated.add(frozenset(ends))
        if not all(e in frames for e in ends):
            continue
        planar = any(frames[e]["dof"] == "planar" for e in ends)
        if dofs(planar, mate.offset_mm, mate.clock_deg, path, label):
            mates[label] = mate
            edges.append(_Edge(a, b, "mate", label, path, planar))
    for i, pair in enumerate(concept.interfaces):
        if frozenset((pair.a, pair.b)) not in mated:
            out.add("warning", "pose_interface_unmated", f"concept.interfaces[{i}]",
                    f"接口配对 {pair.a}~{pair.b} 没有对应的 mate，其位置关系未核对", "在 layout.mates 里补上")

    placed = []
    datums = {(p.id, d.id): _datum(d.origin_mm, d.normal, d.x_dir) for p in layout.products for d in p.datums}
    for i, row in enumerate(layout.placements):
        path = f"layout.placements[{i}]"
        if not instance_ok(row.on.partition(".")[0], path + ".on"):
            continue
        used[row.on] = path + ".on"
        if row.on in frames and dofs(frames[row.on]["dof"] == "planar", row.offset_mm, row.clock_deg, path,
                                     f"{row.product}@{row.station} 放在 {row.on}"):
            placed.append(row)
    placed.sort(key=lambda p: (p.product, p.station))

    for i, state in enumerate(layout.states):
        for name in state.set:
            instance_ok(name, f"layout.states[{i}].set")
    for i, row in enumerate(layout.targets):
        instance_ok(row.action.partition(".")[0], f"layout.targets[{i}].action")
    for i, row in enumerate(layout.keepouts):
        if row.frame != WORLD and "@" not in row.frame:
            instance_ok(row.frame, f"layout.keepouts[{i}].frame")
    _check_frames(out, frames, motions, used)
    broken = any(f["level"] == "error" for f in out)

    adjacency: dict[str, list[_Edge]] = {}
    for edge in edges:
        adjacency.setdefault(edge.u, []).append(edge)
        adjacency.setdefault(edge.v, []).append(edge)

    def port(ref: str, chosen: dict[str, str]) -> Mat:
        row = frames[ref]
        matrix = [list(map(float, r)) for r in row["matrix"]]
        if not (name := row.get("moves_with")):
            return matrix
        inst = ref.partition(".")[0]
        wanted = chosen.get(inst)

        def fraction(link: str) -> float:
            motion = motions[inst][link]
            return motion["states"][wanted if wanted in motion["states"] else motion["default"]]
        return matmul(chain_matrix(motions[inst], name, fraction), matrix)

    # 引用都对不上时不做图搜索；仅自由度不足时继续，以便一次报出不可达和闭环问题
    blockers = {"pose_unknown_port", "pose_bad_frame", "pose_unknown_motion", "pose_bad_motion"}
    searchable = not any(f["code"] in blockers for f in out)
    poses: dict[str, dict[str, Mat]] = {}
    tree: list[dict[str, str]] = []
    per_state: dict[tuple[str, str, str], tuple[dict, list[str]]] = {}
    unreachable: set[str] = set()
    for state in layout.state_ids() if searchable else []:
        chosen = next((s.set for s in layout.states if s.id == state), {})
        found = Findings()
        for inst, name in sorted(chosen.items()):
            if inst in known and not any(name in m["states"] for m in motions.get(inst, {}).values()):
                found.add("error", "pose_unknown_state", "layout.states", f"{inst} 没有运动状态 {name!r}",
                          f"可用状态：{sorted({s for m in motions.get(inst, {}).values() for s in m['states']})}")

        def relative(edge: _Edge) -> tuple[Mat, Mat]:
            """(R, probe)：T_v = T_u·R；残差在 v 端的 probe 坐标系上量。"""
            if edge.kind == "ground":
                p = port(ground.port, chosen)
                return _chain(_frame(ground.origin_mm, ground.rotate_deg), _joint(None, 0.0, None),
                              invert_rigid(p)), p
            if edge.kind == "absolute":
                row = absolutes[edge.v]
                return _frame(row.origin_mm, row.rotate_deg), identity()
            mate = mates[edge.label]
            pb = port(mate.b, chosen)
            return _chain(port(mate.a, chosen), _joint(mate.offset_mm, mate.gap_mm, mate.clock_deg),
                          invert_rigid(pb)), pb

        world = {WORLD: identity()}
        parent: dict[str, tuple[str, _Edge]] = {}
        seen: set[_Edge] = set()
        queue = deque([WORLD])

        def ancestors(node: str) -> list[str]:
            chain = [node]
            while node in parent:
                node = parent[node][0]
                chain.append(node)
            return chain

        while queue:
            node = queue.popleft()
            for edge in sorted(adjacency.get(node, []), key=lambda e: e.order):
                if edge in seen:
                    continue
                seen.add(edge)
                other = edge.v if node == edge.u else edge.u
                r, probe = relative(edge)
                if other not in world:
                    world[other] = matmul(world[node], r if node == edge.u else invert_rigid(r))
                    parent[other] = (node, edge)
                    queue.append(other)
                    continue
                dist, angle = residual(_chain(world[edge.u], r, probe), matmul(world[edge.v], probe))
                up, down = ancestors(edge.u), ancestors(edge.v)
                common = next(n for n in up if n in down)
                loop = [parent[n][1] for n in up[:up.index(common)]] + \
                       [parent[n][1] for n in down[:down.index(common)]][::-1] + [edge]
                text = f"环路 {' → '.join(e.label for e in loop)}，残差 {dist:.6g} mm、{angle:.6g}°"
                if dist > TOL_MM or angle > TOL_DEG:
                    blame = next((e for e in loop if e.kind == "absolute"),
                                 edge if edge.planar else next((e for e in loop if e.planar), edge))
                    found.add("error", "pose_loop_inconsistent", edge.path, "闭环不一致：" + text,
                              f"建议改 {blame.label}（{blame.path}）的位置参数，或删掉这条定位")
                else:
                    found.add("warning", "pose_redundant", edge.path, "冗余定位（结果一致）：" + text,
                              "确认是否需要这条冗余约束")

        if not tree:
            tree = [dict(child=child, parent=up, kind=e.kind, via=e.label) for child, (up, e) in parent.items()]
        unreachable |= known - set(world)
        for row in found:
            per_state.setdefault((row["level"], row["code"], row["message"].split("，残差")[0]),
                                 (row, []))[1].append(state)
        if broken or any(f["level"] == "error" for f in found) or known - set(world):
            continue
        result = {name: world[name] for name in instances}
        for row in placed:
            result[f"{row.product}@{row.station}"] = _chain(
                world[row.on.partition(".")[0]], port(row.on, chosen), _joint(row.offset_mm, 0.0, row.clock_deg),
                invert_rigid(datums[row.product, row.datum]))
        poses[state] = result

    for name in sorted(unreachable):
        out.add("error", "pose_unanchored", "layout.mates", f"实例 {name} 没有到 W 的定位路径",
                "补 mate（缺自由度的配对不算路径），或用 absolute 并说明依据")
    for row, states in per_state.values():
        if layout.states:
            row["message"] += f"（状态：{'、'.join(states)}）"
        out.append(row)
    if tree:
        tree += [dict(child=f"{p.product}@{p.station}", parent=p.on.partition(".")[0], kind="placement", via=p.on)
                 for p in placed]
    return dict(poses=poses, findings=list(out), tree=tree)
