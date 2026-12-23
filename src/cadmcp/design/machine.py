"""整机总装接入主流程：布置对象 → 位姿 → 螺纹连接、安装孔、整机包络检查 → 总装规格。CAD 无关。"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from itertools import product as cartesian
from typing import Any

from .. import standards
from ..errors import CadError
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from ..ir.assembly_resolve import apply, chain_matrix, identity, invert_rigid, matmul, motion_chain, motion_matrix, world_box
from ..ir.resolve import Box, resolve_part
from ..library import Library
from ..registry import modules
from .layout import Layout, State
from .machine_check import TOL, check_machine
from .model import Concept, Stations
from .posegraph import placement_of, solve
from .surfaces import resolve

HOLE_TOL = 0.01  # 孔轴、螺纹轴同轴容差 mm
BBOX_TOL = 0.01
_THROUGH = {"clearance", "counterbore", "countersink"}
_THREAD = re.compile(r"M\d+(?:\.\d+)?(?:[×x]\d+(?:\.\d+)?)?")
THREAD_TEXT = ("已声明的螺纹连接且对端有够深的同规格螺纹孔，包络重叠属预期；"
               "旋合强度本检查未核对，须见模板校核或按自定义件单独复核")


# ---------------- 几何小工具 ----------------
def _moved(ref_inst: str, moves: str | None, motions: Mapping, settings: Mapping) -> list:
    """随动件在当前状态下相对比例 0 处的位移（串联运动逐级合成）。"""
    if not moves:
        return identity()
    rows = motions[ref_inst]
    return chain_matrix(rows, moves, lambda name: _fraction(rows[name], settings.get(ref_inst)))


def port_world(pose: Mapping, frames: Mapping, motions: Mapping, settings: Mapping, ref: str) -> list:
    """接口坐标系在世界系中的位姿。"""
    inst, frame = ref.partition(".")[0], frames[ref]
    return matmul(pose[inst], matmul(_moved(inst, frame.get("moves_with"), motions, settings), frame["matrix"]))


def _perpendicular(point, origin, axis) -> list[float]:
    d = [p - o for p, o in zip(point, origin)]
    along = sum(a * b for a, b in zip(d, axis))
    return [a - along * b for a, b in zip(d, axis)]


def _holes_world(pose, frames, motions, settings, ref) -> list[dict]:
    inst, frame = ref.partition(".")[0], frames[ref]
    m = matmul(pose[inst], _moved(inst, frame.get("moves_with"), motions, settings))
    return [dict(h, at=apply(m, tuple(h["axis_origin"]))) for h in frame.get("holes") or []]


def suggest_holes(pose: Mapping, frames: Mapping, motions: Mapping, settings: Mapping,
                  interfaces: Iterable[tuple[str, str]], target: str) -> list[dict[str, Any]]:
    """由位姿和配对机构接口上的过孔/沉孔，算出 target 接口所在底板应开的螺纹孔组。

    坐标在 target 接口坐标系里（底板上面：原点板中心）。同一机构同一规格的孔恰好成 1×1、1×2、2×2
    阵列时合成一组，否则逐孔给出。返回值可直接作为 module/base-plate 的 holes 输入值。"""
    local = invert_rigid(port_world(pose, frames, motions, settings, target))
    groups: list[dict[str, Any]] = []
    for a, b in interfaces:
        if target not in (a, b):
            continue
        other = b if a == target else a
        if other not in frames or other.partition(".")[0] not in pose:
            continue
        by_screw: dict[str, set] = {}
        for hole in _holes_world(pose, frames, motions, settings, other):
            if hole["kind"] not in _THROUGH:
                continue
            x, y, _ = apply(local, hole["at"])
            by_screw.setdefault(hole["screw"], set()).add((round(x, 3) + 0.0, round(y, 3) + 0.0))
        for screw, points in sorted(by_screw.items()):
            xs, ys = sorted({x for x, _ in points}), sorted({y for _, y in points})
            if len(xs) <= 2 and len(ys) <= 2 and set(cartesian(xs, ys)) == points:
                boxes = [(xs, ys)]
            else:
                boxes = [([x], [y]) for x, y in sorted(points)]
            for gx, gy in boxes:
                groups.append(dict(center_x=round((gx[0] + gx[-1]) / 2, 3) + 0.0,
                                   center_y=round((gy[0] + gy[-1]) / 2, 3) + 0.0,
                                   pitch_x=round(gx[-1] - gx[0], 3) + 0.0, pitch_y=round(gy[-1] - gy[0], 3) + 0.0,
                                   screw=screw))
    return groups


# ---------------- 布置对象本身 ----------------
def _sourced(node: Any, path: str):
    """遍历布置对象里带来源的条目。"""
    if isinstance(node, dict):
        if "origin" in node and "basis" in node:
            yield path, node
        for key, value in node.items():
            yield from _sourced(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _sourced(value, f"{path}[{i}]")


def _layout_rows(out, layout: Layout, stations: Stations | None, inputs: Mapping) -> dict[str, dict]:
    """来源、工位和产品事实。返回 {产品 id: {bbox, solid_is_box}}。"""
    anchors = {f"{f['id']}#{key}" for f in inputs["files"] for key in f["anchors"]}
    for path, row in _sourced(layout.model_dump(mode="json"), "layout"):
        if row.get("anchor") is not None and row["anchor"] not in anchors:
            out.add("error", "anchor_missing", path + ".anchor", f"输入里没有锚点 {row['anchor']}",
                    "用 cad_project_get(project, part='inputs') 查可用锚点")
        if row["origin"] == "assumed":
            out.add("warning", "assumed_value", path, f"假定：{row['basis']}", "工程师确认，或换成客户给定/计算值")
    known = {s.id for s in stations.stations} if stations else set()
    for name in ("placements", "targets", "access"):
        for i, row in enumerate(getattr(layout, name)):
            if row.station not in known:
                out.add("error", "unknown_station", f"layout.{name}[{i}].station", f"工位 {row.station} 不存在",
                        f"可用工位：{sorted(known)}")
    files = {f["id"]: f for f in inputs["files"]}
    products: dict[str, dict] = {}
    for i, row in enumerate(layout.products):
        path = f"layout.products[{i}]"
        source = files.get(row.file)
        if source is None or source["format"] not in ("step", "stp"):
            out.add("error", "product_file", path + ".file", f"{row.file} 不是输入里的 STEP 文件", "改成产品 STEP 的文件号")
            continue
        facts = source["facts"]
        if "bbox_min_mm" not in facts:
            out.add("error", "product_bbox_unread", path + ".file",
                    f"{row.file} 没有读出包络角点（缺 OCP 或读取结果是旧版本）",
                    "安装 cadmcp[step] 后用原文件重新调用 cad_project_begin")
            continue
        box = [v for pair in zip(facts["bbox_min_mm"], facts["bbox_max_mm"]) for v in pair]
        if row.bbox_mm is not None and any(abs(a - b) > BBOX_TOL for a, b in zip(row.bbox_mm, box)):
            out.add("error", "product_bbox_mismatch", path + ".bbox_mm",
                    f"填的包络 {row.bbox_mm} 与 {row.file} 读出的 {box} 不符", "删掉 bbox_mm 或改成读出的值")
        products[row.id] = dict(bbox=box, solid_is_box=False)
    return products


# ---------------- 机构几何 ----------------
def _geometry(out, concept: Concept, expansions: Mapping, library: Library) -> dict[str, dict]:
    rows = {}
    for i, item in enumerate(concept.instances):
        expanded = expansions[item.id]
        assembly = expanded["assembly"]
        loose = assembly is None
        if loose:  # 只有零件：各零件在实例原点
            assembly = dict(name=f"{item.id}_Loose", part_no=f"{item.id}-LOOSE", title="零件",
                            components=[dict(id=p["name"], source=f"part:{p['name']}") for p in expanded["parts"]])
        if item.template == "custom" and "leaves" not in expanded:
            try:
                geometry = modules.assembly_geometry(library, expanded["parts"], assembly, expanded["ports"])
            except CadError as exc:
                out.add("error", "geometry_failed", f"concept.instances[{i}]", exc.message, "改正接口引用的基准或装配")
                geometry = dict(frames={}, leaves=[], motions={}, action_points={})
        else:
            geometry = {k: expanded.get(k) or ({} if k != "leaves" else [])
                        for k in ("frames", "leaves", "motions", "action_points")}
        frames = {name: dict(frame) for name, frame in geometry["frames"].items()}
        sources = {c["id"]: c["source"] for c in assembly["components"]}
        components = {}
        for port in expanded["ports"]:
            component, _, datum = port["ref"].partition(".")
            components[port["name"]] = component
            source = sources.get(component, "")
            # 气缸杆端：螺纹规格取库件登记值
            if port.get("moves_with") and datum == "CS_RodEnd" and source.startswith("lib:") and port["name"] in frames:
                if found := _THREAD.search(str(library.get(source[4:]).properties.get("活塞杆", ""))):
                    frames[port["name"]].setdefault("thread", found[0])
        geometry = dict(geometry, leaves=_socket_heads(geometry["leaves"], expanded["parts"], sources))
        rows[item.id] = dict(geometry, frames=frames, components=components, sources=sources,
                             assembly=None if loose else expanded["assembly"], parts=expanded["parts"])
    return rows


def _socket_heads(leaves: list, parts: list, sources: Mapping) -> list:
    """给内六角圆柱头螺钉的头部叶子标上 tool={axis, side, size}（组件坐标：拧入扳手的外向轴、头部外端坐标、规格）。

    只认外形与 ISO 4762 头径、头高一致的叶子；螺母和其他头型不标。"""
    specs = {p["name"]: p for p in parts}
    out = []
    for leaf in leaves:
        found = re.fullmatch(r"(.+?)/(.+)\[(\d+)\]", leaf["path"])
        kind, _, name = sources.get(found[1], "").partition(":") if found else ("", "", "")
        if kind == "part" and name in specs:
            holes = resolve_part(PartSpec.model_validate(specs[name])).holes
            hole = next((h for h in holes if h.name == found[2]), None)
            if hole is not None:
                one = hole.instances[int(found[3]) - 1]
                k = max(range(3), key=lambda a: abs(one.normal[a]))
                box = leaf["bbox"]
                size = [box[2 * a + 1] - box[2 * a] for a in range(3)]
                wide = [size[a] for a in range(3) if a != k]
                screw = next((s for s, (dk, height, _) in standards.SOCKET_HEAD.items()
                              if abs(size[k] - height) < 0.01 and all(abs(w - dk) < 0.01 for w in wide)), None)
                if screw:
                    along = ((box[2 * k] + box[2 * k + 1]) / 2 - one.xyz[k]) * one.normal[k]
                    sign = one.normal[k] * (-1 if along <= -hole.depth + 1e-6 else 1)  # 头在通孔另一端时朝外是反向
                    leaf = dict(leaf, tool=dict(axis=k, sign=1 if sign > 0 else -1, size=screw))
        out.append(leaf)
    return out


def interface_summary(concept: Concept, expansions: Mapping, library: Library | None = None) -> dict[str, dict]:
    """各机构的接口坐标系和作用点（实例装配坐标，精简），供调整布置用。"""
    from .check import Findings

    def brief(row: Mapping) -> dict:
        m = row["matrix"]
        return dict(origin_mm=[round(m[i][3], 3) + 0.0 for i in range(3)],
                    z=[round(m[i][2], 3) + 0.0 for i in range(3)], x=[round(m[i][0], 3) + 0.0 for i in range(3)],
                    **{k: row[k] for k in ("dof", "moves_with", "thread") if row.get(k)})

    chosen = concept.model_copy(update={"instances": [i for i in concept.instances if i.id in expansions]})
    geometry = _geometry(Findings(), chosen, expansions, library or Library.default())
    return {inst: dict(interfaces={n: brief(f) for n, f in row["frames"].items()},
                       action_points={n: brief(f) for n, f in row["action_points"].items()},
                       **({"motions": {n: {k: m[k] for k in ("kind", "axis", "center", "angle_deg", "travel_mm", "states", "default",
                                                              "rides_on")
                                           if k in m}
                                       for n, m in row["motions"].items()}} if row["motions"] else {}))
            for inst, row in geometry.items()}


# ---------------- 运动状态与行程 ----------------
def _fraction(motion: Mapping, wanted: str | None) -> float:
    return motion["states"][wanted if wanted in motion["states"] else motion["default"]]


def _uncovered(out, motions: Mapping, settings: Mapping, states: list[str]) -> None:
    """每个机构的每个运动状态都须出现在某个布置状态里（布置状态没指定的按默认状态算）。

    按位置判断：两个状态名在同一行程比例上时，出现任一个即覆盖了这个位置。"""
    for inst, rows in motions.items():
        for name, motion in rows.items():
            seen = [_fraction(motion, settings.get(s, {}).get(inst)) for s in states]
            if missing := sorted(k for k, v in motion["states"].items() if all(abs(v - x) > 1e-9 for x in seen)):
                out.add("error", "motion_state_uncovered", "layout.states",
                        f"{inst} 的运动 {name} 状态 {missing} 没有出现在任何布置状态里",
                        "在 layout.states 里给出用到这些状态的组合", blocks=["layout"])


def _strokes(motions: Mapping, settings: Mapping, states: list[str]) -> tuple[dict, list, list]:
    """每个运动各走一遍全行程（比例 0 → 1），其余运动停在各布置状态。

    返回 (扩充了端点状态名的 motions, 端点状态 State, [(基础状态, 低端状态 id, 高端状态 id)])。"""
    widened = {inst: {n: dict(m, states=dict(m["states"])) for n, m in rows.items()}
               for inst, rows in motions.items()}
    added, pairs, done = [], [], set()
    for inst, rows in motions.items():
        for name in rows:
            for base in states:
                chosen = settings.get(base, {})
                others = tuple((i, n, _fraction(m, chosen.get(i))) for i, group in motions.items()
                               for n, m in group.items() if (i, n) != (inst, name))
                if (inst, name, others) in done:
                    continue
                done.add((inst, name, others))
                ends = []
                for end in (0, 1):
                    token = f"__{len(pairs)}_{end}"
                    for n, m in rows.items():
                        widened[inst][n]["states"][token] = float(end) if n == name else _fraction(m, chosen.get(inst))
                    ident = f"{base}:{inst}.{name}={end}"
                    added.append(State.model_construct(id=ident, set={**chosen, inst: token}))
                    ends.append(ident)
                pairs.append((base, *ends))
    return widened, added, pairs


_GEOMETRIC = frozenset({
    "envelope_unresolved", "solid_interference", "sweep_interference", "sweep_unresolved", "sweep_not_checked",
    "keepout_intrusion", "keepout_unresolved", "access_interference", "access_unresolved", "access_contact",
    "access_not_checked", "threaded_joint", "pairs_truncated", "listing_truncated"})


def _check_strokes(out, report: list, data: dict, pairs: list, poses: Mapping, instances: Mapping,
                   products: Mapping, expected: Mapping) -> None:
    """端点和整段扫掠的复查；只补充状态表组合里没有报过、或重叠更大的结论。"""
    seen: dict[tuple, list] = {(f["code"], f["path"]): f.get("overlap_mm") for f in out}
    listed = {(r["check"], r["a"], r["b"], r["grade"]) for r in report}
    for base, low, high in pairs:
        if low not in poses or high not in poses:
            continue
        keepouts = [dict(k, states=[]) for k in data["keepouts"] if not k["states"] or base in k["states"]]
        run = dict(data, states=[s for s in data["states"] if s["id"] in (low, high)], targets=[], flow=None,
                   keepouts=keepouts)
        findings, rows = check_machine(run, {s: poses[s] for s in (low, high)}, instances, products,
                                       expected=expected)
        for row in findings:
            if row["code"] not in _GEOMETRIC:
                continue
            if row["path"].startswith(("keepouts", "access")):
                row["path"] = "layout." + row["path"]
            key, overlap = (row["code"], row["path"]), row.get("overlap_mm")
            if key in seen and (overlap is None or (seen[key] is not None
                                                    and all(a <= b + 0.05 for a, b in zip(overlap, seen[key])))):
                continue
            seen[key] = overlap
            out.append(row)
        for row in rows[1:]:
            key = (row["check"], row["a"], row["b"], row["grade"])
            if row["check"] != "tool_space" and row["grade"] not in ("E0", "not_checked") and key not in listed:
                listed.add(key)
                report.append(row)


def _arc_boxes(motion: Mapping, pose: list, leaf: Mapping) -> list[list[float]]:
    """回转件整段行程的世界包围盒序列：每步不超过 5°，再按弦高外扩，保证包住圆弧。"""
    steps = max(1, math.ceil(abs(motion["angle_deg"]) / 5))
    box = leaf["bbox"]
    radius = max(math.hypot(*_perpendicular(apply(leaf["matrix"], c), motion["center"], motion["axis"]))
                 for c in cartesian(box[0:2], box[2:4], box[4:6]))
    sag = radius * (1 - math.cos(math.radians(abs(motion["angle_deg"]) / steps / 2)))
    out = []
    for i in range(steps + 1):
        b = world_box(matmul(matmul(pose, motion_matrix(motion, i / steps)), leaf["matrix"]), Box(*box))
        out.append([b.xmin - sag, b.xmax + sag, b.ymin - sag, b.ymax + sag, b.zmin - sag, b.zmax + sag])
    return out


def _check_concurrent(out, report: list, concurrent: set, pairs: list, poses: Mapping, settings: Mapping,
                      motions: Mapping, instances: Mapping) -> None:
    """可能同时动作的两个机构：各自整段行程扫过的包络不重叠，任何时序都碰不到；重叠则时序未决。"""
    swept: dict[tuple[str, str], dict[str, list]] = {}  # (实例, 运动) → {实体: 扫过的包围盒}
    keys = [(inst, name) for inst, rows in motions.items() for name in rows]
    for _, low, high in pairs:
        if low not in poses or high not in poses:
            continue
        inst, _, name = low.rpartition(":")[2].partition("=")[0].partition(".")
        for owner, data in instances.items():
            for leaf in data["leaves"]:
                boxes, placed = [], []
                for state in (low, high):
                    m = matmul(matmul(poses[state][owner], _moved(owner, leaf.get("moves_with"), motions,
                                                                  settings[state])), leaf["matrix"])
                    b = world_box(m, Box(*leaf["bbox"]))
                    boxes.append((b.xmin, b.xmax, b.ymin, b.ymax, b.zmin, b.zmax))
                    placed.append(m)
                moved_by = leaf.get("moves_with")
                chain = motion_chain(motions[owner], moved_by) if owner == inst and moved_by else []
                turning = name in chain and motions[inst][name].get("kind") == "rotary"
                if turning:  # 整圈分度时两端位姿相同，须按圆弧取包络；串联时上级先合进位姿、下级先合进叶子
                    rows, here = motions[inst], settings[low]
                    above, below = identity(), identity()
                    for n, link in enumerate(chain):
                        if link == name:
                            continue
                        m = motion_matrix(rows[link], _fraction(rows[link], here.get(inst)))
                        if n < chain.index(name):
                            above = matmul(above, m)
                        else:
                            below = matmul(below, m)
                    boxes = _arc_boxes(rows[name], matmul(poses[low][owner], above),
                                       dict(leaf, matrix=matmul(below, leaf["matrix"])))
                elif max(abs(x - y) for u, v in zip(*placed) for x, y in zip(u, v)) <= 1e-6:
                    continue
                if old := swept.get((inst, name), {}).get(f"{owner}/{leaf['path']}"):
                    boxes.append(old)
                swept.setdefault((inst, name), {})[f"{owner}/{leaf['path']}"] = [
                    (min if n % 2 == 0 else max)(box[n] for box in boxes) for n in range(6)]
    found = []
    for i, one in enumerate(keys):
        for other in keys[i + 1:]:
            if frozenset((one[0], other[0])) not in concurrent:
                continue
            a, b = swept.get(one, {}), swept.get(other, {})
            hit = next((f"{x} 与 {y}" for x, u in a.items() for y, v in b.items()
                        if all(min(u[n + 1], v[n + 1]) - max(u[n], v[n]) > TOL for n in (0, 2, 4))), None)
            if not a or not b:
                hit = "有一方的行程位姿没有解出"
            label = [".".join(one), ".".join(other)]
            report.append(dict(check="concurrent_motion", state=[], a=label[0], b=label[1],
                               grade="E1" if hit else "E0", method="swept_aabb"))
            if hit:
                found.append(f"{label[0]} 与 {label[1]}（{hit}）")
    if found:
        out.add("pending", "motion_overlap", "machine.motion",
                "可能同时动作的机构扫掠包络重叠，时序互斥未决：" + "；".join(found),
                "工程师按时序图确认错开，或改布置、改工序划分使动作串行")


# ---------------- 螺纹啮合 ----------------
def _spec_of(thread: str) -> str:
    try:
        return standards.tapped_size(thread)[2].upper()
    except (CadError, KeyError, ValueError):
        return thread.upper().replace("X", "×")


def _tapped(row: Mapping, component: str) -> list | None:
    """对端组件零件规格里的螺纹孔；组件不是零件规格时返回 None。"""
    kind, _, name = row["sources"].get(component, "").partition(":")
    raw = next((p for p in row["parts"] if p["name"] == name), None) if kind == "part" else None
    if raw is None:
        return None
    return [h for h in resolve_part(PartSpec.model_validate(raw)).holes if h.type == "tapped"]


def _engagement(holes: list | None, spec: str, matrix: list, origin: list, axis: list,
                reach: float) -> tuple[str, str] | None:
    """杆（伸出杆肩 reach mm，沿 axis）旋进对端的螺纹孔；够格返回 None，否则 (code, 说明)。"""
    need = f"需 {spec} 螺纹孔，孔深和螺纹深不小于 {reach:.1f} mm"
    if holes is None:
        return "thread_hole_missing", f"对端组件不是零件规格，取不到螺纹孔；{need}"
    same = [h for h in holes if _spec_of(h.size_label) == spec]
    if not same:
        have = sorted({h.size_label for h in holes})
        return "thread_hole_missing", f"对端没有 {spec} 螺纹孔（现有螺纹孔 {have or '无'}）；{need}"
    found, nearest = [], math.inf
    for hole in same:
        for inst in hole.instances:
            mouth = apply(matrix, inst.xyz)
            normal = [sum(matrix[i][k] * inst.normal[k] for k in range(3)) for i in range(3)]
            off = math.hypot(*_perpendicular(mouth, origin, axis))
            nearest = min(nearest, off)
            if off <= HOLE_TOL and sum(n * a for n, a in zip(normal, axis)) < -1 + 1e-9:
                entry = reach - sum((p - o) * a for p, o, a in zip(mouth, origin, axis))
                found.append((max(entry - hole.thread_depth, entry - hole.depth, 0.0), entry, hole))
    if not found:
        return "thread_hole_missing", (f"{spec} 螺纹孔与杆轴线不重合或旋入方向相反"
                                       f"（最近的孔偏 {nearest:.3f} mm）；{need}")
    short, entry, hole = min(found, key=lambda x: x[0])
    if entry <= HOLE_TOL:
        return "thread_not_engaged", f"杆没有进入螺纹孔，距孔口还差 {-entry:.1f} mm"
    if short <= HOLE_TOL:
        return None
    return "thread_hole_shallow", (
        f"杆进入 {entry:.1f} mm：螺纹深 {hole.thread_depth:g}（差 {max(entry - hole.thread_depth, 0):.1f} mm），"
        f"孔深 {hole.depth:g}（差 {max(entry - hole.depth, 0):.1f} mm）")


# ---------------- 连接 ----------------
def _threads(out, concept, geometry, frames, motions, poses, settings) -> tuple[dict, set[int]]:
    """声明的螺纹连接 → {(实体名, 实体名): 说明}；第二项为按螺纹连接处理的接口序号（不再查安装孔）。"""
    expected, threaded = {}, set()
    for i, pair in enumerate(concept.interfaces):
        ends = [pair.a, pair.b]
        if not all(e in frames for e in ends):
            continue
        names = [frames[e].get("thread") for e in ends]
        if not any(names):
            continue
        path = f"concept.interfaces[{i}]"
        if not all(names):
            end = ends[0] if names[0] else ends[1]
            out.add("pending", "thread_one_sided", path,
                    f"只有 {end} 声明了螺纹规格，{pair.a}~{pair.b} 的连接未核对",
                    "另一端接口声明同一 thread；不是螺纹连接则说明固定方式")
            continue
        threaded.add(i)
        a, b = (n.upper().replace("X", "×") for n in names)
        if a != b:
            out.add("error", "thread_mismatch", path, f"螺纹规格不符：{pair.a} 为 {a}，{pair.b} 为 {b}", "改成同一规格")
            continue
        moving = [e for e in ends if frames[e].get("moves_with")]
        if len(moving) != 1:
            out.add("pending", "thread_unchecked", path,
                    f"{pair.a}~{pair.b} 声明了螺纹连接，但分不出哪一端是旋入的杆（两端都随动或都不动），未核对",
                    "工程师核对螺纹孔、旋合长度")
            continue
        rod, other = moving[0], ends[1] if moving[0] == ends[0] else ends[0]
        inst, port = rod.split(".")
        partner, partner_port = other.split(".")
        component = geometry[partner]["components"][partner_port]
        leaves = [x for x in geometry[partner]["leaves"] if x["path"] == component]
        rod_path = f"{geometry[inst]['components'][port]}#{frames[rod]['moves_with']}"
        rods = [x for x in geometry[inst]["leaves"] if x["path"] == rod_path]
        holes = _tapped(geometry[partner], component)
        failures: dict[tuple[str, str], list[str]] = {}
        problem = None if leaves and rods and poses else "没有位姿，或杆、对端组件没有包络"
        for state, pose in poses.items():
            here = settings.get(state, {})
            r, o = (port_world(pose, frames, motions, here, e) for e in (rod, other))
            origin, axis = [r[k][3] for k in range(3)], [r[k][2] for k in range(3)]
            off = math.hypot(*_perpendicular([o[k][3] for k in range(3)], origin, axis))
            if off > HOLE_TOL or sum(axis[k] * o[k][2] for k in range(3)) > -1 + 1e-9:
                problem = f"状态 {state} 下两端不同轴（偏移 {off:.3f} mm）或朝向不相对"
                break

            def placed(owner, leaf):
                m = matmul(matmul(pose[owner], _moved(owner, leaf.get("moves_with"), motions, here)), leaf["matrix"])
                box = leaf["bbox"]
                return m, [sum((p - q) * n for p, q, n in zip(apply(m, corner), origin, axis))
                           for corner in cartesian(box[0:2], box[2:4], box[4:6])]

            reach = max((v for leaf in rods for v in placed(inst, leaf)[1]), default=0.0)
            for leaf in leaves:
                m, along = placed(partner, leaf)
                if min(along) < -HOLE_TOL:
                    problem = f"状态 {state} 下 {partner}/{component} 越过杆肩 {-min(along):.3f} mm，超出螺纹段"
                elif rods and (failed := _engagement(holes, _spec_of(a), m, origin, axis, reach)):
                    failures.setdefault(failed, []).append(state)
        if not problem and failures:
            for (code, text), where in failures.items():
                out.add("error", code, path,
                        f"{pair.a}~{pair.b}：{partner}/{component} {text}（状态：{'、'.join(where[:4])}）",
                        "在对端零件补同规格、够深的同轴螺纹孔，或改配对")
            continue
        if problem:
            out.add("pending", "thread_overlap_unexplained", path,
                    f"{pair.a}~{pair.b} 声明了螺纹连接，但{problem}，重叠不按预期处理", "改正位姿或接口")
            continue
        names_pair = tuple(sorted((f"{inst}/{geometry[inst]['components'][port]}#{frames[rod]['moves_with']}",
                                   f"{partner}/{component}")))
        expected[names_pair] = f"{names_pair[0]} 与 {names_pair[1]}：{THREAD_TEXT}"
    return expected, threaded


def _holes(out, concept, frames, motions, poses, settings, threaded: set[int]) -> None:
    matched: dict[str, set[int]] = {}
    used_many: set[str] = set()
    for i, pair in enumerate(concept.interfaces):
        path = f"concept.interfaces[{i}]"
        if i in threaded or pair.a not in frames or pair.b not in frames:
            continue
        ha, hb = (frames[e].get("holes") or [] for e in (pair.a, pair.b))
        if not ha or not hb:
            text = (f"{pair.a}~{pair.b} 两端都没有安装孔，固定方式未核对" if not ha and not hb
                    else f"{pair.a}~{pair.b}：另一侧没有安装孔（{pair.b if ha else pair.a}），固定方式未核对")
            out.add("pending", "holes_unpaired", path, text, "补安装孔或说明固定方式，工程师复核")
            continue
        many = [e for e in (pair.a, pair.b) if frames[e].get("capacity") == "many"]
        board = many[0] if len(many) == 1 else pair.a
        other = pair.b if board == pair.a else pair.a
        for state, pose in poses.items():
            here = settings.get(state, {})
            frame = port_world(pose, frames, motions, here, board)
            axis = [frame[k][2] for k in range(3)]
            board_holes = _holes_world(pose, frames, motions, here, board)
            offsets, screws, kinds, hit = [], set(), set(), set()
            for hole in _holes_world(pose, frames, motions, here, other):
                nearest = min(range(len(board_holes)),
                              key=lambda n: math.hypot(*_perpendicular(hole["at"], board_holes[n]["at"], axis)))
                mate = board_holes[nearest]
                delta = _perpendicular(hole["at"], mate["at"], axis)
                if math.hypot(*delta) > HOLE_TOL:
                    dx, dy = (round(sum(delta[k] * frame[k][c] for k in range(3)), 3) + 0.0 for c in (0, 1))
                    offsets.append((math.hypot(*delta), f"ΔX={dx:g} ΔY={dy:g}"))
                    continue
                hit.add(nearest)
                if hole["screw"] != mate["screw"]:
                    screws.add(f"{other} 为 {hole['screw']}，{board} 为 {mate['screw']}")
                if not ((hole["kind"] in _THROUGH and mate["kind"] == "tapped")
                        or (mate["kind"] in _THROUGH and hole["kind"] == "tapped")):
                    kinds.add(f"{other} 为 {hole['kind']}，{board} 为 {mate['kind']}")
            if offsets:
                diffs = "；".join(sorted({d for _, d in offsets})[:4])
                out.add("error", "hole_mismatch", path,
                        f"{other} 有 {len(offsets)} 个安装孔与 {board} 不同轴，最大偏差 "
                        f"{max(v for v, _ in offsets):.3f} mm（{board} 接口坐标系内 {diffs}）",
                        "按建议的孔组改底板 holes 输入，或改配对位置")
            if screws:
                out.add("error", "hole_screw_mismatch", path, "螺钉规格不符：" + "；".join(sorted(screws)), "改成同一规格")
            if kinds:
                out.add("error", "hole_type_mismatch", path,
                        "须一侧螺纹、一侧过孔或沉孔：" + "；".join(sorted(kinds)), "改正孔型")
            if not many and not offsets and len(hit) < len(board_holes):
                out.add("error", "hole_unmatched", path,
                        f"{board} 有 {len(board_holes) - len(hit)} 个安装孔在 {other} 上没有对应孔", "两侧孔一一对应")
            if many:
                used_many.add(board)
                matched.setdefault(board, set()).update(hit)
    for board in sorted(used_many):
        if left := len(frames[board]["holes"]) - len(matched.get(board, ())):
            out.add("pending", "hole_unused", "concept.interfaces", f"{board} 有 {left} 个安装孔没有被任何机构使用",
                    "确认是否需要；不需要则从孔组输入里删掉")


# ---------------- 总装规格 ----------------
def _package(out, layout: Layout, concept, geometry, pose, state: str, names: Mapping) -> dict | None:
    info = layout.assembly
    for key, value in (("name", info.name), ("part_no", info.part_no)):
        if owner := names.get((key, value.casefold())):
            out.add("error", "name_collision", "layout.assembly", f"总装 {key} {value} 与 {owner} 重复", "改名或改图号")
            return None
    components = []
    try:
        for item in concept.instances:
            row = geometry[item.id]
            place = dict(placement_of(pose[item.id]), mode="fixed")
            place["offset"] = [round(v, 6) + 0.0 for v in place["offset"]]
            if row["assembly"] is not None:
                components.append(dict(id=item.id, source=f"asm:{row['assembly']['name']}", place=place))
            else:
                components += [dict(id=f"{item.id}_{p['name']}", source=f"part:{p['name']}", place=place)
                               for p in row["parts"]]
        assembly = dict(name=info.name, part_no=info.part_no, title=info.title, components=components)
        AssemblySpec.model_validate(assembly)
        notes = []
        if layout.products:
            listed = "、".join(f"{p.id}（{p.file}）" for p in layout.products)
            notes.append(f"产品 {listed} 不进总装和明细表。")
        notes += [f"各机构按状态 {state} 的位姿装配；机构内部运动件按各机构装配的建模位置表示。",
                  "机构之间的连接螺钉未列入明细表。"]
        drawing = dict(model=info.name, sections="none", notes=notes, title_block={"designer": "AI"})
        DrawingSpec.model_validate(drawing)
    except (CadError, ValueError) as exc:
        out.add("error", "assembly_failed", "layout.assembly", f"总装规格无法生成：{exc}", "改正布置")
        return None
    return dict(parts=[], assembly=assembly, drawings=[drawing])


# ---------------- 主入口 ----------------
def evaluate(layout: Layout, concept: Concept | None, stations: Stations | None, inputs: Mapping,
             expansions: Mapping[str, Any], names: Mapping, library: Library | None = None,
             concurrent: set | None = None) -> dict[str, Any]:
    """返回 {findings, report, package, reason, suggestions, state, products, datums}。

    package 为 None 时 reason 说明为什么不出总装包；names 是各机构已占用的 (name|part_no, 小写值) → 归属。"""
    from .check import Findings  # check 在模块级导入本模块

    out = Findings()
    library = library or Library.default()
    result: dict[str, Any] = dict(findings=out, report=[], package=None, reason=None, suggestions=[], state=None,
                                  poses={},
                                  products=[p.id for p in layout.products])
    products = _layout_rows(out, layout, stations, inputs)
    located, result["datums"] = resolve(out, layout, inputs)
    if located is None:
        out.add("pending", "assembly_blocked", "layout", "未检查：产品面、孔的引用不成立，总装位姿和整机检查未做",
                "先改正基准和目标的引用", blocks=["layout"])
        result["reason"] = "产品面、孔的引用不成立"
        return result
    layout = located
    if concept is None or len(expansions) < len(concept.instances):
        out.add("pending", "assembly_blocked", "layout", "未检查：方案不能完整展开，总装位姿和整机检查未做",
                "先处理方案的展开错误", blocks=["layout"])
        result["reason"] = "方案不能完整展开"
        return result
    geometry = _geometry(out, concept, expansions, library)
    frames = {f"{inst}.{name}": frame for inst, row in geometry.items() for name, frame in row["frames"].items()}
    motions = {inst: row["motions"] for inst, row in geometry.items()}
    solved = solve(layout, concept, frames, motions)
    out.extend(solved["findings"])
    poses = solved["poses"]
    result["poses"] = {state: {name: {k: [round(v, 3) + 0.0 for v in value]
                                      for k, value in placement_of(m).items()} for name, m in rows.items()}
                       for state, rows in poses.items()}
    settings = {s.id: dict(s.set) for s in layout.states}
    states = layout.state_ids()
    complete = all(s in poses for s in states)

    widened, pairs, all_poses, all_settings, added = motions, [], poses, settings, []
    if complete:
        _uncovered(out, motions, settings, states)
        widened, added, pairs = _strokes(motions, settings, states)
        if added:
            stroke = solve(layout.model_copy(update={"states": added}), concept, frames, widened)
            all_poses = {**poses, **stroke["poses"]}
            all_settings = {**settings, **{s.id: dict(s.set) for s in added}}
            for state in added:
                if state.id not in all_poses:
                    out.add("pending", "stroke_unsolved", "layout.states",
                            f"行程端点 {state.id} 的位姿解不出（多个运动须联动？），该运动的端点和扫掠未单独检查",
                            "工程师按时序复核该运动的整段行程")

    expected, threaded = _threads(out, concept, geometry, frames, widened, all_poses, all_settings)
    _holes(out, concept, frames, motions, poses, settings, threaded)
    if complete:
        data = layout.model_dump(mode="json")
        data["stations"] = [s.id for s in stations.stations] if stations else []
        instances = {inst: {k: row[k] for k in ("leaves", "motions", "action_points")}
                     for inst, row in geometry.items()}
        findings, result["report"] = check_machine(data, poses, instances, products, expected=expected)
        for row in findings:
            if row["path"].startswith(("targets", "keepouts", "access", "placements", "flow")):
                row["path"] = "layout." + row["path"]
        out.extend(findings)
        if pairs:
            moving = {inst: dict(row, motions=widened[inst]) for inst, row in instances.items()}
            stroked = dict(data, states=[dict(id=s.id, set=dict(s.set)) for s in added])
            _check_strokes(out, result["report"], stroked, pairs, all_poses, moving, products, expected)
            if concurrent:
                _check_concurrent(out, result["report"], concurrent, pairs, all_poses, all_settings, widened, instances)
        here, state = settings.get(states[0], {}), states[0]
        for i, item in enumerate(concept.instances):
            if "holes" not in item.inputs:
                continue
            for name, frame in geometry[item.id]["frames"].items():
                if frame.get("capacity") != "many":
                    continue
                ref = f"{item.id}.{name}"
                value = suggest_holes(poses[state], frames, motions, here,
                                      [(p.a, p.b) for p in concept.interfaces], ref)
                if value:
                    result["suggestions"].append(dict(
                        instance=item.id, input="holes", port=ref, value=value,
                        note="按当前位姿和各机构安装孔算出；采用须写进 concept 并给依据，平台不自动改"))
    else:
        out.add("pending", "assembly_blocked", "layout", "未检查：位姿未解出，整机包络检查未做",
                "先处理定位问题", blocks=["layout"])

    extra = (("sweep_adjacent_only", len(states) > 1,
              "扫掠查了每个运动单独走全行程和状态列表里相邻两状态之间的直线运动；多个运动同时或按别的顺序动作会漏查"),
             ("products_not_mutually_checked", len(layout.placements) > 1, "多个产品（含同一产品的多个工位放置）之间未互查"),
             ("access_all_states", bool(layout.access) and len(states) > 1, "取放检查在所有状态下都做，可能偏保守"),
             ("targets_missing", not layout.targets, "布置没有给目标点，机构作用点与产品基准的关系未核对"),
             ("access_missing", bool(layout.placements) and not layout.access, "布置没有给取放方向，产品能否取放未检查"))
    for code, active, text in extra:
        if active:
            out.add("pending", code, "layout", text, "工程师按时序和实物复核")

    unique = {(f["level"], f["code"], f["path"], f["message"]): f for f in out}
    out[:] = unique.values()  # 各状态给出的同一结论只留一条
    errors = [f for f in out if f["level"] == "error"]
    if not complete:
        result["reason"] = "位姿未解出"
    elif errors:
        result["reason"] = "总装检查有错误：" + "；".join(f"{f['path']} {f['message']}" for f in errors[:4])
    else:
        result["state"] = states[0]
        result["package"] = _package(out, layout, concept, geometry, poses[states[0]], states[0], names)
        if result["package"] is None:
            result["reason"] = "总装规格无法生成：" + out[-1]["message"]
    return result
