"""装配解析：坐标系对齐求位姿、阵列展开、BOM、包围盒干涉检查（与 CAD 无关）。

适配器用这里求出的位姿做校验。原生装配可用坐标系配合（SolidWorks、Creo）
或关联的定位表达式（FreeCAD）保存装配关系。
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import replace, dataclass, field
from graphlib import TopologicalSorter
from typing import Any

from ..errors import REF_NOT_FOUND, SPEC_INVALID, CadError
from ..expr import evaluate, resolve_parameters
from .assembly import AssemblySpec, Placement
from .resolve import Box, ResolvedRef

Mat = list[list[float]]


def identity() -> Mat:
    return [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]


def matmul(a: Mat, b: Mat) -> Mat:
    return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def translate(x: float, y: float, z: float) -> Mat:
    m = identity()
    m[0][3], m[1][3], m[2][3] = x, y, z
    return m


def rotate_about(center: Iterable[float], axis: Iterable[float], deg: float) -> Mat:
    """绕过 center、方向为 axis 的直线转 deg 度（右手定则）。"""
    x, y, z = axis
    n = math.hypot(x, y, z)
    x, y, z = x / n, y / n, z / n
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    r = identity()
    for i, row in enumerate(((c + x * x * (1 - c), x * y * (1 - c) - z * s, x * z * (1 - c) + y * s),
                             (y * x * (1 - c) + z * s, c + y * y * (1 - c), y * z * (1 - c) - x * s),
                             (z * x * (1 - c) - y * s, z * y * (1 - c) + x * s, c + z * z * (1 - c)))):
        r[i][:3] = [0.0 if abs(v) < 1e-12 else v for v in row]
    cx, cy, cz = center
    return matmul(translate(cx, cy, cz), matmul(r, translate(-cx, -cy, -cz)))


def motion_chain(motions, name: str) -> list[str]:
    """串联运动链，根在前、自身在最后：rides_on 表示本运动整个装在另一个运动的运动件上。
    motions: {运动名: {..., rides_on?}}。引用不存在或循环引用抛 ValueError。"""
    chain: list[str] = []
    while name is not None:
        if name in chain:
            raise ValueError(f"rides_on 循环引用：{' → '.join([*reversed(chain), name])}")
        if name not in motions:
            raise ValueError(f"运动 {chain[-1]} 的 rides_on 指向不存在的运动 {name}" if chain else f"没有运动 {name}")
        chain.append(name)
        name = motions[name].get("rides_on")
    return chain[::-1]


def chain_matrix(motions, name: str, fraction) -> Mat:
    """运动 name 随动件从比例 0 处到当前位置的 4×4（实例坐标）：根运动在外层，逐级相乘。
    各级的基准都按上级处于比例 0 时给出；fraction(运动名) → 0..1。"""
    out = None
    for link in motion_chain(motions, name):
        m = motion_matrix(motions[link], fraction(link))
        out = m if out is None else matmul(out, m)
    return out


def motion_matrix(motion, fraction: float) -> Mat:
    """运动件在行程比例 fraction 处相对比例 0 处的刚体变换（实例坐标）。
    直线运动：沿 axis 平移 travel_mm×fraction；回转运动（kind=rotary）：绕过 center 的 axis 转 angle_deg×fraction。"""
    if motion.get("kind") == "rotary":
        return rotate_about(motion["center"], motion["axis"], motion["angle_deg"] * fraction)
    return translate(*(v * motion["travel_mm"] * fraction for v in motion["axis"]))


def rotate_xyz(rx: float, ry: float, rz: float) -> Mat:
    """依次绕 X、Y、Z（固定轴）旋转，角度为度。结果 = Rz·Ry·Rx。"""
    def r(axis: int, deg: float) -> Mat:
        c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
        c = 0.0 if abs(c) < 1e-12 else c
        s = 0.0 if abs(s) < 1e-12 else s
        m = identity()
        i, j = [(1, 2), (0, 2), (0, 1)][axis]
        m[i][i], m[i][j], m[j][i], m[j][j] = c, -s, s, c
        if axis == 1:
            m[i][j], m[j][i] = s, -s
        return m
    return matmul(r(2, rz), matmul(r(1, ry), r(0, rx)))


def invert_rigid(m: Mat) -> Mat:
    rt = [[m[j][i] for j in range(3)] for i in range(3)]
    t = [m[i][3] for i in range(3)]
    out = identity()
    for i in range(3):
        for j in range(3):
            out[i][j] = rt[i][j]
        out[i][3] = -sum(rt[i][k] * t[k] for k in range(3))
    return out


def apply(m: Mat, p: tuple[float, float, float]) -> tuple[float, float, float]:
    return tuple(sum(m[i][k] * p[k] for k in range(3)) + m[i][3] for i in range(3))  # type: ignore[return-value]


def euler_xyz(m: Mat) -> tuple[float, float, float]:
    """rotate_xyz 的逆：旋转部分 R = Rz·Ry·Rx → (rx, ry, rz)（度）。万向锁（ry=±90°）时取 rx=0。"""
    sy = max(-1.0, min(1.0, -m[2][0]))
    ry = math.asin(sy)
    if abs(abs(sy) - 1) < 1e-9:
        rx, rz = 0.0, math.atan2(-m[0][1], m[1][1])
    else:
        rx, rz = math.atan2(m[2][1], m[2][2]), math.atan2(m[1][0], m[0][0])
    return tuple(round(math.degrees(a), 9) + 0.0 for a in (rx, ry, rz))  # type: ignore[return-value]


def same_frame(a: Mat, b: Mat, tol: float = 1e-6) -> bool:
    return all(abs(a[i][j] - b[i][j]) <= tol for i in range(3) for j in range(4))


def ref_frame(ref: ResolvedRef) -> Mat:
    return matmul(translate(*ref.origin), rotate_xyz(*ref.rotate))


def world_box(m: Mat, b: Box) -> Box:
    pts = [apply(m, (x, y, z)) for x in (b.xmin, b.xmax) for y in (b.ymin, b.ymax) for z in (b.zmin, b.zmax)]
    xs, ys, zs = zip(*pts)
    return Box(min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))


@dataclass
class SourceInfo:
    """组件来源的几何与 BOM 信息（由 Gateway 根据 part:/lib:/asm:/file: 提供）。"""
    source: str
    kind: str  # part | assembly | purchased | standard
    part_no: str
    title: str
    material: str | None
    mass_kg: float
    bbox: Box
    references: dict[str, ResolvedRef]
    model: str | None = None
    properties: dict[str, str] = field(default_factory=dict)
    standard: str = ""  # 标准件：标准号（如 GB/T 70.1），明细表"代号"栏
    mounts: dict[str, dict[str, Any]] = field(default_factory=dict)  # 零件：CS_<mount> → 接口信息
    interface_frame: str | None = None  # 外购件：登记的安装接口坐标系
    install_holes: list[dict[str, Any]] = field(default_factory=list)  # 零件：顶/底面成组通孔 {name, dia, label, pts(零件坐标)}
    revolve: list[tuple[float, float, float, float]] = field(default_factory=list)  # 回转件沿零件 Z：(z0, z1, 外径, 内径)
    threads: list[tuple[float, float, float]] = field(default_factory=list)  # 外螺纹沿零件 Z：(z0, z1, 大径)
    gears: list[dict[str, float]] = field(default_factory=list)  # 齿轮段沿零件 Z：{z0, z1, da, d(分度圆), df}
    fits: list[dict[str, Any]] = field(default_factory=list)  # 零件：带配合公差的圆柱面 {role hole|shaft, d, tol, p0, p1(轴线段，零件坐标), name}
    children: list[Any] = field(default_factory=list)  # 子装配：其组件实例（子装配坐标，Instance），总装图按零件画出
    native_configuration: str | None = None
    native_members: list[dict[str, Any]] = field(default_factory=list)
    native_references: dict[str, tuple[str, ...]] = field(default_factory=dict)
    native_reference_sha256: dict[str, str] = field(default_factory=dict)
    plain_block: bool = False
    # A registered part keeps its geometric interface checks even when bought.
    bom_kind: str | None = None
    child_extras: list[SourceInfo] = field(default_factory=list)
    # Outer envelope only. Never use this as an analytic interference solid.
    preview_cylinder: tuple[float, float, float, float] | None = None


def preview_cylinder(p):
    if p.base_type != "extrude" or not p.profile or p.profile.shape != "circle" or p.bosses:
        return None
    r = p.bbox.xmax
    if r <= 0 or any(abs(a-b) > 1e-7 for a, b in zip(p.profile.bbox2d, (-r, r, -r, r))):
        return None
    return p.bbox.zmin, p.bbox.zmax, 2*r, 0.


def part_revolve(p) -> tuple[list[tuple[float, float, float, float]], list[dict[str, float]]]:
    """回转件外形（沿零件 Z 的 (z0, z1, 外径, 内径)）与齿轮段：阶梯轴/齿轮轴按轴段（齿轮段外径 = 齿顶圆），
    盘状齿轮按齿顶圆 × 齿宽、内径 = 中心轴孔。其它零件返回空。"""
    if p.base_type == "shaft":
        rev = []
        bores = p.shaft_bores or []
        for k, (_, d) in enumerate(p.shaft_steps):
            lo, hi = p.step_z(k)
            cuts = sorted({lo, hi, *(z for b in bores for z in (b["z0"], b["z1"]) if lo < z < hi)})
            for start, end in zip(cuts, cuts[1:]):
                # A counterbore and through bore may cut the same slice.
                inner = max((b["d"] for b in bores if b["z0"] <= start and b["z1"] >= end), default=0.)
                rev.append((start, end, d, inner))
        gears = [{"z0": f["z0"], "z1": f["z1"], "da": f["d"], "d": f["pd"], "df": f["df"], "m": f["m"]}
                 for f in (p.shaft_features or []) if f.get("kind") == "gear"]
        return rev, gears
    if p.gear:
        from ..gear_drawing import gear_parts
        bore = gear_parts(p)["bore"]
        g = p.gear
        z0, z1 = p.bbox.zmin, p.bbox.zmax
        return [(z0, z1, g["da"], bore.drill if bore else 0.0)], [{"z0": z0, "z1": z1, "da": g["da"], "d": g["d"], "df": g["df"], "m": g["m"]}]
    return [], []


def part_fits(p) -> list[dict[str, Any]]:
    """零件上可能参与配合的圆柱面（孔：光孔/套类内孔；轴：轴段），tol 为公差带（未注为 None），轴线段为零件坐标。"""
    out: list[dict[str, Any]] = []
    for h in p.holes:
        if h.slot:
            continue
        if h.type == "tapped":  # 螺纹孔：装配全剖画内螺纹（不参与配合）
            for i in h.instances:
                n = i.normal
                at = lambda t: tuple(i.xyz[k] - n[k] * t for k in range(3))  # noqa: E731
                out.append({"role": "tap", "d": h.nominal, "drill": h.drill, "p0": tuple(i.xyz),
                            "p1": at(h.thread_depth or h.depth), "p2": at(h.depth), "through": h.through,
                            "name": f"{h.name}[{i.index}]"})
            continue
        if h.type in ("clearance", "counterbore", "countersink"):  # 螺钉过孔：装配全剖中挖空
            for i in h.instances:
                n = i.normal
                out.append({"role": "bore", "d": h.drill, "p0": tuple(i.xyz),
                            "p1": tuple(i.xyz[k] - n[k] * h.depth for k in range(3)), "cbore": h.cbore,
                            "name": f"{h.name}[{i.index}]"})
            continue
        if h.type not in ("simple",):
            continue
        for i in h.instances:
            n = i.normal
            q = tuple(i.xyz[k] - n[k] * h.depth for k in range(3))
            out.append({"role": "hole", "d": h.drill, "tol": h.tolerance, "p0": tuple(i.xyz), "p1": q,
                        "name": f"{h.name}[{i.index}]"})
    tols = list(getattr(p, "shaft_tolerances", []) or [])
    for k, (L, d) in enumerate(getattr(p, "shaft_steps", []) or []):
        z0, z1 = p.step_z(k)
        out.append({"role": "shaft", "d": d, "tol": tols[k] if k < len(tols) else None,
                    "p0": (0.0, 0.0, z0), "p1": (0.0, 0.0, z1), "name": f"step:{k}"})
    for b in getattr(p, "shaft_bores", []) or []:
        out.append({"role": "hole", "d": b["d"], "tol": b.get("tol"), "p0": (0.0, 0.0, b["z0"]), "p1": (0.0, 0.0, b["z1"]),
                    "name": b["name"]})
    return out


def _coaxial_pairs(a: "ResolvedAssembly"):
    """不同零件上公称直径相同、轴线重合、轴向有重叠的孔与轴；每个孔只取第一根轴。"""
    feats = []
    for inst in a.instances:
        for f in inst.source.fits:
            feats.append((inst, f, apply(inst.transform, f["p0"]), apply(inst.transform, f["p1"])))
    for ih, fh, h0, h1 in feats:
        if fh["role"] != "hole":
            continue
        dh = [h1[k] - h0[k] for k in range(3)]
        L = sum(c * c for c in dh) ** 0.5
        if L < 1e-9:
            continue
        u = [c / L for c in dh]
        for js, fs, s0, s1 in feats:
            if fs["role"] != "shaft" or js is ih or abs(fh["d"] - fs["d"]) > 1e-6:
                continue
            ds = [s1[k] - s0[k] for k in range(3)]
            Ls = sum(c * c for c in ds) ** 0.5
            if Ls < 1e-9 or abs(abs(sum(u[k] * ds[k] / Ls for k in range(3))) - 1) > 1e-6:
                continue  # 不平行

            def off(q):  # 点到孔轴线的距离、沿轴线参数
                w = [q[k] - h0[k] for k in range(3)]
                t = sum(w[k] * u[k] for k in range(3))
                return sum((w[k] - t * u[k]) ** 2 for k in range(3)) ** 0.5, t
            (e0, t0), (e1, t1) = off(s0), off(s1)
            if max(e0, e1) > 0.01:
                continue  # 不同轴
            lo, hi = max(0.0, min(t0, t1)), min(L, max(t0, t1))
            if hi - lo < 1e-3:
                continue  # 轴向不重叠
            yield ih, fh, js, fs, tuple(h0[k] + u[k] * lo for k in range(3)), tuple(h0[k] + u[k] * hi for k in range(3))
            break


def assembly_fits(a: "ResolvedAssembly") -> list[dict[str, Any]]:
    """装配中的配合（GB/T 4458.5 配合代号 Φd H7/k6）：同轴重叠且孔、轴都注了公差带。
    返回 {d, text, hole, shaft, inst_hole, inst_shaft, p0, p1(重叠段轴线，装配坐标)}。"""
    out = []
    for ih, fh, js, fs, p0, p1 in _coaxial_pairs(a):
        if fh["tol"] and fs["tol"]:
            d = fh["d"]
            # 与滚动轴承配合：只注零件一侧（GB/T 4458.5），轴承内圈孔、外圈的公差由轴承标准规定
            text = f"Φ{d:g}{fs['tol']}" if fh["tol"] == "bearing" else f"Φ{d:g}{fh['tol']}" if fs["tol"] == "bearing" \
                else f"Φ{d:g}{fh['tol']}/{fs['tol']}"
            if fh["tol"] == fs["tol"] == "bearing":
                continue
            out.append({"d": d, "text": text, "hole": fh["name"], "shaft": fs["name"],
                        "inst_hole": ih.id, "inst_shaft": js.id, "p0": p0, "p1": p1})
    return out


def fit_gaps(a: "ResolvedAssembly") -> list[dict[str, Any]]:
    """A005：同轴、同公称直径、轴向重叠的孔与轴，但孔或轴未注公差带——装配图配合尺寸会漏标，
    零件图上也缺加工依据。"""
    out = []
    for ih, fh, js, fs, _, _ in _coaxial_pairs(a):
        if fh["tol"] and fs["tol"] or fh["tol"] == fs["tol"] == "bearing":
            continue
        miss = [f"{ih.id}.{fh['name']}（孔）" for _ in [0] if not fh["tol"]] + \
               [f"{js.id}.{fs['name']}（轴）" for _ in [0] if not fs["tol"]]
        out.append({"rule": "A005", "severity": "warning", "target": f"{ih.id}.{fh['name']}~{js.id}.{fs['name']}",
                    "message": f"Φ{fh['d']:g} 孔与轴同轴配合，但 {'、'.join(miss)} 未注公差带",
                    "hint": "按配合性质补公差带：滚动轴承位轴 k6/js6、座孔 H7/J7；定位销 H7/m6、轴承座孔 H7、齿轮孔 H7/k6，间隙配合 H7/f7、H8/f7"})
    return out


@dataclass
class Instance:
    id: str
    component: str
    source: SourceInfo
    transform: Mat
    world_bbox: Box
    expected_sha256: str | None = None
    expect_fixed: bool = False


def _placement_target(placement: Placement, instances: dict[str, Instance]) -> str | None:
    target = placement.to.partition(".")[0]
    if target == "ASM":
        return None
    return target if target in instances else f"{target}#1"


def placement_frames(instance: Instance, placement: Placement, instances: dict[str, Instance]) -> tuple[str | None, Mat, Mat | None]:
    target_id = _placement_target(placement, instances)
    aligned = matmul(instance.transform, ref_frame(instance.source.references[placement.align]))
    if target_id is None:
        return None, aligned, identity()
    other = instances.get(target_id)
    if other is None:
        return target_id, aligned, None
    ref = placement.to.partition(".")[2]
    return target_id, aligned, matmul(other.transform, ref_frame(other.source.references[ref]))


def placement_order(spec: AssemblySpec, instances: dict[str, Instance]) -> list[Instance]:
    placements = {component.id: component.place for component in spec.components}
    graph = TopologicalSorter()
    for instance in instances.values():
        placement = placements[instance.component]
        target_id = _placement_target(placement, instances) if placement is not None else None
        graph.add(instance.id, *((target_id,) if target_id in instances else ()))
    return [instances[name] for name in graph.static_order()]


def plane_mate_rows(target: Mat, moved: Mat) -> list[dict[str, Any]] | None:
    """两件的基准面怎样一一对应：每行 = 目标件法向轴 axis 的基准面、本件法向轴 own 的基准面、
    同向或反向、沿目标件该轴的有符号距离（mm）。两件的轴不平行时返回 None。"""
    relative = matmul(invert_rigid(target), moved)
    rows = []
    for axis in range(3):
        own = max(range(3), key=lambda j: abs(relative[axis][j]))
        if abs(abs(relative[axis][own]) - 1) > 1e-9:
            return None
        rows.append({"axis": axis, "own": own, "aligned": relative[axis][own] > 0,
                     "distance_mm": round(relative[axis][3], 6) + 0.0})
    return rows


def editable_mates(spec: AssemblySpec, instances: list[Instance],
                   poses: dict[str, Mat], limit: int = 4) -> tuple[str, dict[str, list[tuple[str, list[dict[str, Any]]]]]]:
    """可编辑配合方案：(固定的基准件, {实例: [(可挂的件, 基准面配合), …]})，instances 按放入顺序。

    候选按优先级排：规格里写明的目标件、挨着的件（先大件）、基准件。适配器取第一个有贴合面或同轴孔的，
    都没有就按第一个做基准面距离配合。只挂到先放入的件，不会成环。
    斜装件的基准面对不上，不在结果里，由调用方改用坐标系配合。"""
    placements = {component.id: component.place for component in spec.components}
    free = [i for i in instances if placements[i.component] is None or placements[i.component].mode == "fixed"]
    base = (free or instances)[0].id

    def volume(b: Box) -> float:
        return (b.xmax - b.xmin) * (b.ymax - b.ymin) * (b.zmax - b.zmin)

    def touching(a: Box, b: Box, tol: float = 0.05) -> bool:
        return (a.xmin <= b.xmax + tol and b.xmin <= a.xmax + tol and a.ymin <= b.ymax + tol
                and b.ymin <= a.ymax + tol and a.zmin <= b.zmax + tol and b.zmin <= a.zmax + tol)

    placed = {base: next(i for i in instances if i.id == base)}
    out = {}
    for inst in instances:
        if inst.id == base:
            continue
        place = placements[inst.component]
        named = _placement_target(place, placed) if place is not None else None
        near = sorted((o for o in placed.values() if touching(inst.world_bbox, o.world_bbox)),
                      key=lambda o: -volume(o.world_bbox))
        for other in dict.fromkeys([*([named] if named in placed else []), *(o.id for o in near), base]):
            if (rows := plane_mate_rows(poses[other], poses[inst.id])) is not None:
                out.setdefault(inst.id, []).append((other, rows))
                if len(out[inst.id]) == limit:
                    break
        placed[inst.id] = inst
    return base, out


def placement_datum_name(index: int) -> str:
    return f"CADMCP_OC_{index + 1}"


@dataclass
class ResolvedAssembly:
    name: str
    part_no: str
    title: str
    parameters: dict[str, float]
    instances: list[Instance]
    bbox: Box
    mass_kg: float
    properties: dict[str, str]
    extras: list[tuple[SourceInfo, int, str]] = field(default_factory=list)

    def bom(self) -> list[dict[str, Any]]:
        rows: dict[str, dict[str, Any]] = {}

        def row(s: SourceInfo) -> dict[str, Any]:
            key = s.part_no or s.source
            if key not in rows:
                rows[key] = {"part_no": s.part_no, "title": s.title, "spec": s.model or "", "material": s.material or "",
                             "kind": s.bom_kind or s.kind, "qty": 0, "unit_mass_kg": round(s.mass_kg, 4), "instances": [],
                             "source": s.source, "standard": s.standard, "properties": dict(s.properties)}
            return rows[key]

        for inst in self.instances:
            r = row(inst.source)
            r["qty"] += 1
            r["instances"].append(inst.id)
        for s, qty, note in self.extras:
            r = row(s)
            r["qty"] += qty
            if note:
                r["note"] = note
        order = {"assembly": 0, "part": 1, "purchased": 2, "standard": 3}
        out = sorted(rows.values(), key=lambda r: (order.get(r["kind"], 9), r["part_no"]))
        for i, r in enumerate(out, 1):
            r["item"] = i
        return out

    def leaf_count(self) -> int:
        """Count occurrences as flattened() would, without copying transformed geometry."""
        def count(instances):
            return sum(count(i.source.children) if i.source.kind == "assembly" and i.source.children else 1
                       for i in instances)

        return count(self.instances)

    def flattened(self) -> "ResolvedAssembly":
        """出图用：子装配实例逐级展开成零件实例（变换逐级相乘，id = 顶层实例/子实例…）。
        明细表、序号仍按顶层实例（总装图里子装配只占一行、一个序号，见 owner_of）。没有子装配时返回自身。"""
        if not any(i.source.kind == "assembly" and i.source.children for i in self.instances):
            return self
        out: list[Instance] = []

        def walk(inst: "Instance", m: Mat, prefix: str) -> None:
            if inst.source.kind == "assembly" and inst.source.children:
                for c in inst.source.children:
                    walk(c, matmul(m, c.transform), f"{prefix}{inst.id}/")
            else:
                out.append(Instance(f"{prefix}{inst.id}", inst.component, inst.source, m, world_box(m, inst.source.bbox)))
        for inst in self.instances:
            walk(inst, inst.transform, "")
        return replace(self, instances=out)

    def summary(self) -> dict[str, Any]:
        return {"name": self.name, "part_no": self.part_no, "title": self.title,
                "instances": len(self.instances), "bbox_mm": [round(v, 2) for v in self.bbox.size],
                "mass_kg": round(self.mass_kg, 3), "bom_lines": len(self.bom())}


def check_bom_numbers(models: Iterable[tuple[str, str]], sources: Iterable[SourceInfo] = ()) -> None:
    """One document number per source across the assembly, including nested instances."""
    owners = {}

    def register(source, number):
        key = (number or "").strip().casefold()
        if not key:
            raise CadError(SPEC_INVALID, f"missing part number for {source}")
        other = owners.setdefault(key, source)
        if other != source:
            raise CadError(SPEC_INVALID, f"part number {number!r} is shared by {other} and {source}",
                           details=dict(part_no=number, sources=[other, source]))

    for source, number in models:
        register(source, number)
    visited = set()

    def visit(info: SourceInfo):
        if id(info) in visited:
            return
        visited.add(id(info))
        register(info.source, info.part_no)
        for child in info.children:
            visit(child.source)
        for extra in info.child_extras:
            visit(extra)

    for info in sources:
        visit(info)


def component_frames(spec: AssemblySpec, params, references: dict[str, dict[str, ResolvedRef]]):
    """Expand placements and arrays independently of part mass or bounding boxes."""
    def ev(v):
        return evaluate(v, params)

    comps = {c.id: c for c in spec.components}
    base_tf: dict[str, Mat] = {}
    visiting: set[str] = set()

    def ref_of(comp_id: str, ref: str) -> ResolvedRef:
        refs = references[comp_id]
        if ref not in refs:
            raise CadError(REF_NOT_FOUND, f"{comp_id} ({comps[comp_id].source}) has no reference {ref!r}",
                           hint=f"available: {sorted(refs)}")
        r = refs[ref]
        if r.kind != "csys":
            raise CadError(SPEC_INVALID, f"{comp_id}.{ref} is a {r.kind}; v0 placement only aligns coordinate systems (CS_*)",
                           hint="在零件中添加 CS_ 坐标系基准用于装配")
        return r

    def tf(cid: str) -> Mat:
        if cid in base_tf:
            return base_tf[cid]
        if cid in visiting:
            raise CadError(SPEC_INVALID, f"circular placement involving {cid!r}")
        visiting.add(cid)
        c = comps[cid]
        if c.place is None:
            m = identity()
        else:
            tgt_comp, _, tgt_ref = c.place.to.partition(".")
            if tgt_comp == "ASM":
                if tgt_ref != "CS_Origin":
                    raise CadError(REF_NOT_FOUND, f"assembly reference {tgt_ref!r} unknown", hint="use ASM.CS_Origin")
                target = identity()
            else:
                target = matmul(tf(tgt_comp), ref_frame(ref_of(tgt_comp, tgt_ref)))
            off = [ev(v) for v in c.place.offset]
            rot = [ev(v) for v in c.place.rotate]
            align = ref_frame(ref_of(cid, c.place.align))
            m = matmul(target, matmul(translate(*off), matmul(rotate_xyz(*rot), invert_rigid(align))))
        visiting.discard(cid)
        base_tf[cid] = m
        return m

    for c in spec.components:
        m0 = tf(c.id)
        n = int(round(ev(c.array.count))) if c.array else 1
        step = [ev(v) for v in c.array.step] if c.array else [0.0, 0.0, 0.0]
        for k in range(n):
            m = matmul(translate(*(s * k for s in step)), m0)
            iid = c.id if n == 1 else f"{c.id}#{k + 1}"
            yield iid, c, m


def resolve_assembly(spec: AssemblySpec, source_info: Callable[[str], SourceInfo]) -> ResolvedAssembly:
    params = resolve_parameters(spec.parameters)
    sources = {c.id: source_info(c.source) for c in spec.components}
    references = {key: source.references for key, source in sources.items()}
    instances = []
    for iid, c, m in component_frames(spec, params, references):
        source = sources[c.id]
        if c.expected_native and c.expected_native.configuration != source.native_configuration:
            raise CadError(SPEC_INVALID, f"{iid}: unresolved planned configuration")
        instances.append(Instance(iid, c.id, source, m, world_box(m, source.bbox),
                                  c.expected_native.sha256 if c.expected_native else None,
                                  bool(c.expected_native and (c.place is None or c.place.mode == "fixed"))))

    boxes = [i.world_bbox for i in instances]
    bb = Box(min(b.xmin for b in boxes), max(b.xmax for b in boxes), min(b.ymin for b in boxes),
             max(b.ymax for b in boxes), min(b.zmin for b in boxes), max(b.zmax for b in boxes))
    extras = []
    for e in spec.bom_extras:
        if not e.source.startswith("lib:"):
            raise CadError(SPEC_INVALID, f"bom_extras {e.source}: only lib: sources")
        extras.append((source_info(e.source), int(round(evaluate(e.qty, params))), e.note))
    try:
        check_bom_numbers([("asm:" + spec.name, spec.part_no)],
                          [*sources.values(), *(s for s, _, _ in extras)])
    except CadError as exc:
        if exc.details and "sources" in exc.details:
            # Only pay for occurrence paths on rejection. Arrays and reused
            # subassemblies need just one concrete example per conflicting source.
            owners = exc.details["sources"]
            number = exc.details["part_no"].strip().casefold()
            paths = {"asm:" + spec.name: spec.name}
            seen = set()

            def locate(info, path):
                if id(info) in seen:
                    return
                seen.add(id(info))
                if info.source in owners and info.part_no.strip().casefold() == number:
                    paths.setdefault(info.source, path)
                for child in info.children:
                    locate(child.source, f"{path}/{child.id}")
                for index, extra in enumerate(info.child_extras):
                    locate(extra, f"{path}/extra[{index}]")

            for item in instances:
                locate(item.source, f"{spec.name}/{item.id}")
            for index, (extra, _, _) in enumerate(extras):
                locate(extra, f"{spec.name}/extra[{index}]")
            exc.details["members"] = [dict(source=source, occurrence=paths[source])
                                      for source in owners if source in paths]
            exc.hint = "核对冲突实例的图号和来源，再重新构建装配。"
        raise
    return ResolvedAssembly(spec.name, spec.part_no, spec.title, params, instances, bb,
                            sum(i.source.mass_kg for i in instances) + sum(s.mass_kg * q for s, q, _ in extras),
                            dict(spec.properties), extras)


def gear_pairs(asm: ResolvedAssembly) -> list[dict[str, Any]]:
    """轴线平行、齿宽有重叠、齿顶圆相交的两个齿轮段 → 候选啮合副：{a, b, center, expected(=(d1+d2)/2), ok, m1, m2}。"""
    segs = []
    for inst in asm.instances:
        for g in inst.source.gears:
            o = apply(inst.transform, (0.0, 0.0, 0.0))
            zt = apply(inst.transform, (0.0, 0.0, 1.0))
            u = tuple(zt[k] - o[k] for k in range(3))
            segs.append((inst, g, apply(inst.transform, (0.0, 0.0, g["z0"])), apply(inst.transform, (0.0, 0.0, g["z1"])), u))
    out = []
    for i in range(len(segs)):
        for j in range(i + 1, len(segs)):
            A, ga, a0, a1, ua = segs[i]
            B, gb, b0, b1, ub = segs[j]
            if A is B or abs(abs(sum(ua[k] * ub[k] for k in range(3))) - 1) > 1e-6:
                continue
            ta = sorted((sum(a0[k] * ua[k] for k in range(3)), sum(a1[k] * ua[k] for k in range(3))))
            tb = sorted((sum(b0[k] * ua[k] for k in range(3)), sum(b1[k] * ua[k] for k in range(3))))
            if min(ta[1], tb[1]) - max(ta[0], tb[0]) <= 1e-6:
                continue
            w = [b0[k] - a0[k] for k in range(3)]
            t = sum(w[k] * ua[k] for k in range(3))
            c = sum((w[k] - t * ua[k]) ** 2 for k in range(3)) ** 0.5
            if c >= (ga["da"] + gb["da"]) / 2 - 1e-6 or c < 1e-6:
                continue
            exp = (ga["d"] + gb["d"]) / 2
            out.append({"a": A.id, "b": B.id, "center": round(c, 3), "expected": round(exp, 3),
                        "m1": ga.get("m"), "m2": gb.get("m"),
                        "ok": abs(c - exp) <= 0.05 and ga.get("m") == gb.get("m")})
    return out


def aabb_interference(asm: ResolvedAssembly, tol: float = 0.01) -> list[dict[str, Any]]:
    """包围盒干涉（保守：可能误报 L 形件等，不会漏报）。贴合面（重叠厚度 ≤ tol）不算干涉；
    正确啮合的齿轮副、同轴配合的孔轴（同公称直径）不算。"""
    out = []
    ins = asm.instances
    skip = {frozenset((g["a"], g["b"])) for g in gear_pairs(asm) if g["ok"]}
    # A matching journal cannot clear a whole pair: another step may hit
    # the shoulder or blind bottom. Let the annular test inspect every slice.
    skip |= {frozenset((ih.id, js.id)) for ih, _, js, _, _, _ in _coaxial_pairs(asm)
             if not (js.source.revolve and any(inner > 0 for _, _, _, inner in ih.source.revolve))}
    for a in range(len(ins)):
        for b in range(a + 1, len(ins)):
            A, B = ins[a].world_bbox, ins[b].world_bbox
            dx = min(A.xmax, B.xmax) - max(A.xmin, B.xmin)
            dy = min(A.ymax, B.ymax) - max(A.ymin, B.ymin)
            dz = min(A.zmax, B.zmax) - max(A.zmin, B.zmin)
            if dx > tol and dy > tol and dz > tol and frozenset((ins[a].id, ins[b].id)) not in skip:
                out.append({"a": ins[a].id, "b": ins[b].id, "overlap_mm": [round(dx, 3), round(dy, 3), round(dz, 3)],
                            "volume_mm3": round(dx * dy * dz, 1)})
    return out


def revolve_interference(asm: ResolvedAssembly, pairs: list[dict[str, Any]],
                         tol: float = 0.01) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """包围盒重叠的两件都是回转件（SourceInfo.revolve 沿零件 Z 分段）且轴线平行时精确判断：
    两段轴向有重叠、中心距 e < 外半径之和，且不是一件整个落在另一件的内孔里（e + r_b ≤ 内半径_a），即为干涉。
    返回 (确认干涉的 A007 error, 仍需精确检查的包围盒重叠对)；判明不干涉的对两边都不返回。"""
    by_id = {i.id: i for i in asm.instances}
    errors, rest = [], []

    def axis(inst):
        o = apply(inst.transform, (0.0, 0.0, 0.0))
        z = apply(inst.transform, (0.0, 0.0, 1.0))
        return o, tuple(z[k] - o[k] for k in range(3))
    for pr in pairs:
        A, B = by_id.get(pr["a"]), by_id.get(pr["b"])
        if A is None or B is None or not A.source.revolve or not B.source.revolve:
            rest.append(pr)
            continue
        (oa, ua), (ob, ub) = axis(A), axis(B)
        dot = sum(ua[k] * ub[k] for k in range(3))
        if abs(abs(dot) - 1) > 1e-6:
            rest.append(pr)  # 轴线不平行：仍按包围盒
            continue
        w = [ob[k] - oa[k] for k in range(3)]
        t_ob = sum(w[k] * ua[k] for k in range(3))
        e = math.sqrt(max(sum(c * c for c in w) - t_ob * t_ob, 0.0))  # 轴线间距
        hit = None
        for z0a, z1a, doa, dia in A.source.revolve:
            for z0b, z1b, dob, dib in B.source.revolve:
                b0, b1 = sorted((t_ob + dot * z0b, t_ob + dot * z1b))  # B 段在 A 轴向坐标里的范围
                lo, hi = max(z0a, b0), min(z1a, b1)
                if hi - lo <= tol:
                    continue
                ra, rb = doa / 2, dob / 2
                if e >= ra + rb - tol or e + rb <= dia / 2 + tol or e + ra <= dib / 2 + tol:
                    continue
                intrusion = ra + rb - e
                if dia > 0:
                    intrusion = min(intrusion, e + rb - dia/2)
                if dib > 0:
                    intrusion = min(intrusion, e + ra - dib/2)
                if hit is None or intrusion > hit[0]:
                    hit = (intrusion, doa, dob, hi - lo)
        if hit is not None:
            errors.append({"rule": "A007", "severity": "error", "target": f"{pr['a']}~{pr['b']}",
                           "message": f"回转件干涉：Φ{hit[1]:g} 与 Φ{hit[2]:g} 轴线相距 {e:g} mm，径向重叠 {hit[0]:.2f} mm、"
                                      f"轴向重叠 {hit[3]:.2f} mm",
                           "fix": "加大两件中心距（≥ 两外径半径之和），或减小直径"})
    return errors, rest


def interface_check(spec: AssemblySpec, source_info: Callable[[str], SourceInfo]) -> list[dict[str, Any]]:
    """外购件安装接口校验：装在 mount 接口上的必须是同一个件、用登记的接口坐标系对齐；
    外购件装在没有 mount 的位置上提示孔位未经校验。"""
    out: list[dict[str, Any]] = []
    comps = {c.id: c for c in spec.components}
    for c in spec.components:
        if c.place is None:
            continue
        tgt_id, _, tgt_ref = c.place.to.partition(".")
        if tgt_id == "ASM" or tgt_id not in comps:
            continue
        src, tgt = source_info(c.source), source_info(comps[tgt_id].source)
        where = f"{c.id}→{tgt_id}.{tgt_ref}"
        m = tgt.mounts.get(tgt_ref)
        if m is not None and src.kind == "standard":
            continue  # 紧固件借用接口坐标系定位，不校验
        if m is not None:
            ref = c.source.partition(":")[2]
            code = ref.partition("?")[0]
            if not c.source.startswith("lib:") or code != m["item"]:
                out.append({"rule": "A003", "severity": "error", "target": where,
                            "message": f"{tgt_id}.{tgt_ref} 是按 {m['item']} 开的安装接口，但装的是 {c.source}",
                            "fix": f"改装 lib:{m['item_ref']}，或修改零件的 mount.item"})
            elif c.place.align != m["frame"]:
                out.append({"rule": "A003", "severity": "error", "target": where,
                            "message": f"应以 {m['frame']} 对齐安装接口，实际用 {c.place.align}",
                            "fix": f"place.align = {m['frame']!r}"})
            elif ref != m["item_ref"] and "?" in (ref + m["item_ref"]):
                out.append({"rule": "A003", "severity": "warning", "target": where,
                            "message": f"接口按 {m['item_ref']} 开孔，装配件参数为 {ref}（孔数/孔位可能不同）",
                            "fix": "两处参数保持一致"})
        elif src.interface_frame and c.place.align == src.interface_frame and tgt.kind == "part":
            out.append({"rule": "A004", "severity": "warning", "target": where,
                        "message": f"{c.source} 装在 {tgt_id}.{tgt_ref}，该处没有按接口开孔（mount），孔位未经校验",
                        "fix": f"在 {tgt_id} 中用 mount 特征（item={c.source.partition(':')[2]}）生成安装孔"})
    return out


def solid_boxes(inst: "Instance") -> list[tuple[Box, tuple[float, float, float, float] | None]]:
    """装配消隐用的实体块（装配坐标）：回转件每段一个包围盒（带段参数），其余为整体包围盒。"""
    if not inst.source.revolve:
        return [(inst.world_bbox, None)]
    out = []
    for seg in inst.source.revolve:
        z0, z1, do, _ = seg
        r = do / 2
        out.append((world_box(inst.transform, Box(-r, r, -r, r, z0, z1)), seg))
    return out
