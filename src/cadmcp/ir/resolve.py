"""把 PartSpec 解析成具体数值几何（与 CAD 无关）。

输出给：规则检查(rules)、出图规划(detailing)、Mock 适配器，以及真实适配器
（真实适配器用解析值建特征，同时把 spec.parameters 写成全局变量/关系式保持参数化）。
体积/质量是解析估算，真实 CAD 的测量值以 CAD 为准，二者偏差可用于自检。
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from typing import Any

from .. import materials, standards
from ..errors import CAPABILITY_UNSUPPORTED, SPEC_INVALID, CadError
from ..expr import evaluate, names_in, resolve_parameters
from .common import FACE_NORMAL, REF_PREFIXES, Circle, Polygon, Rect, Slot
from .part import (GEOTOL_SYMBOL, CircularPattern, EdgeFinish, Mount, ExtrudeBase, GridPattern, Groove, Hole, Keyway, PartSpec, Pocket, ShaftGear,
                   ShaftSpline, ShaftThread,
                   SheetMetalBase, ShaftBase, Boss, WeldmentBase)
from .sheet_metal_tray import TrayPlan, plan_tray
from .weldment import plate_hole_frame, resolve_weldment


MIN_SHAFT_BORE_WALL_MM = 1.0


@dataclass
class Box:
    xmin: float
    xmax: float
    ymin: float
    ymax: float
    zmin: float
    zmax: float

    @property
    def size(self) -> tuple[float, float, float]:
        return (self.xmax - self.xmin, self.ymax - self.ymin, self.zmax - self.zmin)

    def extent(self, face: str) -> float:
        """沿某面法向的厚度（通孔深度）。"""
        ax = [abs(c) for c in FACE_NORMAL[face]].index(1)
        return self.size[ax]


@dataclass
class ResolvedProfile:
    shape: str
    area: float
    bbox2d: tuple[float, float, float, float]  # umin, umax, vmin, vmax
    outline: list[tuple[float, float]]  # 用于边距计算的多边形（圆/槽为近似）
    perimeter: float
    data: dict[str, Any]

    def drawn(self) -> list[tuple[float, float]]:
        """画图用轮廓：矩形带 corner_radius 时四角为圆弧（outline 仍是直角多边形，供边距计算）。"""
        r = float(self.data.get("corner_radius") or 0.0) if self.shape == "rect" else 0.0
        if r <= 0:
            return self.outline
        u0, u1, v0, v1 = self.bbox2d
        pts = []
        for cu, cv, a0 in ((u0 + r, v0 + r, 180), (u1 - r, v0 + r, 270), (u1 - r, v1 - r, 0), (u0 + r, v1 - r, 90)):
            pts += [(cu + r * math.cos(math.radians(a0 + 10 * k)), cv + r * math.sin(math.radians(a0 + 10 * k)))
                    for k in range(10)]
        return pts


@dataclass
class HoleInstance:
    group: str
    index: int
    face: str
    uv: tuple[float, float]
    xyz: tuple[float, float, float]
    normal: tuple[int, int, int]


@dataclass
class ResolvedHole:
    name: str
    face: str
    type: str
    size_label: str
    nominal: float  # 公称直径（螺纹/螺钉），简单孔 = 孔径
    drill: float  # 实际钻孔直径
    max_dia: float  # 沉孔/沉头最大直径
    depth: float
    through: bool
    thread_depth: float | None
    cbore: tuple[float, float] | None
    csink: float | None
    tolerance: str | None
    instances: list[HoleInstance]
    callout: str
    circular: dict[str, float] | None = None  # {center_u, center_v, pcd, count, start_angle}
    slot: dict[str, float] | None = None  # {width, length(中心距), angle}
    at: float | None = None
    flat_uv: list[tuple[float, float]] | None = None  # 钣金：各孔在展开图上的位置
    plate_box: "Box | None" = None  # 焊接件：孔所在焊接板的包围盒（孔边距按板算）
    diameter_tolerance: tuple[float, float] | None = None  # lower, upper (mm)
    drill_point_depth: float = 0.0  # cone length beyond the cylindrical depth (mm)
    drill_point_exit_depth: float | None = None  # distance to the opposite face, only for intentional breakthrough
    sheet_base_box: Box | None = None  # 折弯件底板孔的局部板料，保留 at 区分显式指定的加工面

    counterbore_depth_tolerance: tuple[float, float] | None = None
    thread_depth_tolerance: tuple[float, float] | None = None
    pilot_depth_tolerance: tuple[float, float] | None = None
    intermediate_recesses: tuple[tuple[float, float], ...] = ()

    @property
    def drill_point_exit_radius(self) -> float:
        if self.drill_point_exit_depth is None:
            return 0.0
        return self.drill / 2 * (1 - (self.drill_point_exit_depth - self.depth) / self.drill_point_depth)

    @property
    def plain_through_hole(self) -> bool:
        return (self.type == "simple" and self.through and self.diameter_tolerance is None
                and not (self.tolerance or self.csink or self.cbore))

    def capsule(self, inst: "HoleInstance") -> tuple[tuple[float, float], tuple[float, float], float]:
        """孔在面内的形状：线段两端点 + 半径（圆孔两端点重合）。用于边距/孔距计算。"""
        if self.slot:
            a = math.radians(self.slot["angle"])
            dx, dy = self.slot["length"] / 2 * math.cos(a), self.slot["length"] / 2 * math.sin(a)
            u, v = inst.uv
            return (u - dx, v - dy), (u + dx, v + dy), self.slot["width"] / 2
        return inst.uv, inst.uv, self.max_dia / 2


@dataclass
class ResolvedRef:
    name: str
    kind: str
    origin: tuple[float, float, float]
    rotate: tuple[float, float, float] = (0.0, 0.0, 0.0)
    direction: tuple[float, float, float] | None = None
    auto: bool = False


def _shaft_feature_callout(f: dict) -> str:
    """模型摘要里的轴段特征说明：齿轮段没有孔/槽那样的标注文字，写模数与齿数。"""
    if f.get("callout"):
        return f["callout"]
    if f.get("kind") == "gear":
        return f"齿轮 m={f['m']:g} z={f['z']}"
    return str(f.get("kind", ""))


@dataclass
class ResolvedPart:
    name: str
    part_no: str
    title: str
    material: str
    density: float
    category: str
    surface_treatment: str | None
    base_type: str
    parameters: dict[str, float]
    bbox: Box
    volume_mm3: float
    mass_kg: float
    thickness: float | None
    profile: ResolvedProfile | None
    holes: list[ResolvedHole]
    pockets: list[dict[str, Any]]
    bosses: list[dict[str, Any]]
    finishes: list[dict[str, Any]]
    references: dict[str, ResolvedRef]
    bevel_finish_losses_mm3: dict[str, float] = field(default_factory=dict)
    flat_pattern: tuple[float, float] | None = None
    bends: list[dict[str, Any]] = field(default_factory=list)
    shaft_steps: list[tuple[float, float]] = field(default_factory=list)
    shaft_end_tapers: dict[str, tuple[float, float]] = field(default_factory=dict)  # side → (length, end diameter)
    properties: dict[str, str] = field(default_factory=dict)
    shaft_tolerances: list[str | None] = field(default_factory=list)
    shaft_diameter_deviations: dict[int, tuple[float, float]] = field(default_factory=dict)
    shaft_chamfer: float = 0.0
    shoulder_fillets: list[dict[str, Any]] = field(default_factory=list)  # 轴肩圆角 {z, r 小端半径, R, step 小端段号}
    flange_holes: list[dict[str, Any]] = field(default_factory=list)  # 法兰均布孔 {name, step, z0, z1, count, pcd, d, angles, pts, callout}
    cross_holes: list[dict[str, Any]] = field(default_factory=list)  # 径向横孔 {name, step, z, d, hole, through, depth, drill, thread, callout}
    end_holes: list[dict[str, Any]] = field(default_factory=list)  # 轴端螺孔 {name, side, size, d, d1, tap, depth, drill, z0, z1, callout}
    shaft_bores: list[dict[str, Any]] = field(default_factory=list)  # 内孔 {name, z0, z1, d, tol, side, through}
    center_holes: list[dict[str, Any]] = field(default_factory=list)  # 轴端中心孔 {end: start|end, type, d, D, l1, code, keep}
    shaft_features: list[dict[str, Any]] = field(default_factory=list)  # keyway / groove
    datums: list[dict[str, Any]] = field(default_factory=list)
    geotols: list[dict[str, Any]] = field(default_factory=list)
    roughness: list[dict[str, Any]] = field(default_factory=list)
    mounts: list[dict[str, Any]] = field(default_factory=list)
    flat_box: tuple[float, float, float, float] | None = None  # 展开图范围 (u0, u1, v0, v1)
    tray: TrayPlan | None = None
    weld_bodies: list[dict[str, Any]] = field(default_factory=list)  # 焊接件：杆件/板件
    welds: list[dict[str, Any]] = field(default_factory=list)
    cut_list: list[dict[str, Any]] = field(default_factory=list)
    weld_findings: list[dict[str, Any]] = field(default_factory=list)
    weld_options: dict[str, Any] = field(default_factory=dict)
    gear: dict[str, Any] | None = None  # 齿轮：geometry() + 精度、齿顶圆公差、齿面 Ra
    casting: dict[str, Any] = field(default_factory=dict)  # 铸件：工艺参数、技术要求、是否毛坯
    heat: dict[str, Any] = field(default_factory=dict)  # 热处理 {text: 整体, local: [{step, z0, z1, text}]}

    cylinder_seat: dict[str, Any] | None = None
    tube_stock: bool = False

    def step_z(self, i: int) -> tuple[float, float]:
        z0 = sum(L for L, _ in self.shaft_steps[:i])
        return z0, z0 + self.shaft_steps[i][0]

    def taper_radius(self, z: float, radius: float) -> float:
        total = self.bbox.zmax
        for side, (length, diameter) in self.shaft_end_tapers.items():
            distance = z if side == "start" else total - z
            if distance < length:
                return (diameter / 2) + (radius - diameter / 2) * max(distance, 0.0) / length
        return radius

    def summary(self) -> dict[str, Any]:
        sx, sy, sz = self.bbox.size
        holes = [{"name": h.name, "count": len(h.instances), "callout": h.callout} for h in self.holes]
        if self.tray and self.tray.hole_centers:
            count, diameter = len(self.tray.hole_centers), self.tray.hole_diameter
            holes.append({"name": "EndClearanceHoles", "count": count, "callout": f"{count}×Φ{diameter:g} 通"})
        return {
            "name": self.name, "part_no": self.part_no, "title": self.title,
            "material": self.material, "density_kg_m3": self.density, "base": self.base_type,
            "bbox_mm": [round(sx, 3), round(sy, 3), round(sz, 3)],
            "mass_kg": round(self.mass_kg, 4),
            "holes": holes,
            "references": sorted(self.references),
            "parameters": self.parameters,
            **({"shaft_end_tapers": {side: {"length_mm": length, "end_diameter_mm": diameter}
                                     for side, (length, diameter) in self.shaft_end_tapers.items()}}
               if self.shaft_end_tapers else {}),
            **({"flat_pattern_mm": [round(v, 2) for v in self.flat_pattern]} if self.flat_pattern else {}),
            **({"shaft_features": [{"name": f["name"], "callout": _shaft_feature_callout(f)} for f in self.shaft_features]}
               if self.shaft_features else {}),
            **({"cut_list": [{k: v for k, v in r.items() if k != "unit_area_mm2"} for r in self.cut_list],
                "welds": {"count": len(self.welds), "total_length_mm": round(sum(w["length"] for w in self.welds)),
                          "sizes": sorted({w["size"] for w in self.welds})}} if self.weld_bodies else {}),
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _fmt(v: float) -> str:
    return f"{v:g}" if abs(v - round(v)) > 1e-9 else str(int(round(v)))


# ---------------- profiles ----------------
def _gear_profile(gs, circle: ResolvedProfile, ev) -> tuple[ResolvedProfile, dict[str, Any]]:
    """齿轮：底圆直径须等于齿顶圆；轮廓换成整圈渐开线齿廓折线（建模与质量用）。"""
    from .. import gear as G
    m, z, x = ev(gs.module), gs.teeth, ev(gs.shift)
    g = G.geometry(m, z, ev(gs.pressure_angle), x)
    d = circle.data["diameter"]
    if abs(d - g["da"]) > 0.01:
        raise CadError(SPEC_INVALID, f"gear: base circle diameter {d:g} ≠ tip diameter da = m(z+2+2x) = {g['da']:g}")
    cx, cy = circle.data["center"]
    if abs(cx) > 1e-9 or abs(cy) > 1e-9:
        raise CadError(SPEC_INVALID, "gear: base circle must be centred at the origin")
    pts = G.outline(m, z, g["alpha"], x)
    per = sum(math.dist(a, b) for a, b in zip(pts, pts[1:] + pts[:1]))
    prof = ResolvedProfile("polygon", G.polygon_area(pts), circle.bbox2d, pts, per, {"points": [list(p) for p in pts]})
    g.update({"accuracy": gs.accuracy, "tip_tolerance": gs.tip_tolerance, "flank_ra": ev(gs.flank_ra), "mate": gs.mate,
              "blank_runout": G.blank_runout(g["d"], gs.accuracy) if gs.blank_tolerances else None})
    return prof, g


def resolve_profile(p, ev) -> ResolvedProfile:
    if isinstance(p, Rect):
        w, h, r = ev(p.width), ev(p.height), ev(p.corner_radius)
        cx, cy = ev(p.center[0]), ev(p.center[1])
        if w <= 0 or h <= 0:
            raise CadError(SPEC_INVALID, f"rect size must be > 0 (got {w}×{h})")
        if r * 2 > min(w, h) + 1e-9:
            raise CadError(SPEC_INVALID, f"corner_radius {r} too large for {w}×{h}")
        outline = [(cx - w / 2, cy - h / 2), (cx + w / 2, cy - h / 2), (cx + w / 2, cy + h / 2), (cx - w / 2, cy + h / 2)]
        return ResolvedProfile("rect", w * h - (4 - math.pi) * r * r, (cx - w / 2, cx + w / 2, cy - h / 2, cy + h / 2),
                               outline, 2 * (w + h) - 8 * r + 2 * math.pi * r,
                               {"width": w, "height": h, "center": (cx, cy), "corner_radius": r})
    if isinstance(p, Circle):
        d = ev(p.diameter)
        cx, cy = ev(p.center[0]), ev(p.center[1])
        if d <= 0:
            raise CadError(SPEC_INVALID, "circle diameter must be > 0")
        n = 48
        outline = [(cx + d / 2 * math.cos(2 * math.pi * i / n), cy + d / 2 * math.sin(2 * math.pi * i / n)) for i in range(n)]
        return ResolvedProfile("circle", math.pi * d * d / 4, (cx - d / 2, cx + d / 2, cy - d / 2, cy + d / 2),
                               outline, math.pi * d, {"diameter": d, "center": (cx, cy)})
    if isinstance(p, Slot):
        L, W, a = ev(p.length), ev(p.width), math.radians(ev(p.angle))
        cx, cy = ev(p.center[0]), ev(p.center[1])
        if L < W or W <= 0:
            raise CadError(SPEC_INVALID, f"slot length {L} must be ≥ width {W} > 0")
        hx, hy = (L - W) / 2 * math.cos(a), (L - W) / 2 * math.sin(a)
        ends = [(cx - hx, cy - hy), (cx + hx, cy + hy)]
        bb = (min(e[0] for e in ends) - W / 2, max(e[0] for e in ends) + W / 2,
              min(e[1] for e in ends) - W / 2, max(e[1] for e in ends) + W / 2)
        nx, ny = -math.sin(a) * W / 2, math.cos(a) * W / 2
        outline = [(ends[0][0] - nx, ends[0][1] - ny), (ends[1][0] - nx, ends[1][1] - ny),
                   (ends[1][0] + nx, ends[1][1] + ny), (ends[0][0] + nx, ends[0][1] + ny)]
        return ResolvedProfile("slot", (L - W) * W + math.pi * W * W / 4, bb, outline, 2 * (L - W) + math.pi * W,
                               {"length": L, "width": W, "center": (cx, cy), "angle": math.degrees(a)})
    if isinstance(p, Polygon):
        pts = [(ev(x), ev(y)) for x, y in p.points]
        area2 = sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1] for i in range(len(pts)))
        if abs(area2) < 1e-9:
            raise CadError(SPEC_INVALID, "polygon has zero area")
        per = sum(math.dist(pts[i], pts[(i + 1) % len(pts)]) for i in range(len(pts)))
        xs, ys = [q[0] for q in pts], [q[1] for q in pts]
        return ResolvedProfile("polygon", abs(area2) / 2, (min(xs), max(xs), min(ys), max(ys)), pts, per, {"points": pts})
    raise CadError(SPEC_INVALID, f"unknown profile {p!r}")


def point_in_polygon(pt: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    x, y = pt
    inside = False
    for i in range(len(poly)):
        (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % len(poly)]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def dist_to_outline(pt: tuple[float, float], poly: list[tuple[float, float]]) -> float:
    """到轮廓的有符号距离：内部为正。"""
    best = math.inf
    for i in range(len(poly)):
        (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % len(poly)]
        dx, dy = x2 - x1, y2 - y1
        L2 = dx * dx + dy * dy
        t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((pt[0] - x1) * dx + (pt[1] - y1) * dy) / L2))
        best = min(best, math.dist(pt, (x1 + t * dx, y1 + t * dy)))
    return best if point_in_polygon(pt, poly) else -best


def polygon_fillet_geometry(points, corner, radius):
    """Return the arc midpoint and the two tangent points of a rounded corner."""
    index = next((i for i, point in enumerate(points) if math.dist(point, corner) <= 1e-7), None)
    if index is None:
        return None
    previous, following = points[index - 1], points[(index + 1) % len(points)]
    vectors = [(point[0] - corner[0], point[1] - corner[1]) for point in (previous, following)]
    lengths = [math.hypot(*vector) for vector in vectors]
    if min(lengths) <= 1e-7:
        return None
    (ax, ay), (bx, by) = [(x / length, y / length) for (x, y), length in zip(vectors, lengths, strict=True)]
    dot = ax * bx + ay * by
    if abs(dot) >= 1 - 1e-10:
        return None
    sin_half = math.sqrt((1 - dot) / 2)
    tangent_run = radius * math.sqrt((1 + dot) / 2) / sin_half
    if tangent_run >= min(lengths):
        return None
    dx, dy = ax + bx, ay + by
    scale = radius * (1 / sin_half - 1) / math.hypot(dx, dy)
    arc = (corner[0] + dx * scale, corner[1] + dy * scale)
    tangencies = ((corner[0] + ax * tangent_run, corner[1] + ay * tangent_run),
                  (corner[0] + bx * tangent_run, corner[1] + by * tangent_run))
    return arc, tangencies


# ---------------- face mapping ----------------
def face_plane(face: str, box: Box, at: float | None = None) -> float:
    """面所在平面在法向轴上的坐标；at 指定非外表面（台阶面、L 形内侧面）。"""
    if at is not None:
        return at
    return {"top": box.zmax, "bottom": box.zmin, "front": box.ymin, "back": box.ymax,
            "left": box.xmin, "right": box.xmax}[face]


def face_depth(face: str, box: Box, at: float | None = None) -> float:
    """从该面沿法向反方向穿透整个零件的深度（通孔深度）。"""
    c = face_plane(face, box, at)
    return {"top": c - box.zmin, "bottom": box.zmax - c, "front": box.ymax - c, "back": c - box.ymin,
            "left": box.xmax - c, "right": c - box.xmin}[face]


def face_point(face: str, uv: tuple[float, float], box: Box, at: float | None = None) -> tuple[float, float, float]:
    u, v = uv
    c = face_plane(face, box, at)
    return {
        "top": (u, v, c), "bottom": (u, v, c),
        "front": (u, c, v), "back": (u, c, v),
        "left": (c, u, v), "right": (c, u, v),
    }[face]


SIDE_AXIS = {"front": (1, -1), "back": (1, 1), "left": (0, -1), "right": (0, 1)}  # (截面中法向轴 0=x 1=y, 方向)


def profile_chord(outline: list[tuple[float, float]], face: str, u: float, plane: float) -> float | None:
    """挤出件侧面上的孔：沿法向从面向内，穿过实体的长度（截面多边形与直线求交）。"""
    ax, sgn = SIDE_AXIS[face]
    hits = []
    for i in range(len(outline)):
        a, b = outline[i], outline[(i + 1) % len(outline)]
        ua, ub = a[1 - ax], b[1 - ax]
        if (ua > u) != (ub > u):
            t = (u - ua) / (ub - ua)
            hits.append(a[ax] + t * (b[ax] - a[ax]))
    hits.sort()
    for k in range(0, len(hits) - 1, 2):
        lo, hi = hits[k], hits[k + 1]
        if sgn > 0 and abs(hi - plane) < 1e-6:
            return hi - lo
        if sgn < 0 and abs(lo - plane) < 1e-6:
            return hi - lo
    return None


def side_face_range(outline: list[tuple[float, float]], face: str, plane: float) -> tuple[float, float] | None:
    """侧面在截面上的真实范围（与该平面共线的轮廓边的并集范围）。"""
    ax, _ = SIDE_AXIS[face]
    us = []
    for i in range(len(outline)):
        a, b = outline[i], outline[(i + 1) % len(outline)]
        if abs(a[ax] - plane) < 1e-6 and abs(b[ax] - plane) < 1e-6:
            us += [a[1 - ax], b[1 - ax]]
    return (min(us), max(us)) if us else None


def face_outline(face: str, box: Box, profile: ResolvedProfile | None,
                 at: float | None = None, extrude: bool = False) -> list[tuple[float, float]]:
    if face in ("top", "bottom") and profile is not None:
        return profile.outline
    if extrude and profile is not None and profile.shape == "polygon" and face in SIDE_AXIS:
        rng = side_face_range(profile.outline, face, face_plane(face, box, at))
        if rng:
            return [(rng[0], box.zmin), (rng[1], box.zmin), (rng[1], box.zmax), (rng[0], box.zmax)]
    if face in ("front", "back"):
        a, b, c, d = box.xmin, box.xmax, box.zmin, box.zmax
    elif face in ("left", "right"):
        a, b, c, d = box.ymin, box.ymax, box.zmin, box.zmax
    else:
        a, b, c, d = box.xmin, box.xmax, box.ymin, box.ymax
    return [(a, c), (b, c), (b, d), (a, d)]


# ---------------- holes ----------------
def _positions(h: Hole, ev, *, overrides: bool = True) -> list[tuple[float, float]]:
    pts = [(ev(x), ev(y)) for x, y in h.positions]
    pat = h.pattern
    if isinstance(pat, GridPattern):
        nx, ny = int(round(ev(pat.nx))), int(round(ev(pat.ny)))
        if nx < 1 or ny < 1:
            raise CadError(SPEC_INVALID, f"hole {h.name}: grid counts must be ≥ 1")
        ox, oy, dx, dy = ev(pat.origin[0]), ev(pat.origin[1]), ev(pat.dx), ev(pat.dy)
        pts += [(ox + i * dx, oy + j * dy) for j in range(ny) for i in range(nx)]
    elif isinstance(pat, CircularPattern):
        n = int(round(ev(pat.count)))
        cx, cy, r, a0 = ev(pat.center[0]), ev(pat.center[1]), ev(pat.radius), ev(pat.start_angle)
        pts += [(cx + r * math.cos(math.radians(a0 + 360 * i / n)), cy + r * math.sin(math.radians(a0 + 360 * i / n)))
                for i in range(n)]
    if overrides:
        for index, (x, y) in h.position_overrides.items():
            if index > len(pts):
                raise CadError(SPEC_INVALID, f"hole {h.name}: position override {index} exceeds its {len(pts)} instances")
            base_x, base_y = pts[index - 1]
            pts[index - 1] = (base_x if x is None else ev(x), base_y if y is None else ev(y))
    return pts


def expand_mount(m: Mount, ev) -> tuple[list[Hole], dict[str, Any]]:
    """把安装接口展开成孔特征（坐标在面内 uv，已旋转平移）。"""
    from ..library import Library
    lib = Library.default()
    code = m.item.partition("?")[0]
    raw = lib.items.get(code)
    if raw is None:
        raise CadError(SPEC_INVALID, f"mount {m.name}: library item {code!r} not found", hint="用 cad_search_library 查询")
    if "mount" not in raw:
        raise CadError(SPEC_INVALID, f"mount {m.name}: {code} has no registered mounting interface",
                       hint="在 library.yaml 中为该件登记 mount（frame/screw/holes/pilot）")
    lp = lib.get(m.item)
    mi = raw["mount"]
    lev = lambda v: evaluate(v, lp.parameters)  # noqa: E731
    cx, cy, rot = ev(m.center[0]), ev(m.center[1]), ev(m.rotate)
    ca, sa = math.cos(math.radians(rot)), math.sin(math.radians(rot))
    if m.face == "bottom":  # 底面从下方看，面内 x 镜像
        sa = -sa

    def tr(x, y):
        return [round(cx + ca * x - sa * y, 6), round(cy + sa * x + ca * y, 6)]

    holes_spec = mi["holes"]
    common = {"face": m.face, "size": mi["screw"], "type": m.screw_hole}
    if m.screw_hole == "tapped":
        common.update(depth=m.depth, thread_depth=m.thread_depth)
    if holes_spec.get("kind") == "circular":
        r, n, a0 = lev(holes_spec["radius"]), lev(holes_spec["count"]), lev(holes_spec.get("start_angle", 0))
        screw = Hole(name=f"{m.name}_Screw", pattern=CircularPattern(center=tuple(tr(0, 0)), radius=r, count=n,
                                                                     start_angle=a0 + (rot if m.face == "top" else -rot)),
                     **common)
    elif holes_spec.get("kind") == "linear":
        n = int(lev(holes_spec["count"]))
        s0, pitch = lev(holes_spec.get("start", 0)), lev(holes_spec["pitch"])
        screw = Hole(name=f"{m.name}_Screw", positions=[tr(s0 + i * pitch, 0) for i in range(n)], **common)
    else:
        screw = Hole(name=f"{m.name}_Screw", positions=[tr(lev(x), lev(y)) for x, y in holes_spec["positions"]], **common)
    out = [screw]
    if m.pilot and mi.get("pilot"):
        out.append(Hole(name=f"{m.name}_Pilot", face=m.face, type="simple", size=lev(mi["pilot"]),
                        tolerance=mi.get("pilot_tolerance"), positions=[tr(0, 0)]))
    info = {"name": m.name, "item": code, "item_ref": m.item, "frame": mi["frame"], "face": m.face,
            "center": (cx, cy), "rotate": rot, "screw": mi["screw"]}
    return out, info


def _depth_limits(tolerance, ev, nominal, name):
    if tolerance is None:
        return None, ""
    low, high = ev(tolerance.lower), ev(tolerance.upper)
    if not (math.isfinite(low) and math.isfinite(high) and low < high and nominal + low > 0):
        raise CadError(SPEC_INVALID, f"hole {name}: invalid blind depth limits")
    up, lo = (format(Decimal(str(v)).normalize(), "+f") if v else "0" for v in (high, low))
    return (low, high), (f" ±{up[1:]}" if low == -high else f" ({up}/{lo})")


def resolve_hole(h: Hole, ev, box: Box, section: list[tuple[float, float]] | None = None) -> ResolvedHole:
    through = h.depth == "through"
    at = ev(h.at) if h.at is not None else None
    extent = face_depth(h.face, box, at)
    if through and section is not None and h.face in SIDE_AXIS:
        uvs0 = _positions(h, ev)
        chords = [profile_chord(section, h.face, uv[0], face_plane(h.face, box, at)) for uv in uvs0]
        if chords and all(c is not None for c in chords):
            extent = max(chords)
    depth = extent if through else ev(h.depth)
    size = h.size
    cbore = csink = None
    thread_depth = None
    slot = None
    if h.type == "slot":
        w = standards.clearance(size) if isinstance(size, str) and standards.is_metric(size) else ev(size)
        L = ev(h.slot_length)
        if L <= 0 or w <= 0:
            raise CadError(SPEC_INVALID, f"slot {h.name}: width and slot_length must be > 0")
        slot = {"width": w, "length": L, "angle": ev(h.slot_angle)}
        nominal = drill = maxd = w
        label = f"腰型孔 宽{_fmt(w)} 中心距{_fmt(L)}"
    elif h.type == "simple":
        d = ev(size) if not isinstance(size, str) or not standards.is_metric(size) else standards.clearance(size)
        nominal = drill = maxd = d
        label = f"Φ{_fmt(d)}{h.tolerance or ''}"
    else:
        explicit_pilot = h.has_explicit_pilot()
        if h.type == "tapped":
            nominal, drill, label = standards.tapped_size(size)
            thread_depth = ev(h.thread_depth) if h.thread_depth is not None else (depth if through else None)
            if thread_depth is None:
                thread_depth = depth - 0.5 * nominal
            # The drill point adds no full-diameter wall for a thread.
            if not through and not 0 < thread_depth <= depth:
                raise CadError(SPEC_INVALID, f"hole {h.name}: blind thread depth must be positive and "
                               "cannot exceed the straight pilot depth")
        else:
            drill = ev(size) if explicit_pilot else standards.clearance(size)
            nominal = drill if explicit_pilot else float(size[1:])
            if explicit_pilot and (not math.isfinite(nominal) or nominal <= 0 or h.counterbore is None):
                raise CadError(SPEC_INVALID, f"hole {h.name}: expected a positive pilot and explicit counterbore dimensions")
            label = f"Φ{_fmt(drill)}"
        maxd = drill
        if h.type == "counterbore":
            if h.counterbore is None:
                cbore = standards.counterbore(size)
            else:
                diameter, recess_depth = ev(h.counterbore.diameter), ev(h.counterbore.depth)
                if not math.isfinite(diameter) or diameter <= drill or not 0 < recess_depth < depth:
                    raise CadError(SPEC_INVALID, f"hole {h.name}: counterbore must exceed the drill diameter and stay within the hole depth")
                cbore = diameter, recess_depth
            maxd = cbore[0]
        elif h.type == "countersink":
            csink = standards.countersink(size)
            maxd = csink
    if depth <= 0:
        raise CadError(SPEC_INVALID, f"hole {h.name}: depth must be > 0")
    point_depth = 0.0
    exit_depth = None
    if h.drill_point_angle is not None:
        angle = ev(h.drill_point_angle)
        if not 0 < angle < 180:
            raise CadError(SPEC_INVALID, f"hole {h.name}: drill point angle must be between 0 and 180 degrees")
        if slot:
            label += f" V底{_fmt(angle)}°"
        point_depth = drill / (2 * math.tan(math.radians(angle / 2)))
        if h.drill_point_breakthrough:
            if not depth < extent < depth + point_depth:
                raise CadError(SPEC_INVALID, f"hole {h.name}: only the drill point must cross the opposite face")
            exit_depth = extent
        elif depth + point_depth >= extent:
            raise CadError(SPEC_INVALID, f"hole {h.name}: drill point must stay inside the blind depth")
    uvs = _positions(h, ev)
    n = len(uvs)
    insts = [HoleInstance(h.name, i, h.face, uv, face_point(h.face, uv, box, at), FACE_NORMAL[h.face]) for i, uv in enumerate(uvs)]
    prefix = f"{n}×" if n > 1 else ""
    depth_txt = "通" if through else f"↧{_fmt(depth)}"
    thread_limits = pilot_limits = None
    if exit_depth is not None and h.type == "simple" and h.pilot_depth_tolerance is not None:
        pilot_limits, text = _depth_limits(h.pilot_depth_tolerance, ev, depth, h.name)
        if depth + pilot_limits[1] >= extent or depth + pilot_limits[0] + point_depth <= extent:
            raise CadError(SPEC_INVALID, f"hole {h.name}: depth limits must preserve point-only breakthrough")
        depth_txt += text
    if h.type == "tapped":
        thread_label = f"{prefix}{label}-{h.tolerance or '6H'}"
        callout = f"{thread_label} ↧{_fmt(thread_depth)}" if not through else f"{thread_label} 通"
        if through and abs(thread_depth-depth) > 1e-6:
            if not 0 < thread_depth < depth:
                raise CadError(SPEC_INVALID, f"hole {h.name}: invalid partial thread depth in a through pilot")
            callout = f"{thread_label} ↧{_fmt(thread_depth)} 底孔Φ{_fmt(drill)} 通"
        if not through:
            thread_limits, thread_text = _depth_limits(h.thread_depth_tolerance, ev, thread_depth, h.name)
            pilot_limits, pilot_text = _depth_limits(h.pilot_depth_tolerance, ev, depth, h.name)
            if thread_limits or pilot_limits:
                deepest = Decimal(str(thread_depth)) + Decimal(str((thread_limits or (0, 0))[1]))
                shallowest = Decimal(str(depth)) + Decimal(str((pilot_limits or (0, 0))[0]))
                if deepest > shallowest:
                    raise CadError(SPEC_INVALID, f"hole {h.name}: deepest thread exceeds shallowest pilot")
                if depth + max(0, (pilot_limits or (0, 0))[1]) + point_depth >= extent:
                    raise CadError(SPEC_INVALID, f"hole {h.name}: deepest blind pilot reaches opposite face")
            callout += f"{thread_text} 底孔Φ{_fmt(drill)}↧{_fmt(depth)}{pilot_text}"
    elif h.type == "counterbore":
        callout = f"{prefix}Φ{_fmt(drill)} {depth_txt} ⌴Φ{_fmt(cbore[0])}↧{_fmt(cbore[1])}"
    elif h.type == "countersink":
        callout = f"{prefix}Φ{_fmt(drill)} {depth_txt} ⌵Φ{_fmt(csink)}×90°"
    else:
        callout = f"{prefix}{label} {depth_txt}"
    recess_limits = None
    if h.counterbore is not None and h.counterbore.depth_tolerance is not None:
        tol = h.counterbore.depth_tolerance
        low, high = ev(tol.lower), ev(tol.upper)
        if not (math.isfinite(low) and math.isfinite(high) and low < high
                and 0 < cbore[1] + low and cbore[1] + high < depth):
            raise CadError(SPEC_INVALID, f"hole {h.name}: invalid counterbore depth limits")
        recess_limits = low, high
        up, lo = (format(Decimal(f"{v:.15g}"), "+f") if v else "0" for v in (high, low))
        callout += f" ±{up[1:]}" if low == -high else f" ({up}/{lo})"
    diameter_tolerance = None
    if h.diameter_tolerance is not None:
        lower, upper = ev(h.diameter_tolerance.lower), ev(h.diameter_tolerance.upper)
        if not (math.isfinite(lower) and math.isfinite(upper) and lower <= upper and drill + lower > 0):
            raise CadError(SPEC_INVALID, f"hole {h.name}: invalid diameter limits")
        diameter_tolerance = lower, upper
        up, lo = (format(Decimal(f"{value:.15g}"), "+f") if value else "0" for value in (upper, lower))
        callout = f"{prefix}{label}({up}/{lo}) {depth_txt}"
    if h.chamfer is not None:  # 孔口倒角 = 90° 锥口，复用沉头孔几何（csink 为锥口大径）
        c = ev(h.chamfer)
        if c <= 0:
            raise CadError(SPEC_INVALID, f"hole {h.name}: chamfer must be > 0")
        csink = (nominal if h.type == "tapped" else drill) + 2 * c
        maxd = max(maxd, csink)
        callout += f" 孔口C{_fmt(c)}"
    levels = []
    if h.counterbore and h.counterbore.intermediate:
        previous, floor = cbore
        if recess_limits:
            floor = max(floor, floor + recess_limits[1])
        if not math.isfinite(depth):
            raise CadError(SPEC_INVALID, f"hole {h.name}: invalid pilot depth")
        for level in h.counterbore.intermediate:
            diameter, reach = ev(level.diameter), ev(level.depth)
            if not (drill < diameter < previous and floor < reach < depth):
                raise CadError(SPEC_INVALID, f"hole {h.name}: intermediate diameters must decrease and depths increase")
            levels.append((diameter, reach))
            callout += f" ⌴Φ{_fmt(diameter)}↧{_fmt(reach)}"
            previous, floor = diameter, reach
    if h.type == "counterbore" and point_depth:
        callout += f" 钻尖{_fmt(angle)}°"
    if exit_depth is not None:
        callout += f" {_fmt(angle)}°钻尖穿出"
    circ = None
    if (isinstance(h.pattern, CircularPattern) and not h.positions
            and (not h.position_overrides or uvs == _positions(h, ev, overrides=False))):
        circ = {"center_u": ev(h.pattern.center[0]), "center_v": ev(h.pattern.center[1]),
                "pcd": 2 * ev(h.pattern.radius), "count": len(uvs), "start_angle": ev(h.pattern.start_angle)}
        callout += " 均布"
    return ResolvedHole(h.name, h.face, h.type, label, nominal, drill, maxd, depth, through, thread_depth,
                        cbore, csink, h.tolerance, insts, callout, circ, slot, at,
                        diameter_tolerance=diameter_tolerance, counterbore_depth_tolerance=recess_limits,
                        thread_depth_tolerance=thread_limits, pilot_depth_tolerance=pilot_limits,
                        intermediate_recesses=tuple(levels), drill_point_depth=point_depth,
                        drill_point_exit_depth=exit_depth)


def _sheet_hole(rh: ResolvedHole, bends: list[dict[str, Any]], t: float, box: Box) -> None:
    """钣金孔：翻边上的通孔只穿板厚；计算展开图位置（外形尺寸法：距虚拟尖角 z 处 → 展开坐标）。"""
    by_edge = {b["edge"]: b for b in bends}
    if rh.through:  # 通孔只穿板厚（否则按含翻边的包围盒高度算孔深，体积被多扣）
        rh.depth = t
    if rh.face in ("top", "bottom"):
        rh.flat_uv = [(i.xyz[0], i.xyz[1]) for i in rh.instances]
        return
    b = by_edge.get(rh.face)
    if b is None:
        raise CadError(SPEC_INVALID, f"hole {rh.name}: sheet metal has no flange on {rh.face}",
                       hint=f"翻边所在边：{sorted(by_edge)}")
    ossb = (b["radius"] + t) * math.tan(math.radians(b["angle"]) / 2)
    ba = b["bend_allowance"]
    flat = []
    for i in rh.instances:
        x, y, z = i.xyz
        h = z if b["direction"] == "up" else t - z  # 距底板外表面的高度
        if h < t + b["radius"]:
            raise CadError(SPEC_INVALID, f"hole {rh.name}: position z={z:g} is inside the bend zone",
                           hint=f"翻边孔中心高度需 ≥ {t + b['radius'] + rh.max_dia / 2:g}")
        d = 2 * ossb - ba - h  # 相对底板外形边线的展开偏移
        flat.append({"front": (x, box.ymin + d), "back": (x, box.ymax - d),
                     "left": (box.xmin + d, y), "right": (box.xmax - d, y)}[rh.face])
    rh.flat_uv = flat


def _casting_info(spec: PartSpec) -> dict[str, Any]:
    from .. import casting
    blank = spec.casting.blank_of is not None
    return {**casting.params(spec), "blank": blank, "blank_of": spec.casting.blank_of,
            "notes": casting.notes(spec, blank)}


def _hole_volume(h: ResolvedHole) -> float:
    n = len(h.instances)
    if h.slot:
        w, L = h.slot["width"], h.slot["length"]
        # A pointed cutter swept along L leaves a triangular prism and two half-cones.
        ends = math.pi * w * w / 4
        return n * ((L * w + ends) * h.depth + (L * w / 2 + ends / 3) * h.drill_point_depth)
    if h.drill_point_exit_depth is None:
        v = math.pi * h.drill ** 2 / 4 * (h.depth + h.drill_point_depth / 3)
    else:
        # The native tool sweeps the full cone, but only a frustum removes material.
        r, e = h.drill / 2, h.drill_point_exit_radius
        v = math.pi * (r**2 * h.depth + (h.drill_point_exit_depth - h.depth) * (r**2 + r * e + e**2) / 3)
    if h.cbore:
        start = 0.
        for diameter, reach in (h.cbore, *h.intermediate_recesses):
            v += math.pi * (diameter**2 - h.drill**2) / 4 * (reach-start)
            start = reach
    if h.csink:
        hh = (h.csink - h.drill) / 2
        v += math.pi / 12 * hh * (h.csink ** 2 + h.csink * h.drill + h.drill ** 2) - math.pi * h.drill ** 2 / 4 * hh
    return n * v


def disk_rims(profile, thickness, finishes, holes):
    """Outer 45 degree breaks clear of a single coaxial through hole."""
    center = profile.data["center"]
    radius = profile.data["diameter"]/2
    if len(holes) != 1:
        return None
    hole, = holes
    if (hole.face not in ("top", "bottom") or not hole.through or hole.at is not None
            or len(hole.instances) != 1 or hole.type != "counterbore"
            or math.dist(hole.instances[0].xyz[:2], center) > 1e-7):
        return None
    sizes = [0., 0.]
    for f in finishes:
        if (f["type"] != "chamfer" or f.get("arc_count") != 1 or len(f["edge_points"]) != 1
                or radius-f["size"] <= hole.max_dia/2):
            return None
        x, y, z = f["edge_points"][0]
        side = int(z > thickness/2)
        if (sizes[side] or abs(z-side*thickness) > 1e-7
                or abs(math.dist((x, y), center)-radius) > 1e-7):
            return None
        sizes[side] = f["size"]
    return sizes if sum(sizes) < thickness else None


def _polygon_end_chamfers(profile, box, finishes, holes):
    """Treat a straight, isolated end of a stepped extrusion as a local box."""
    if any(f["type"] != "chamfer" or f["edges"] != "points" or f.get("arc_count") for f in finishes):
        return 0.
    points = [p for f in finishes for p in f["edge_points"]]
    size = max(f["size"] for f in finishes)
    outline = profile.outline
    if not points or any(p[2] not in (box.zmin, box.zmax) for p in points):
        return 0.
    for axis, low, high in ((0, box.xmin, box.xmax), (1, box.ymin, box.ymax)):
        for end in (low, high):
            if any(abs(p[axis]-end) > 1e-7 for p in points):
                continue
            indices = [i for i, p in enumerate(outline) if p[axis] == end]
            if len(indices) != 2 or (indices[1]-indices[0]) not in (1, len(outline)-1):
                continue
            # No other contour vertex in the cut band and both adjacent
            # edges normal to the end. Sloping or interrupted edges fall back.
            other = 1-axis
            if any(abs(p[axis]-end) <= size for i, p in enumerate(outline) if i not in indices):
                continue
            if any(outline[i][other] != outline[j][other] for i in indices
                   for j in ((i-1) % len(outline), (i+1) % len(outline)) if j not in indices):
                continue
            span = sorted(outline[i][other] for i in indices)
            caps = [low, high]
            local = (caps+span if axis == 0 else span+caps)
            return _rect_chamfer_volume(Box(*local, box.zmin, box.zmax), finishes, holes)
    return 0.


def _rect_chamfer_volume(box: Box, finishes: list[dict], holes: list[ResolvedHole],
                         step: dict | None = None, *, full_box: bool = False) -> float:
    """Count full 45° edge cuts, including intersections within one equal-size operation."""
    stock = ((box.xmin, box.xmax), (box.ymin, box.ymax), (box.zmin, box.zmax))
    if step is not None:
        x0, x1, y0, y1 = step["profile"].bbox2d
        region = ((x0, x1), (y0, y1))
    cuts = []
    intersecting = False
    removed = 0.0
    for finish in finishes:
        if finish["edges"] != "points" or finish["type"] != "chamfer" or finish.get("arc_count"):
            return 0.0
        c = finish["size"]
        for point in finish["edge_points"]:
            # Two limits and one midpoint identify the edge. On a stepped
            # plate only vertical corners with an uninterrupted footprint count.
            bounds = []
            length = None
            for axis, (value, (lo, hi)) in enumerate(zip(point, stock, strict=True)):
                if axis == 2 and step is not None:
                    if length is not None:
                        return 0.0
                    if _cut_boxes_meet(bounds, region):
                        if any(a < start or b > end for (a, b), (start, end) in zip(bounds, region, strict=True)):
                            return 0.0
                        if step["face"] == "top":
                            hi -= step["depth"]
                        else:
                            lo += step["depth"]
                if abs(value - lo) < 1e-7 and c < hi - lo:
                    bounds.append((lo, lo + c))
                elif abs(value - hi) < 1e-7 and c < hi - lo:
                    bounds.append((hi - c, hi))
                elif length is None and abs(value - (lo + hi) / 2) < 1e-7:
                    bounds.append((lo, hi))
                    length = hi - lo
                else:
                    return 0.0
            if length is None:
                return 0.0
            intersecting |= any(_cut_boxes_meet(bounds, other) for other in cuts)
            cuts.append(bounds)
            removed += c * c * length / 2

    # Each cutter box encloses the complete drill, including its tip and recess.
    # Even a possible overlap invalidates the independent-prism subtraction.
    for hole in holes:
        radius = max(hole.max_dia, hole.nominal) / 2
        reach = max(hole.depth + hole.drill_point_depth, hole.cbore[1] if hole.cbore else 0,
                    ((hole.csink or hole.drill) - hole.drill) / 2)
        for inst in hole.instances:
            a, b, _ = hole.capsule(inst)
            spans = ((min(u, v) - radius, max(u, v) + radius) for u, v in zip(a, b, strict=True))
            cutter = [sorted((v, v - n * reach)) if n else next(spans)
                      for v, n in zip(inst.xyz, inst.normal, strict=True)]
            if any(_cut_boxes_meet(cutter, cut) for cut in cuts):
                return 0.0
    if intersecting:
        if not full_box or step is not None or len(finishes) != 1 or len(cuts) > 12:
            return 0.0
        from .box_chamfers import box_chamfers, edge_keys
        try:
            keys = edge_keys(stock, finishes[0]["edge_points"])
            _, removed = box_chamfers(stock, keys, finishes[0]["size"])
        except ValueError:
            return 0.0
    return removed


def _cut_boxes_meet(first, second) -> bool:
    return all(max(a, c) <= min(b, d) + 1e-7 for (a, b), (c, d) in zip(first, second, strict=True))


def _boss_top_chamfer_volume(profile, thickness, box, bosses, holes, pockets, finishes) -> float:
    """Additional removal on a single rectangular boss after prismatic cut clipping.

    The layer estimate includes vertical base rounds but no point-selected
    chamfers. Only complete, isolated horizontal edges on the top are eligible.
    """
    if len(bosses) != 1 or not any(f["type"] == "chamfer" for f in finishes):
        return 0.0
    boss, = bosses
    rect = boss["profile"]
    if (rect.shape != "rect" or rect.data["corner_radius"] or boss["z0"] != thickness
            or any(f["edges"] != "points" or f.get("arc_count") for f in finishes)):
        return 0.0
    x0, x1, y0, y1 = rect.bbox2d
    stock = Box(x0, x1, y0, y1, thickness, box.zmax)
    if min(stock.size) <= 2e-7:
        return 0.0
    from .prismatic_mass import _clipped_area

    area = _clipped_area(profile.outline, (x0, x1), (y0, y1))
    if not math.isclose(area, rect.area, rel_tol=1e-12, abs_tol=1e-8):
        return 0.0
    bevels = []
    for finish in finishes:
        if finish["type"] == "chamfer":
            if any(abs(z - stock.zmax) > 1e-7 for _, _, z in finish["edge_points"]):
                return 0.0
            bevels.append(finish)
            continue
        # A base corner can meet a boss corner at the shoulder. Its tangency
        # triangle must stay outside the boss footprint, allowing boundary contact.
        for x, y, z in finish["edge_points"]:
            if finish["type"] != "fillet" or abs(z - thickness / 2) > 1e-7:
                return 0.0
            geometry = polygon_fillet_geometry(profile.outline, (x, y), finish["size"])
            if geometry is None:
                return 0.0
            _, (a, b) = geometry
            if (min(x, a[0], b[0]) < x1 and max(x, a[0], b[0]) > x0
                    and min(y, a[1], b[1]) < y1 and max(y, a[1], b[1]) > y0):
                return 0.0
    floor = stock.zmax - max(f["size"] for f in bevels)
    if any(pk["face"] != "bottom" or face_plane("bottom", box, pk["at"]) + pk["depth"] >= floor - 1e-7
           for pk in pockets):
        return 0.0
    # A through bore can store just the material chord (e.g. a flange
    # beside the leg). Bound the entire tool travel for the overlap test
    # without changing the measured depth used for volume or callouts.
    cutters = [replace(h, depth=max(h.depth, face_depth(h.face, box, h.at))) if h.through else h
               for h in holes]
    return _rect_chamfer_volume(stock, bevels, cutters)


def open_rect_pocket_axis(stock: ResolvedProfile | None, pocket: dict[str, Any]) -> str | None:
    """Axis of a sharp rectangular groove that opens at both stock ends."""
    cut = pocket["profile"]
    if (stock is None or stock.shape != "rect" or stock.data["corner_radius"]
            or cut.shape != "rect" or cut.data["corner_radius"]
            or pocket["face"] not in ("top", "bottom") or pocket["at"] is not None):
        return None
    sx0, sx1, sy0, sy1 = stock.bbox2d
    x0, x1, y0, y1 = cut.bbox2d
    eps = 1e-8
    if x0 <= sx0 + eps and x1 >= sx1 - eps and sy0 < y0 < y1 < sy1:
        return "x"
    if y0 <= sy0 + eps and y1 >= sy1 - eps and sx0 < x0 < x1 < sx1:
        return "y"
    return None


def end_groove_axis(stock: ResolvedProfile | None, pocket: dict[str, Any]) -> str | None:
    """A single open end on one straight stock edge, both root corners inside."""
    cut = pocket["profile"]
    if (stock is None or stock.shape not in ("rect", "polygon") or stock.data.get("corner_radius")
            or cut.shape != "rect" or cut.data["corner_radius"]
            or pocket["face"] not in ("top", "bottom") or pocket["at"] is not None):
        return None
    # In convex stock the entire span between the mouth and root is in material.
    poly = list(stock.outline)
    signs = set()
    for i, (x, y) in enumerate(poly):
        a, b = poly[i - 1]
        c, d = poly[(i + 1) % len(poly)]
        cross = (x - a) * (d - y) - (y - b) * (c - x)
        if abs(cross) > 1e-9:
            signs.add(cross > 0)
    if len(signs) != 1:
        return None
    x0, x1, y0, y1 = cut.bbox2d
    eps = 1e-8
    for i, (x, y) in enumerate(poly):
        a, b = poly[i - 1]
        if abs(x - a) < eps and min(y, b) + eps < y0 < y1 < max(y, b) - eps:
            for end, root in ((x0, x1), (x1, x0)):
                if abs(end - x) < eps and all(dist_to_outline((root, v), poly) > eps for v in (y0, y1)):
                    return "x"
        if abs(y - b) < eps and min(x, a) + eps < x0 < x1 < max(x, a) - eps:
            for end, root in ((y0, y1), (y1, y0)):
                if abs(end - y) < eps and all(dist_to_outline((u, root), poly) > eps for u in (x0, x1)):
                    return "y"
    return None


def open_rect_edge_step(bounds: Box, pocket: dict[str, Any]) -> tuple[str, float] | None:
    """Return the span axis and retained wall of a straight cut open on three sides."""
    cut = pocket["profile"]
    if (cut.shape != "rect" or cut.data["corner_radius"] or pocket["at"] is not None
            or pocket["face"] not in ("top", "bottom") or pocket["through"]):
        return None
    x0, x1, y0, y1 = cut.bbox2d
    for axis, span, stock_span, across, stock_across in (
        ("x", (x0, x1), (bounds.xmin, bounds.xmax), (y0, y1), (bounds.ymin, bounds.ymax)),
        ("y", (y0, y1), (bounds.ymin, bounds.ymax), (x0, x1), (bounds.xmin, bounds.xmax)),
    ):
        if span[0] > stock_span[0] or span[1] < stock_span[1]:
            continue
        lo, hi = stock_across
        start, end = across
        if start <= lo < end < hi:
            return axis, end
        if lo < start < hi <= end:
            return axis, start
    return None


def _open_groove_bore_overlap(pocket: dict[str, Any], holes: list[ResolvedHole], stock: Box) -> float:
    """Count entire round shanks where a groove or step opens on the opposite face."""
    x0, x1, y0, y1 = pocket["profile"].bbox2d
    x0, x1 = max(x0, stock.xmin), min(x1, stock.xmax)
    y0, y1 = max(y0, stock.ymin), min(y1, stock.ymax)
    cut_depth = pocket["depth"]
    opposite = "bottom" if pocket["face"] == "top" else "top"
    overlap = 0.0
    for hole in holes:
        if hole.face != opposite or not hole.through or hole.at is not None or hole.slot:
            continue
        head_depth = hole.cbore[1] if hole.cbore else ((hole.csink or hole.drill) - hole.drill) / 2
        if cut_depth > hole.depth - head_depth:
            continue
        r = hole.drill / 2
        for inst in hole.instances:
            x, y = inst.uv
            if x0 + r <= x <= x1 - r and y0 + r <= y <= y1 - r:
                overlap += math.pi * r**2 * cut_depth
    return overlap


# ---------------- part ----------------
def _top_surface(pts: list[tuple[float, float]], r: float, bosses: list[dict[str, Any]], plate_top: float) -> float | None:
    """顶面上一组点（孔心 + 半径 r，或型腔轮廓顶点）所在的实际表面高度：都在某凸台顶面内 → 凸台顶；
    都在所有凸台之外 → 板面；跨凸台边或分属不同表面 → None（由规则 R014 报出）。"""
    tops = []
    for q in pts:
        z = plate_top
        for b in bosses:
            if b["face"] != "top":
                continue
            d = dist_to_outline(q, list(b["profile"].outline))
            if abs(d) < r - 1e-9 or (r == 0 and abs(d) < 1e-9):
                return None
            if d > 0:
                z = max(z, b["z0"] + b["height"])
        tops.append(z)
    if r == 0:  # 型腔：凸台整个落在型腔轮廓内也算跨
        for b in bosses:
            if any(point_in_polygon(c, pts) for c in b["profile"].outline):
                return None
    return tops[0] if tops and all(abs(t - tops[0]) < 1e-9 for t in tops) else None


def _spline_profile(N: int, d: float, D: float, B: float, seg: float = 4.0) -> list[tuple[float, float]]:
    """矩形外花键截面（XY，绕原点）：N 个键，键侧平行于键中线、相距 B；键顶在大径圆上，键间为小径圆弧。
    圆弧每段约 seg 度离散。逆时针闭合折线（建模与断面图共用）。"""
    r, R = d / 2, D / 2
    ar, aR = math.asin(B / 2 / r), math.asin(B / 2 / R)  # 键侧与小径/大径圆交点相对键中线的半角
    pts: list[tuple[float, float]] = []

    def arc(rad, a0, a1):
        n = max(1, int(math.ceil(math.degrees(a1 - a0) / seg)))
        return [(rad * math.cos(a0 + (a1 - a0) * k / n), rad * math.sin(a0 + (a1 - a0) * k / n)) for k in range(n + 1)]
    for k in range(N):
        t = 2 * math.pi * k / N
        pts += arc(R, t - aR, t + aR)  # 键顶
        pts += arc(r, t + ar, t + 2 * math.pi / N - ar)  # 键侧下到小径，键间小径圆弧到下一键的键侧
    return [(round(x, 4), round(y, 4)) for x, y in pts]


def _gear_bore_spline(bsp, gear: dict, holes: list, pockets: list, box) -> None:
    """盘状齿轮轴孔为内花键：找中心孔（孔径 = 小径），按 GB/T 1144 查规格；花键孔截面作为贯通多边形型腔
    （SW/Creo 都按型腔切除建模），参数写进 gear["spline"] 供出图。"""
    bore = max((h for h in holes if any(abs(i.xyz[0]) < 1e-6 and abs(i.xyz[1]) < 1e-6 for i in h.instances)),
               key=lambda h: h.max_dia, default=None)
    if bore is None:
        raise CadError(SPEC_INVALID, "gear.bore_spline：没有中心孔", hint="features 里加中心 hole，直径 = 花键小径")
    if bore.tolerance not in (None, "H7"):
        raise CadError(SPEC_INVALID, f"gear.bore_spline：中心孔公差由花键标记给出（小径 H7），不能写 {bore.tolerance}")
    if not bore.through:
        raise CadError(SPEC_INVALID, "gear.bore_spline：中心孔须为通孔")
    rb = bore.max_dia / 2
    for pk in pockets:
        u0, u1, v0, v1 = pk["profile"].bbox2d
        if pk.get("through") and u0 < 0 < u1 and v0 < rb < v1:
            raise CadError(SPEC_INVALID, f"gear.bore_spline：花键孔不能再开轮毂键槽 {pk['name']}")
    sp = standards.rect_spline_hole(bsp.size, bore.max_dia, bsp.series)
    if sp["D"] / 2 + 3 > gear["df"] / 2:
        raise CadError(SPEC_INVALID, f"gear.bore_spline：花键大径 Φ{sp['D']:g} 离齿根圆 Φ{gear['df']:g} 太近（壁厚 < 3 mm）")
    fd, fD, fB = standards.SPLINE_FIT_INT[bsp.heat_treated]
    pts = _spline_profile(sp["N"], sp["d"], sp["D"], sp["B"])
    code = f"{sp['N']}×{sp['d']:g}{fd}×{sp['D']:g}{fD}×{sp['B']:g}{fB}"
    gear["spline"] = {"name": "BORE_SPL", "N": sp["N"], "d": sp["d"], "D": sp["D"], "B": sp["B"], "series": sp["series"],
                      "tols": (fd, fD, fB), "points": [list(q) for q in pts], "code": code,
                      "callout": f"{code} GB/T 1144-2001", "length": box.zmax - box.zmin, "top": sp["D"] / 2}
    pr = resolve_profile(Polygon(points=[tuple(q) for q in pts]), lambda v: v)
    pockets.append({"name": "BORE_SPL", "face": "top", "profile": pr, "depth": face_depth("top", box, None),
                    "through": True, "at": None})


def _signed_poly_area(pts) -> float:
    return sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1])) / 2


def _poly_area(pts) -> float:
    return abs(_signed_poly_area(pts))


def resolve_part(spec: PartSpec, *, parameter_reads: set[str] | None = None) -> ResolvedPart:
    params = resolve_parameters(spec.parameters)

    def ev(v):
        if parameter_reads is not None and isinstance(v, str):
            pending = names_in(v)
            while pending:
                name = pending.pop()
                if name in parameter_reads or name not in params:
                    continue
                parameter_reads.add(name)
                if isinstance(raw := spec.parameters[name], str):
                    pending.update(names_in(raw))
        return evaluate(v, params)

    if spec.auto_precision:
        from ..precision import auto_shaft_precision
        spec = auto_shaft_precision(spec, ev)

    dens = materials.model_density(spec.material, spec.material_density_kg_m3)
    base = spec.base
    profile = None
    thickness = None
    sheet_base_box = None
    flat = None
    bends: list[dict[str, Any]] = []
    steps: list[tuple[float, float]] = []
    shaft_end_tapers: dict[str, tuple[float, float]] = {}
    shaft_chamfer = 0.0
    shaft_diameter_deviations = {}
    center_holes: list[dict[str, Any]] = []
    shaft_bores: list[dict[str, Any]] = []
    end_holes: list[dict[str, Any]] = []
    flange_holes: list[dict[str, Any]] = []
    flat_box = None
    tray = None

    gear = None
    if isinstance(base, ExtrudeBase):
        profile = resolve_profile(base.profile, ev)
        if spec.gear is not None:
            profile, gear = _gear_profile(spec.gear, profile, ev)
        thickness = ev(base.thickness)
        if thickness <= 0:
            raise CadError(SPEC_INVALID, "thickness must be > 0")
        u0, u1, v0, v1 = profile.bbox2d
        box = Box(u0, u1, v0, v1, 0.0, thickness)
        volume = profile.area * thickness
    elif isinstance(base, ShaftBase):
        steps = [(ev(s.length), ev(s.diameter)) for s in base.steps]
        if any(L <= 0 or d <= 0 for L, d in steps):
            raise CadError(SPEC_INVALID, "shaft step length/diameter must be > 0")
        for i, (step, (_, diameter)) in enumerate(zip(base.steps, steps, strict=True)):
            if (tolerance := step.diameter_tolerance) is not None:
                lower, upper = ev(tolerance.lower), ev(tolerance.upper)
                if not (math.isfinite(lower) and math.isfinite(upper) and lower <= upper and diameter + lower > 0):
                    raise CadError(SPEC_INVALID, f"shaft step {i}: invalid diameter limits")
                shaft_diameter_deviations[i] = (lower, upper)
        R = max(d for _, d in steps) / 2
        box = Box(-R, R, -R, R, 0.0, sum(L for L, _ in steps))
        volume = sum(math.pi * d * d / 4 * L for L, d in steps)
        shaft_chamfer = ev(base.chamfer)
        if base.end_tapers:
            if (shaft_chamfer or base.center_holes or base.end_holes or base.cross_holes or base.flange_holes
                    or any(not isinstance(f, EdgeFinish) for f in spec.features)
                    or any(b.keyway or b.spline for b in base.bores)):
                raise CadError(CAPABILITY_UNSUPPORTED, "shaft end tapers support plain inner bores and selected edge finishes")
            for taper in base.end_tapers:
                length, diameter = ev(taper.length), ev(taper.end_diameter)
                stock_length, stock = steps[0 if taper.side == "start" else -1]
                if not (math.isfinite(length) and math.isfinite(diameter)
                        and 0 < length < stock_length and 0 < diameter < stock):
                    raise CadError(SPEC_INVALID, f"shaft {taper.side} taper requires a smaller end diameter and a remaining cylinder")
                if taper.side in shaft_end_tapers:
                    raise CadError(SPEC_INVALID, f"shaft {taper.side} has more than one taper")
                shaft_end_tapers[taper.side] = (length, diameter)
                volume -= math.pi * length / 12 * (2 * stock**2 - stock * diameter - diameter**2)
            if len(steps) == 1 and sum(length for length, _ in shaft_end_tapers.values()) >= steps[0][0]:
                raise CadError(SPEC_INVALID, "shaft tapers overlap or remove the complete cylinder")
        for d in (steps[0][1], steps[-1][1]):
            volume -= math.pi * d * shaft_chamfer ** 2 / 2  # 端部 45° 倒角近似
        Lt = sum(L for L, _ in steps)
        for k, b in enumerate(base.bores):
            bd = ev(b.diameter)
            through = b.length is None or ev(b.length) >= Lt - 1e-9
            bl = Lt if through else ev(b.length)
            z0, z1 = (0.0, bl) if through or b.side == "start" else (Lt - bl, Lt)
            if bd <= 0 or bl <= 0:
                raise CadError(SPEC_INVALID, f"bore {k}: diameter/length must be > 0")
            wall = shaft_bore_wall(steps, z0, z1, bd)
            for side, (length, tip) in shaft_end_tapers.items():
                distance = z0 if side == "start" else Lt - z1
                if distance < length:
                    stock = steps[0 if side == "start" else -1][1]
                    wall = min(wall, (tip + (stock - tip) * distance / length - bd) / 2)
            if wall < MIN_SHAFT_BORE_WALL_MM:
                raise CadError(SPEC_INVALID, f"内孔 Φ{bd:g} 壁厚 {wall:g} mm < 1 mm（超出轴段外径）", hint="减小孔径或孔深")
            kw = None
            if b.keyway:
                from ..standards import hub_keyway
                kb, t2 = hub_keyway(bd, ev(b.keyway_width) if b.keyway_width is not None else None)
                kw = {"name": f"BORE{k + 1}_KW", "width": kb, "t2": t2, "top": bd / 2 + t2}
                if wall - t2 < MIN_SHAFT_BORE_WALL_MM:
                    raise CadError(SPEC_INVALID, f"内孔 Φ{bd:g} 的键槽（t2={t2:g}）处壁厚不足 1 mm")
                volume -= kb * t2 * (z1 - z0)
            spl = None
            if b.spline is not None:
                bad = "须为通孔" if not through else "不能同时有键槽" if b.keyway else \
                    "孔径公差由花键标记给出（小径 H7），去掉 tolerance" if b.tolerance else None
                if bad:
                    raise CadError(SPEC_INVALID, f"内孔 {k} 的内花键{bad}")
                sp = standards.rect_spline_hole(b.spline.size, bd, b.spline.series)
                fd, fD, fB = standards.SPLINE_FIT_INT[b.spline.heat_treated]
                if shaft_bore_wall(steps, z0, z1, sp["D"]) < MIN_SHAFT_BORE_WALL_MM:
                    raise CadError(SPEC_INVALID, f"内花键大径 Φ{sp['D']:g} 处壁厚不足 1 mm", hint="加大该处外径")
                pts = _spline_profile(sp["N"], sp["d"], sp["D"], sp["B"])
                volume -= (_poly_area(pts) - math.pi * bd * bd / 4) * (z1 - z0)
                code = f"{sp['N']}×{sp['d']:g}{fd}×{sp['D']:g}{fD}×{sp['B']:g}{fB}"
                spl = {"name": f"BORE{k + 1}_SPL", "N": sp["N"], "d": sp["d"], "D": sp["D"], "B": sp["B"],
                       "series": sp["series"], "tols": (fd, fD, fB), "points": [list(q) for q in pts], "code": code,
                       "callout": f"{code} GB/T 1144-2001", "length": z1 - z0, "top": sp["D"] / 2}
            shaft_bores.append({"name": f"BORE{k + 1}", "z0": z0, "z1": z1, "d": bd, "tol": b.tolerance,
                                "side": "through" if through else b.side, "through": through, "kw": kw, "spl": spl})
        for a, b in [(a, b) for i, a in enumerate(shaft_bores) for b in shaft_bores[i + 1:]]:
            if a["z0"] < b["z1"] - 1e-9 and b["z0"] < a["z1"] - 1e-9 and not (a["through"] or b["through"]):
                raise CadError(SPEC_INVALID, f"内孔 {a['name']} 与 {b['name']} 沿轴向重叠", hint="两端的孔深之和不超过轴长，或改为通孔")
        volume -= _shaft_bore_volume(shaft_bores)
        for k, eh in enumerate(base.end_holes):
            from ..standards import ext_thread
            d, pitch, d1, fine = ext_thread(eh.size)
            depth = ev(eh.depth)
            drill = ev(eh.drill_depth) if eh.drill_depth is not None else depth + math.ceil(0.5 * d)
            de = steps[0][1] if eh.side == "start" else steps[-1][1]
            if drill < depth or depth <= 0:
                raise CadError(SPEC_INVALID, f"轴端螺孔 {eh.size}：底孔深 {drill:g} 须 ≥ 螺纹深 {depth:g} > 0")
            if d > de - 2 * shaft_chamfer - 2:
                raise CadError(SPEC_INVALID, f"轴端螺孔 {eh.size} 超出轴端 Φ{de:g}（倒角 C{shaft_chamfer:g}）", hint="换小螺纹")
            # 两端都有孔（螺孔或中心孔）时各不超过一半；只有这一端有孔时只要求不钻穿
            shared = base.center_holes or any(o.side != eh.side for o in base.end_holes)
            if shared and drill > Lt / 2:
                raise CadError(SPEC_INVALID, f"轴端螺孔 {eh.size} 底孔深 {drill:g} 超过轴长一半")
            if drill >= Lt:
                raise CadError(SPEC_INVALID, f"轴端螺孔 {eh.size} 底孔深 {drill:g} 不小于轴长 {Lt:g}")
            if base.center_holes and base.center_holes.ends in ("both", eh.side):
                raise CadError(SPEC_INVALID, f"轴 {eh.side} 端同时有中心孔与螺孔",
                               hint="需要端部螺孔又要顶尖定位：改用 C 型带螺纹中心孔（center_holes.type = C，"
                                    "thread / thread_length），去掉该端 end_holes；否则该端去掉中心孔（ends 改为另一端）")
            tap = round(d - pitch, 2)  # 攻丝底孔（GB/T 20330 常用值 ≈ d − P）
            z0, z1 = (0.0, drill) if eh.side == "start" else (Lt - drill, Lt)
            end_holes.append({"name": f"EH{k + 1}", "side": eh.side, "size": eh.size, "d": d, "pitch": pitch, "d1": d1,
                              "tap": tap, "depth": depth, "drill": drill, "z0": z0, "z1": z1,
                              "callout": f"{eh.size.replace('x', '×')}-{eh.tolerance}↓{depth:g} 孔↓{drill:g}"})
            volume -= math.pi * tap * tap / 4 * drill
        for k, fh in enumerate(base.flange_holes):
            i = fh.step
            if not 0 <= i < len(steps):
                raise CadError(SPEC_INVALID, f"flange_holes[{k}]: step {i} 超出范围 0..{len(steps) - 1}")
            pcd, hd = ev(fh.pcd), ev(fh.diameter)
            z0 = sum(L for L, _ in steps[:i])
            z1 = z0 + steps[i][0]
            r_in = max((b["d"] / 2 for b in shaft_bores if b["z0"] < z1 - 1e-9 and b["z1"] > z0 + 1e-9), default=0.0)
            lo, hi = pcd / 2 - hd / 2, pcd / 2 + hd / 2
            if hi > steps[i][1] / 2 - 1 or lo < r_in + 1:
                raise CadError(SPEC_INVALID, f"均布孔 Φ{hd:g}（分布圆 Φ{pcd:g}）超出轴段 {i}（Φ{steps[i][1]:g}）的实体，"
                               f"孔边到外圆/内孔须 ≥ 1 mm")
            for j in (i - 1, i + 1):
                if 0 <= j < len(steps) and steps[j][1] / 2 > lo + 1e-9:
                    raise CadError(SPEC_INVALID, f"均布孔被相邻轴段 {j}（Φ{steps[j][1]:g}）挡住，不是通孔",
                                   hint="均布孔只能开在两侧都更小（或是端面）的法兰段上")
            angs = [270.0 + ev(fh.offset_deg) + 360.0 * m / fh.count for m in range(fh.count)]  # 模型 −Y = 主视图上方
            pts = [(round(pcd / 2 * math.cos(math.radians(a)), 4), round(pcd / 2 * math.sin(math.radians(a)), 4)) for a in angs]
            flange_holes.append({"name": f"FH{k + 1}", "step": i, "z0": z0, "z1": z1, "count": fh.count, "pcd": pcd,
                                 "d": hd, "angles": angs, "pts": pts, "callout": f"{fh.count}×Φ{hd:g} EQS"})
            volume -= fh.count * math.pi * hd * hd / 4 * steps[i][0]
        if end_holes and shaft_bores:
            raise CadError(CAPABILITY_UNSUPPORTED, "空心轴/套类不支持轴端螺孔", hint="去掉 end_holes")
        if base.center_holes and shaft_bores:
            raise CadError(SPEC_INVALID, "空心轴/套类不能再加中心孔", hint="去掉 center_holes")
        if base.center_holes:
            from ..standards import center_hole, center_hole_c
            ch = base.center_holes
            if ch.type == "C" and (ch.thread is None or ch.thread_length is None):
                raise CadError(SPEC_INVALID, "C 型中心孔需给出螺纹规格 thread 与螺纹长度 thread_length",
                               hint='如 {"type": "C", "thread": "M10", "thread_length": 22}')
            if ch.type != "C" and (ch.thread is not None or ch.thread_length is not None):
                raise CadError(SPEC_INVALID, f"{ch.type} 型中心孔不带螺纹", hint="带螺纹用 type = C；A/B 型用 d")
            if ch.type == "C" and ch.d is not None:
                raise CadError(SPEC_INVALID, "C 型中心孔按螺纹规格选，不用 d", hint="去掉 d，用 thread")
            for end in (("start", "end") if ch.ends == "both" else (ch.ends,)):
                de = steps[0][1] if end == "start" else steps[-1][1]
                try:
                    h = center_hole_c(ch.thread, ev(ch.thread_length)) if ch.type == "C" else center_hole(ch.type, ch.d, de)
                except ValueError as e:
                    raise CadError(SPEC_INVALID, str(e)) from None
                if h["D"] > de - 2 * shaft_chamfer - 1:
                    raise CadError(SPEC_INVALID, f"中心孔 {h['code']} 的锥口 Φ{h['D']:g} 超出轴端（Φ{de:g}，倒角 C{shaft_chamfer:g}）",
                                   hint="换小螺纹" if ch.type == "C" else "减小中心孔 d 或改用 A 型")
                if ch.type == "C" and (h["L"] <= 0 or h["l"] + h["L"] > Lt / 2):
                    raise CadError(SPEC_INVALID, f"C 型中心孔 {h['code']}：螺纹长度须 > 0，且锥孔深 {h['l']:g} + 螺纹长 "
                                   f"{h['L']:g} 不超过轴长一半（{Lt / 2:g}）")
                center_holes.append({"end": end, "keep": ch.keep, **h})
    elif isinstance(base, SheetMetalBase) and base.open_tray is not None:
        if spec.features:
            raise CadError(CAPABILITY_UNSUPPORTED, "open_tray takes its end holes and finishes in base.open_tray")
        profile = resolve_profile(base.profile, ev)
        thickness = ev(base.thickness)
        radius = ev(base.bend_radius) if base.bend_radius is not None else thickness
        tray = plan_tray(base, profile, ev, thickness, radius)
        x0, y0, z0, x1, y1, z1 = tray.folded_box
        box = Box(x0, x1, y0, y1, z0, z1)
        fu0, fu1, fv0, fv1 = flat_box = tray.flat_box
        flat = (fu1 - fu0, fv1 - fv0)
        bends, volume = tray.bends, tray.volume
    elif isinstance(base, SheetMetalBase):
        profile = resolve_profile(base.profile, ev)
        t = thickness = ev(base.thickness)
        r = ev(base.bend_radius) if base.bend_radius is not None else t
        u0, u1, v0, v1 = profile.bbox2d
        box = Box(u0, u1, v0, v1, 0.0, t)
        if base.flanges:
            # 翻边只改变整件包围盒，底板两面仍在 z=0 和 z=t。
            sheet_base_box = Box(u0, u1, v0, v1, 0.0, t)
        volume = profile.area * t
        fu0, fu1, fv0, fv1 = u0, u1, v0, v1
        for f in base.flanges:
            L, ang = ev(f.length), ev(f.angle)
            if L <= t + r:
                raise CadError(SPEC_INVALID, f"flange on {f.edge}: length {L} must exceed thickness+bend radius {t + r}")
            edge_len = (u1 - u0) if f.edge in ("front", "back") else (v1 - v0)
            ba, ossb = bend_development(t, r, base.k_factor, ang)
            # 外形尺寸法：展开 = 底边外形 + 翻边外形 − 2·OSSB + BA；底边外形已计入 profile，这里加翻边部分
            flat_add, bend_inset = flange_development(L, ba, ossb)
            if (len(base.flanges) == 1 and abs(ang - 90) < 1e-9 and profile.shape == "rect"
                    and not profile.data["corner_radius"] and r >= 0
                    and (v1 - v0 if f.edge in ("front", "back") else u1 - u0) > r + t):
                from .sheet_metal_mass import flange_area_90

                volume += edge_len * flange_area_90(L, r, t)
            else:
                volume += edge_len * (L - t) * t
            if f.direction == "up":
                box.zmax = max(box.zmax, L)
            else:
                box.zmin = min(box.zmin, -(L - t))
            if f.edge == "front":
                fv0 -= flat_add
            elif f.edge == "back":
                fv1 += flat_add
            elif f.edge == "left":
                fu0 -= flat_add
            else:
                fu1 += flat_add
            # 展开图上折弯中心线位置（展开坐标 = 底板坐标延伸）
            line = {"front": ("v", v0 + bend_inset), "back": ("v", v1 - bend_inset),
                    "left": ("u", u0 + bend_inset), "right": ("u", u1 - bend_inset)}[f.edge]
            # 翻边所在的底板边线中点（模型坐标）：向上翻取顶面（z=t）边线，向下翻取底面（z=0）边线；CAD 适配器按此选边
            um, vm = (u0 + u1) / 2, (v0 + v1) / 2
            ez = t if f.direction == "up" else 0.0
            edge_point = {"front": (um, v0, ez), "back": (um, v1, ez), "left": (u0, vm, ez), "right": (u1, vm, ez)}[f.edge]
            # 90° 翻边完成后零件 Z 向范围（外形尺寸：翻边外表面到底板另一面 = L）
            expect_z = ((0.0, L) if f.direction == "up" else (-(L - t), t)) if abs(ang - 90) < 1e-9 else None
            bends.append({"edge": f.edge, "angle": ang, "radius": r, "length": L, "bend_allowance": round(ba, 3),
                          "direction": f.direction, "flat_axis": line[0], "flat_pos": round(line[1], 3),
                          "k_factor": base.k_factor, "edge_point": tuple(round(c, 6) for c in edge_point),
                          "expect_z": expect_z})
        flat = (fu1 - fu0, fv1 - fv0)
        flat_box = (fu0, fu1, fv0, fv1)
    elif isinstance(base, WeldmentBase):
        if spec.features:
            raise CadError(SPEC_INVALID, "weldment: put holes on plates (plates[].holes), not in features",
                           hint="焊后加工孔写在对应焊接板的 holes 里")
        wr = resolve_weldment(base, ev)
        bx = [b.box for b in wr.bodies]
        box = Box(min(b[0] for b in bx), max(b[1] for b in bx), min(b[2] for b in bx), max(b[3] for b in bx),
                  min(b[4] for b in bx), max(b[5] for b in bx))
        volume = sum(b.volume for b in wr.bodies)
    else:  # pragma: no cover
        raise CadError(SPEC_INVALID, "unknown base type")

    pockets, bosses, finishes, holes = [], [], [], []
    shaft_feats: list[dict[str, Any]] = []
    for f in spec.features:
        if isinstance(f, ShaftThread):
            if not isinstance(base, ShaftBase):
                raise CadError(SPEC_INVALID, f"thread {f.name}: only valid on a shaft base",
                               hint="孔内螺纹用 hole type=tapped")
            if not 0 <= f.step < len(steps):
                raise CadError(SPEC_INVALID, f"{f.name}: step {f.step} out of range (0..{len(steps) - 1})")
            sz0 = sum(L for L, _ in steps[:f.step])
            L, d = steps[f.step]
            nd, pitch, d1, fine = standards.ext_thread(f.size)
            if abs(nd - d) > 1e-6:
                raise CadError(SPEC_INVALID, f"thread {f.name}: {f.size} needs step {f.step} diameter {nd:g}, got {d:g}",
                               hint=f"把轴段 {f.step} 直径改为 {nd:g}")
            tl = ev(f.length) if f.length is not None else L
            side = f.side or ("start" if f.step == 0 and len(steps) > 1 else "end")
            z0 = sz0 if side == "start" else sz0 + L - tl
            code = f"M{nd:g}" + (f"×{pitch:g}" if fine else "") + f"-{f.tolerance}"
            shaft_feats.append({"kind": "thread", "name": f.name, "step": f.step, "d": d, "d1": d1, "pitch": pitch,
                                "length": tl, "z0": z0, "z1": z0 + tl, "side": side, "offset": z0 - sz0,
                                "callout": code, "full": abs(tl - L) < 1e-6})
            continue
        if isinstance(f, ShaftSpline):
            if not isinstance(base, ShaftBase):
                raise CadError(SPEC_INVALID, f"spline {f.name}: only valid on a shaft base")
            if not 0 <= f.step < len(steps):
                raise CadError(SPEC_INVALID, f"{f.name}: step {f.step} out of range (0..{len(steps) - 1})")
            sz0 = sum(L for L, _ in steps[:f.step])
            L, d = steps[f.step]
            sp = standards.rect_spline(f.size, d, f.series)
            if base.steps[f.step].tolerance:
                raise CadError(SPEC_INVALID, f"spline {f.name}: 轴段 {f.step} 的直径公差由花键标记给出（大径 a11）",
                               hint=f"去掉 steps[{f.step}].tolerance")
            tl = ev(f.length) if f.length is not None else L
            if not 0 < tl <= L + 1e-6:
                raise CadError(SPEC_INVALID, f"spline {f.name}: length {tl:g} 须在 (0, {L:g}]")
            side = f.side or ("start" if f.step == 0 and len(steps) > 1 else "end")
            z0 = sz0 if side == "start" else sz0 + L - tl
            fd, fD, fB = standards.SPLINE_FIT_EXT[f.fit]
            pts = _spline_profile(sp["N"], sp["d"], sp["D"], sp["B"])
            volume -= (math.pi * d * d / 4 - _poly_area(pts)) * tl
            code = f"{sp['N']}×{sp['d']:g}{fd}×{sp['D']:g}{fD}×{sp['B']:g}{fB}"
            shaft_feats.append({"kind": "spline", "name": f.name, "step": f.step, "d": d, "z0": z0, "z1": z0 + tl,
                                "length": tl, "side": side, "offset": z0 - sz0, "full": abs(tl - L) < 1e-6,
                                "N": sp["N"], "d_minor": sp["d"], "B": sp["B"], "series": sp["series"],
                                "C": sp["C"], "r": sp["r"], "fit": f.fit, "tols": (fd, fD, fB),
                                "points": [list(q) for q in pts], "code": code,
                                "callout": f"{code} GB/T 1144-2001"})
            continue
        if isinstance(f, ShaftGear):
            if not isinstance(base, ShaftBase):
                raise CadError(SPEC_INVALID, f"gear {f.name}: only valid on a shaft base", hint="盘状齿轮用 part.gear")
            if not 0 <= f.step < len(steps):
                raise CadError(SPEC_INVALID, f"{f.name}: step {f.step} out of range (0..{len(steps) - 1})")
            from .. import gear as G
            sz0 = sum(L for L, _ in steps[:f.step])
            L, d = steps[f.step]
            g = G.geometry(ev(f.module), f.teeth, ev(f.pressure_angle), ev(f.shift))
            if abs(d - g["da"]) > 0.01:
                raise CadError(SPEC_INVALID, f"gear {f.name}: step {f.step} diameter {d:g} ≠ tip diameter da = {g['da']:g}",
                               hint=f"把轴段 {f.step} 直径改为 {g['da']:g}")
            pts = G.outline(g["m"], g["z"], g["alpha"], g["x"])
            volume -= (math.pi * d * d / 4 - G.polygon_area(pts)) * L
            g.update({"accuracy": f.accuracy, "tip_tolerance": f.tip_tolerance, "flank_ra": ev(f.flank_ra),
                      "mate": f.mate, "blank_runout": None})
            gear = g
            shaft_feats.append({"kind": "gear", "name": f.name, "step": f.step, "d": d, "z0": sz0, "z1": sz0 + L,
                                "points": [list(q) for q in pts], "m": g["m"], "z": g["z"], "df": g["df"], "pd": g["d"]})
            continue
        if isinstance(f, (Keyway, Groove)):
            if not isinstance(base, ShaftBase):
                raise CadError(SPEC_INVALID, f"{f.feature} {f.name}: only valid on a shaft base")
            if not 0 <= f.step < len(steps):
                raise CadError(SPEC_INVALID, f"{f.name}: step {f.step} out of range (0..{len(steps) - 1})")
            sz0 = sum(L for L, _ in steps[:f.step])
            L, d = steps[f.step]
            if isinstance(f, Keyway):
                b, _, t1 = standards.keyway(d)
                b = ev(f.width) if f.width is not None else b
                t1 = ev(f.depth) if f.depth is not None else t1
                kl = ev(f.length)
                off = ev(f.offset) if f.offset is not None else (L - kl) / 2
                volume -= ((kl - b) * b + math.pi * b * b / 4) * t1
                shaft_feats.append({"kind": "keyway", "name": f.name, "step": f.step, "d": d, "width": b,
                                    "depth": t1, "length": kl, "z0": sz0 + off, "z1": sz0 + off + kl,
                                    "offset": off, "angle": ev(f.angle),
                                    "callout": f"键槽 {b:g}N9×{kl:g} 深{t1:g}",
                                    "section_dim": f"{d - t1:g}"})
            else:
                if f.type == "circlip" and f.width is not None and f.depth is not None:
                    # 显式给槽宽/槽深（按所选挡圈样本或非标挡圈）：不查 GB/T 894，标注不写标准号
                    m = ev(f.width)
                    d2 = d - 2 * ev(f.depth)
                    label = f"挡圈槽 Φ{d2:g}×{m:g}"
                elif f.type == "circlip":
                    d2, m = standards.circlip_groove(d)
                    label = f"挡圈槽 Φ{d2:g}×{m:g}（GB/T 894-{d:g}）"
                elif f.type == "grinding":
                    gb, gh, _ = standards.grinding_undercut(d)
                    m = ev(f.width) if f.width is not None else gb
                    d2 = d - 2 * (ev(f.depth) if f.depth is not None else gh)
                    label = f"越程槽 {m:g}×{(d - d2) / 2:g}"
                else:
                    m = ev(f.width) if f.width is not None else 2.0
                    d2 = d - 2 * (ev(f.depth) if f.depth is not None else 0.5)
                    label = f"退刀槽 {m:g}×{(d - d2) / 2:g}"
                position = f.position
                if position is None:  # 越程槽靠轴肩（相邻较大轴段）一端；其余缺省 end
                    position = "end"
                    if f.type == "grinding":
                        dl = steps[f.step - 1][1] if f.step > 0 else 0.0
                        dr = steps[f.step + 1][1] if f.step + 1 < len(steps) else 0.0
                        position = "start" if dl > max(dr, d) else "end"
                pos = {"start": 0.0, "end": L - m}.get(position) if isinstance(position, str) else ev(position)
                if not 0 <= pos <= L - m + 1e-9:
                    raise CadError(SPEC_INVALID, f"groove {f.name}: 槽（宽 {m:g}）超出轴段 {f.step}（长 {L:g}）")
                if f.type == "circlip" and position == "end":
                    pos = L - m - 1.0 if L - m - 1.0 > 0 else L - m  # 挡圈槽离轴段端面留 1mm 以上（挡圈承载边）
                volume -= math.pi / 4 * (d * d - d2 * d2) * m
                shaft_feats.append({"kind": "groove", "type": f.type, "name": f.name, "step": f.step, "d": d,
                                    "d2": d2, "width": m, "z0": sz0 + pos, "z1": sz0 + pos + m, "offset": pos,
                                    "callout": label})
    cross_holes: list[dict[str, Any]] = []
    if isinstance(base, ShaftBase):
        for feature in shaft_feats:
            if feature["kind"] in ("thread", "spline", "gear") and feature["step"] in shaft_diameter_deviations:
                raise CadError(SPEC_INVALID, f"{feature['name']}: numeric shaft diameter limits require a plain outer diameter")
        cross_holes = _cross_holes(base, steps, shaft_feats, shaft_bores, shaft_chamfer, ev)
        for h in cross_holes:
            volume -= h["volume"]
    for f in spec.features:
        if isinstance(f, Boss):
            pr = resolve_profile(f.profile, ev)
            hgt = ev(f.height)
            if f.face != "top":
                raise CadError(SPEC_INVALID, f"boss {f.name}: only face 'top' is supported in v0")
            volume += pr.area * hgt
            z0 = ev(f.at) if f.at is not None else box.zmax
            bosses.append({"name": f.name, "face": f.face, "profile": pr, "height": hgt, "z0": z0})
    plate_top = box.zmax
    for b in bosses:
        box.zmax = max(box.zmax, b["z0"] + b["height"])

    mounts: list[dict[str, Any]] = []
    feats: list[Any] = []
    for f in spec.features:
        if isinstance(f, Mount):
            hs, info = expand_mount(f, ev)
            feats += hs
            mounts.append(info)
        else:
            feats.append(f)
    if isinstance(base, WeldmentBase):
        bodies = {b.name: b for b in wr.bodies}
        for pl in base.plates:
            body = bodies[pl.name]
            face, (ou, ov) = plate_hole_frame(pl, body)
            pbox = Box(*body.box)
            for ph in pl.holes:
                try:
                    hs = Hole(name=f"{pl.name}_{ph.name}", face=face, type=ph.type, size=ph.size,
                              tolerance=ph.tolerance, at=face_plane(face, pbox),
                              positions=[(ou + ev(u), ov + ev(v)) for u, v in ph.positions])
                except ValueError as e:
                    raise CadError(SPEC_INVALID, f"plate {pl.name} hole {ph.name}: {e}") from None
                rh = resolve_hole(hs, ev, pbox)
                rh.plate_box = pbox
                volume -= _hole_volume(rh)
                holes.append(rh)
    for f in feats:
        if isinstance(f, Hole):
            section = profile.outline if isinstance(base, ExtrudeBase) and profile else None
            base_hole = f.at is None and (f.face == "bottom" or f.face == "top" and not bosses)
            stock = sheet_base_box if base_hole else None
            rh = resolve_hole(f, ev, stock or box, section)
            rh.sheet_base_box = stock
            if (isinstance(base, ExtrudeBase) and bosses and f.at is None and f.face == "bottom"
                    and rh.through and not rh.slot):
                # An unrelated boss increases the part bounds but not the exit
                # height of a through hole. Recheck the recess against local stock.
                top = _top_surface([i.uv for i in rh.instances], rh.max_dia/2, bosses, plate_top)
                if top is not None and top < box.zmax - 1e-9:
                    rh = resolve_hole(f, ev, replace(box, zmax=top), section)
            if f.at is None and f.face == "top" and bosses:  # 有凸台：孔从所在处的实际表面（板面/凸台顶）起算
                zs = {_top_surface([i.uv], rh.max_dia / 2, bosses, plate_top) for i in rh.instances}
                if len(zs) == 1 and None not in zs and abs(next(iter(zs)) - box.zmax) > 1e-9:
                    rh = resolve_hole(f.model_copy(update={"at": next(iter(zs))}), ev, box, section)
            if isinstance(base, SheetMetalBase):
                _sheet_hole(rh, bends, thickness, box)
            volume -= _hole_volume(rh)
            holes.append(rh)
        elif isinstance(f, Pocket):
            pr = resolve_profile(f.profile, ev)
            at = ev(f.at) if f.at is not None else None
            if at is None and f.face == "top" and bosses:  # 有凸台：型腔从所在处的实际表面起算
                z_ = _top_surface(list(pr.outline), 0.0, bosses, plate_top)
                if z_ is not None and abs(z_ - box.zmax) > 1e-9:
                    at = z_
            depth = face_depth(f.face, box, at) if f.depth == "through" else ev(f.depth)
            volume -= pr.area * depth
            pocket = {"name": f.name, "face": f.face, "profile": pr, "depth": depth, "through": f.depth == "through",
                      "at": at}
            if f.entry_flare is not None:
                rise, offset = ev(f.entry_flare.depth), ev(f.entry_flare.offset)
                if (not isinstance(base, ExtrudeBase) or bosses or f.face not in ("top", "bottom") or at is not None
                        or pr.shape != "rect" or not 0 < pr.data["corner_radius"] < min(pr.data["width"], pr.data["height"]) / 2
                        or not 0 < rise < depth < thickness or not 0 < offset < math.inf):
                    raise CadError(SPEC_INVALID, f"{f.name}: entry_flare needs a blind rounded rectangle with positive "
                                   "offset and 0 < entry depth < total depth < thickness")
                x0, x1, y0, y1 = pr.bbox2d
                if (profile.shape != "rect" or profile.data["corner_radius"]
                        or min(x0 - box.xmin, box.xmax - x1, y0 - box.ymin, box.ymax - y1) <= offset):
                    raise CadError(SPEC_INVALID, f"{f.name}: flared opening must stay inside rectangular stock")
                pocket["entry_flare"] = {"depth": rise, "offset": offset}
                # Parallel offset of a convex profile adds perimeter*t + pi*t^2 at each layer.
                volume -= rise * (pr.perimeter * offset / 2 + math.pi * offset**2 / 3)
            for name in ("width_tolerance", "floor_thickness_tolerance"):
                tolerance = getattr(f, name)
                if tolerance is None:
                    continue
                if not isinstance(base, ExtrudeBase) or bosses or f.depth == "through" or not 0 < depth < thickness:
                    raise CadError(SPEC_INVALID, f"{f.name}: {name} requires a blind pocket in a prismatic body")
                if name == "width_tolerance" and open_rect_pocket_axis(profile, pocket) is None:
                    if not (direction := end_groove_axis(profile, pocket)):
                        raise CadError(SPEC_INVALID, f"{f.name}: {name} requires a blind rectangular groove open at one or both ends")
                    pocket["end_groove_axis"] = direction
                if name == "floor_thickness_tolerance" and (f.face not in {"top", "bottom"} or at is not None):
                    raise CadError(SPEC_INVALID, f"{f.name}: {name} requires a pocket starting at the top or bottom stock face")
                lower, upper = ev(tolerance.lower), ev(tolerance.upper)
                if not (math.isfinite(lower) and math.isfinite(upper) and lower < upper):
                    raise CadError(SPEC_INVALID, f"{f.name}: {name} upper deviation must exceed lower deviation")
                pocket[name] = (lower, upper)
            pockets.append(pocket)
        elif isinstance(f, EdgeFinish):
            s = ev(f.size)
            if thickness is None and (not isinstance(base, ShaftBase) or f.edges != "points"):
                raise CadError(SPEC_INVALID, f"{f.feature} {f.name}: edge finishes on a shaft require explicit edge points")
            finish = {"name": f.name, "type": f.feature, "edges": f.edges, "size": s}
            if f.edges == "points":
                if f.arc_points:
                    if not isinstance(base, ExtrudeBase):
                        raise CadError(SPEC_INVALID, f"{f.name}: arc_points require an extruded base")
                    finish["arc_count"] = len(f.arc_points)
                points = [tuple(ev(value) for value in point) for point in (*f.points, *f.arc_points)]
                if not math.isfinite(s) or s <= 0 or len(points) != len(set(points)) or any(
                    not math.isfinite(value) for point in points for value in point
                ):
                    raise CadError(SPEC_INVALID, f"{f.name}: edge finishes need a positive size and distinct finite midpoints")
                finish["edge_points"] = points
            elif f.edges == "sheet_metal_free_corners":
                if (not isinstance(base, SheetMetalBase) or profile.shape != "rect" or profile.data["corner_radius"]
                        or len(bends) != 1 or abs(bends[0]["angle"] - 90) > 1e-9):
                    raise CadError(SPEC_INVALID, f"{f.name}: sheet_metal_free_corners requires a square-cornered base and one 90° flange")
                flange = bends[0]
                finish["edge_points"] = _single_flange_free_corners(profile.bbox2d, thickness, flange)
                corner = (1 - math.pi / 4) * s * s if f.feature == "fillet" else s * s / 2
                volume -= 4 * corner * thickness
            elif f.edges == "outer_vertical":
                if profile and profile.shape == "rect":
                    corner = (1 - math.pi / 4) * s * s if f.feature == "fillet" else s * s / 2
                    volume -= 4 * corner * thickness
            else:
                per = profile.perimeter if profile else 0
                volume -= per * ((1 - math.pi / 4) * s * s if f.feature == "fillet" else s * s / 2)
            finishes.append(finish)

    if isinstance(base, ShaftBase) and base.opposed_flats:
        from .shaft_flats import resolve_flats

        flats, removed = resolve_flats(base, steps, shaft_bores, finishes, ev)
        if shaft_feats or (shaft_chamfer and not base.opposed_flats.open_end) or any(not isinstance(f, EdgeFinish) for f in spec.features):
            raise CadError(CAPABILITY_UNSUPPORTED, "opposed flats require a plain turned body and separate rim fillets")
        shaft_feats.append(flats)
        volume -= removed

    if shaft_end_tapers and shaft_bores:
        _check_rounded_taper_land(steps, shaft_end_tapers, shaft_bores, finishes)

    if isinstance(base, ExtrudeBase) and not (bosses or pockets or finishes or gear):
        from .opposed_seats import opposed_seats

        # Each pair removed the same through pilot twice in the per-feature sum.
        for paired, _ in opposed_seats(holes, thickness).values():
            if paired.face == "top":
                volume += math.pi * paired.drill**2 / 4 * thickness

    if (isinstance(base, ExtrudeBase) and not bosses and not pockets and finishes
            and profile.shape == "rect" and not profile.data["corner_radius"]):
        volume -= _rect_chamfer_volume(box, finishes, holes, full_box=True)
    if (isinstance(base, ExtrudeBase) and not bosses and not pockets and finishes
            and profile.shape == "circle"):
        sizes = disk_rims(profile, thickness, finishes, holes)
        if sizes is not None:
            # Difference between a short cylinder and a 45 degree frustum.
            volume -= math.pi*sum(c*c*(profile.data["diameter"]/2-c/3) for c in sizes)
        else:
            from .disc_mass import stepped_rim_volume

            volume -= stepped_rim_volume(profile, thickness, holes, finishes) or 0.

    if (isinstance(base, (ExtrudeBase, SheetMetalBase)) and not bends and not bosses and not pockets and finishes
            and profile.shape in ("rect", "polygon") and not profile.data.get("corner_radius")
            and all(f["edges"] == "points" and (f["type"] == "fillet" or profile.shape == "polygon")
                    for f in finishes)):
        from .profile_clearance import rounded_boundary

        if boundary := rounded_boundary(profile, thickness, finishes):
            volume += boundary[1] * thickness
        elif isinstance(base, ExtrudeBase) and profile.shape == "polygon" and not gear:
            volume -= _polygon_end_chamfers(profile, box, finishes, holes)

    if isinstance(base, ExtrudeBase) and bosses:
        from .flange import flange_geometry
        from .prismatic_mass import estimate_prismatic_cuts

        flange = None if pockets else flange_geometry(profile, thickness, bosses, holes, finishes)
        removed = estimate_prismatic_cuts(profile, thickness, box, bosses, holes, pockets, finishes)
        if flange:
            volume -= flange["removed"]
            for hole in holes:
                if hole.face == "bottom":
                    volume += _hole_volume(hole)
                    hole.depth = thickness
                    volume -= _hole_volume(hole)
        elif removed is not None:
            volume += (sum(_hole_volume(h) for h in holes)
                       + sum(pk["profile"].area * pk["depth"] for pk in pockets) - removed)
            volume -= _boss_top_chamfer_volume(profile, thickness, box, bosses, holes, pockets, finishes)
        elif not pockets and holes:
            from .raised_plate import raised_geometry

            raised = raised_geometry(profile, thickness, bosses, holes, finishes)
            if raised is not None:
                # The bottom pilots emerge on the shoulder, outside the pad.
                volume -= raised[1]
                for hole in holes:
                    volume += _hole_volume(hole)
                    hole.depth = thickness
                    volume -= _hole_volume(hole)

    flared = any("entry_flare" in pk for pk in pockets)
    bevel_losses = {}
    if (isinstance(base, ExtrudeBase) and not (bosses or gear or flared) and pockets and finishes
            and all(isinstance(f, EdgeFinish) for f in feats[-len(finishes):])):
        from .bevel_mass import bevel_finish_losses

        bevel_losses = bevel_finish_losses(profile, box, pockets, holes, finishes) or {}
        volume -= sum(bevel_losses.values())
        if not bevel_losses and profile.shape == "circle":
            from .disc_mass import disc_finish_delta

            delta = disc_finish_delta(profile, thickness, pockets, holes, finishes)
            if delta is not None:
                volume += delta

    if isinstance(base, ExtrudeBase) and not (bosses or finishes or gear or flared) and len(pockets) >= 2:
        from .layered_mass import symmetric_pocket_volume

        layered = symmetric_pocket_volume(profile, box, holes, pockets)
        if layered is not None:
            volume = layered

    if isinstance(base, ExtrudeBase) and not (bosses or gear or flared) and len(pockets) >= 2:
        from .window_relief import window_relief_delta

        delta = window_relief_delta(profile, thickness, pockets, finishes)
        if delta is not None:
            volume += delta + sum(_open_groove_bore_overlap(p, holes, box)
                                  for p in pockets if p["face"] == "bottom")

    if isinstance(base, ExtrudeBase) and not (bosses or gear or flared) and len(pockets) in (6, 7) and len(holes) == 4:
        from .pickup_seat_mass import pickup_seat_volume

        seat = pickup_seat_volume(profile, thickness, pockets, holes, finishes)
        if seat is not None:
            volume = seat

    if isinstance(base, ExtrudeBase) and not bosses and len(pockets) == 1 and finishes and profile.shape == "polygon":
        from .arm_plate import arm_geometry
        try:
            _, removed, _ = arm_geometry(profile, thickness, pockets, holes, finishes)
        except ValueError:
            pass  # Not a full-length chamfered arm.
        else:
            volume -= removed
    if isinstance(base, ExtrudeBase) and not bosses and len(pockets) == 1:
        pocket = pockets[0]
        if pocket["profile"].shape == "slot" and not finishes:
            from .prismatic_mass import slot_overtravel

            volume += slot_overtravel(profile, pocket) * pocket["depth"]
        open_axis = open_rect_pocket_axis(profile, pocket)
        if pocket["through"] and pocket["profile"].data.get("corner_radius"):
            from .layered_mass import rounded_notch_overtravel

            overtravel = rounded_notch_overtravel(profile, pocket, holes, finishes)
            if overtravel is not None:
                volume += overtravel
        elif open_axis is not None and not pocket["through"]:
            length = box.size[0 if open_axis == "x" else 1]
            lo, hi = pocket["profile"].bbox2d[:2] if open_axis == "x" else pocket["profile"].bbox2d[2:]
            width = pocket["profile"].area / (hi - lo)
            volume += (hi - lo - length) * width * pocket["depth"]
            volume += _open_groove_bore_overlap(pocket, holes, box)
        elif (profile.shape == "rect" and not profile.data["corner_radius"] and 0 < pocket["depth"] < thickness
              and open_rect_edge_step(box, pocket) is not None):
            x0, x1, y0, y1 = pocket["profile"].bbox2d
            width = min(x1, box.xmax) - max(x0, box.xmin)
            height = min(y1, box.ymax) - max(y0, box.ymin)
            # Only material inside the stock can be removed. The reverse
            # through shanks already include the portion cut away by the step.
            volume += (pocket["profile"].area - width * height) * pocket["depth"]
            volume += _open_groove_bore_overlap(pocket, holes, box)
            if finishes:
                volume -= _rect_chamfer_volume(box, finishes, holes, step=pocket)
        elif finishes:
            from .end_channel import channel_sections

            if sections := channel_sections(profile, thickness, pocket, holes, finishes):
                volume += sections["finish_delta_mm3"]

    if isinstance(base, (SheetMetalBase, ExtrudeBase)) and not (bends or bosses or flared) and len(pockets) == 1:
        from .sheet_metal_mass import fork_volume

        if (fork := fork_volume(profile, thickness, pockets[0], holes, finishes)) is not None:
            volume = fork

    if isinstance(base, SheetMetalBase) and base.open_tray is None and not bosses and not finishes:
        from .sheet_metal_mass import folded_channel_volume

        folded_volume = folded_channel_volume(profile, box, thickness, bends, holes, pockets)
        if folded_volume is not None:
            volume = folded_volume

    if isinstance(base, ExtrudeBase) and not bosses and profile.shape == "polygon" and pockets:
        from .stepped_plate import stepped_geometry

        if plate := stepped_geometry(profile, thickness, pockets, holes, finishes):
            volume = plate["volume"]

    if (isinstance(base, ExtrudeBase) and not (bosses or gear or finishes) and pockets
            and all(pk["profile"].shape == "slot" for pk in pockets)):
        from .recessed_plate import recessed_geometry

        if recessed := recessed_geometry(profile, thickness, pockets, holes, finishes):
            volume = recessed["volume"]

    if (isinstance(base, (SheetMetalBase, ExtrudeBase)) and pockets and finishes
            and not (bends or bosses or gear or flared or spec.tube_stock)
            and all(isinstance(f, EdgeFinish) for f in feats[-len(finishes):])):
        from .sheet_metal_mass import window_geometry

        if windows := window_geometry(profile, thickness, pockets, holes, finishes):
            volume = windows["volume"]

    if spec.tube_stock:
        from .tube_stock import tube_volume

        volume = tube_volume(spec, profile, thickness, pockets, holes)
    if volume <= 0:
        raise CadError(SPEC_INVALID, f"resulting volume is not positive ({volume:.1f} mm³)",
                       hint="check pocket/hole depths against thickness")

    refs: dict[str, ResolvedRef] = {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0.0, 0.0, 0.0), auto=True)}
    if isinstance(base, ShaftBase):
        refs["AX_Main"] = ResolvedRef("AX_Main", "axis", (0.0, 0.0, 0.0), direction=(0.0, 0.0, 1.0), auto=True)
        refs["MP_End0"] = ResolvedRef("MP_End0", "plane", (0.0, 0.0, box.zmin), direction=(0.0, 0.0, -1.0), auto=True)
        refs["MP_End1"] = ResolvedRef("MP_End1", "plane", (0.0, 0.0, box.zmax), direction=(0.0, 0.0, 1.0), auto=True)
    else:
        zt, zb = (thickness, 0.0) if thickness is not None else (box.zmax, box.zmin)
        refs["MP_Top"] = ResolvedRef("MP_Top", "plane", (0.0, 0.0, zt), direction=(0.0, 0.0, 1.0), auto=True)
        refs["MP_Bottom"] = ResolvedRef("MP_Bottom", "plane", (0.0, 0.0, zb), direction=(0.0, 0.0, -1.0), auto=True)
    for m in mounts:
        o = face_point(m["face"], m["center"], box)
        rot = (0.0, 0.0, m["rotate"]) if m["face"] == "top" else (180.0, 0.0, -m["rotate"])
        refs[f"CS_{m['name']}"] = ResolvedRef(f"CS_{m['name']}", "csys", o, rot, auto=True)
    for r in spec.references:
        kind = REF_PREFIXES[r.name[:3]]
        if kind == "plane":
            n = FACE_NORMAL[r.face]
            pt = face_point(r.face, (0.0, 0.0), box)
            refs[r.name] = ResolvedRef(r.name, kind, pt, direction=tuple(float(c) for c in n))
        elif kind == "axis" and r.hole:
            rh = next(h for h in holes if h.name == r.hole)
            if r.index >= len(rh.instances):
                raise CadError(SPEC_INVALID, f"{r.name}: hole {r.hole} has only {len(rh.instances)} instances")
            inst = rh.instances[r.index]
            refs[r.name] = ResolvedRef(r.name, kind, inst.xyz, direction=tuple(float(-c) for c in inst.normal))
        else:
            origin = tuple(ev(c) for c in r.origin)  # type: ignore[union-attr]
            direction = tuple(ev(c) for c in r.direction) if r.direction else None
            refs[r.name] = ResolvedRef(r.name, kind, origin, tuple(ev(c) for c in r.rotate), direction)

    def _target(tgt: str, what: str) -> tuple[str, str]:
        kind, _, ref = tgt.partition(":")
        ok = (kind == "face" and ref in FACE_NORMAL and not isinstance(base, ShaftBase)) or \
             (kind == "hole" and any(h.name == ref for h in holes)) or \
             (kind == "pocket" and what == "roughness" and any(pk["name"] == ref and not pk["through"]
                                                               and pk["face"] == "top" for pk in pockets)) or \
             (kind == "step" and isinstance(base, ShaftBase) and ref.isdigit() and int(ref) < len(steps)) or \
             (kind == "bore" and isinstance(base, ShaftBase) and ref.isdigit() and int(ref) < len(base.bores)) or \
             (kind == "shoulder" and what.startswith("tolerance") and isinstance(base, ShaftBase) and ref.isdigit()
              and int(ref) < len(steps) - 1 and abs(steps[int(ref)][1] - steps[int(ref) + 1][1]) > 1e-9) or \
             (kind == "keyway" and what.startswith("tolerance") and isinstance(base, ShaftBase)
              and (any(f["kind"] == "keyway" and f["name"] == ref for f in shaft_feats)
                   or any(b.get("kw") and b["kw"]["name"] == ref for b in shaft_bores)))
        if not ok:
            raise CadError(SPEC_INVALID, f"{what}: invalid target {tgt!r}",
                           hint="face:<top|bottom|front|back|left|right>（非轴类）、hole:<孔名>、pocket:<顶面盲型腔名>（仅粗糙度，型腔底面）、step:<段号>、bore:<内孔序号>、"
                                "shoulder:<i>（轴类；仅几何公差，且第 i、i+1 段直径不同）、keyway:<键槽名>（仅几何公差，如对称度）")
        return kind, ref

    datums = [{"name": d.name, "target": d.target, "kind": _target(d.target, f"datum {d.name}")[0]}
              for d in spec.datums]
    geotols = []
    for g in spec.tolerances:
        kind, _ = _target(g.target, f"tolerance {g.type}")
        val = ev(g.value)
        dia = g.type in ("position", "coaxiality") and kind in ("hole", "step", "bore")
        geotols.append({"type": g.type, "value": val, "target": g.target, "kind": kind, "datums": list(g.datums),
                        "symbol": GEOTOL_SYMBOL[g.type], "zone": f"{'Φ' if dia else ''}{val:g}",
                        "text": " | ".join([GEOTOL_SYMBOL[g.type], f"{'Φ' if dia else ''}{val:g}", *g.datums])})
    rough = [{"target": r.target, "kind": _target(r.target, "roughness")[0], "ra": ev(r.ra)} for r in spec.roughness]

    spl = [f for f in shaft_feats if f["kind"] == "spline"]
    if len(spl) > 1 or (spl and any(f["kind"] == "gear" for f in shaft_feats)):
        raise CadError(CAPABILITY_UNSUPPORTED, "一根轴上暂只支持一处花键，且不与齿轮段同在（参数表只有一张）")
    if spl and (shaft_bores or flange_holes):
        raise CadError(CAPABILITY_UNSUPPORTED, "空心轴（内孔）暂不支持花键", hint="拆成实心轴，或人工建模")
    for f in shaft_feats:
        if f["kind"] != "spline" and spl and f["step"] == spl[0]["step"]:
            raise CadError(SPEC_INVALID, f"{f['name']} 不能与花键 {spl[0]['name']} 在同一轴段 {f['step']}",
                           hint="花键段上不再开键槽/环槽/螺纹")
    if (shaft_bores or flange_holes) and any(f["kind"] == "gear" for f in shaft_feats):
        raise CadError(CAPABILITY_UNSUPPORTED, "空心轴（内孔）暂不支持同时带齿轮",
                       hint="套类零件先用内孔 + 环槽/外螺纹/键槽；或拆成实心轴")
    for f in shaft_feats:
        if f["kind"] == "keyway" and (shaft_bores or flange_holes):
            # 空心轴主视图全剖：键槽转到上方（−Y，SW 轴类主视图朝上，同轮毂键槽），剖切面过键槽、主视图显示槽深
            if round(f["angle"]) % 360 not in (0, 270):
                raise CadError(SPEC_INVALID, f"{f['name']}: 空心轴键槽朝向固定为主视图上方（angle 缺省或 270）")
            f["angle"] = 270.0
    for f in shaft_feats:  # 外螺纹段：小径处壁厚 ≥ 1 mm；环槽、键槽同理
        if f["kind"] in ("thread", "groove", "keyway") and shaft_bores:
            r_in = max((b["d"] / 2 for b in shaft_bores if b["z0"] < f["z1"] - 1e-9 and b["z1"] > f["z0"] + 1e-9), default=0.0)
            r_root = {"thread": lambda: f["d1"] / 2, "groove": lambda: f["d2"] / 2,
                      "keyway": lambda: f["d"] / 2 - f["depth"]}[f["kind"]]()
            if r_in and r_root - r_in < 1.0:
                what = {"thread": "螺纹小径", "groove": "槽底", "keyway": "键槽底"}[f["kind"]]
                raise CadError(SPEC_INVALID, f"{f['name']}: 内孔 Φ{2 * r_in:g} 处壁厚不足 1 mm（{what}距轴线 {r_root:g}）")
    if gear is not None and spec.gear is not None and spec.gear.bore_spline is not None:
        _gear_bore_spline(spec.gear.bore_spline, gear, holes, pockets, box)
        bs = gear["spline"]
        volume -= (_poly_area(bs["points"]) - math.pi * bs["d"] ** 2 / 4) * (box.zmax - box.zmin)
    heat = _heat_treatment(spec, steps)
    shoulder_fillets = _shoulder_fillets(base, steps, shaft_feats, ev) if isinstance(base, ShaftBase) else []
    resolved = ResolvedPart(
        heat=heat, datums=datums, geotols=geotols, roughness=rough, mounts=mounts, flat_box=flat_box, tray=tray,
        name=spec.name, part_no=spec.part_no, title=spec.title, material=spec.material, density=dens,
        bevel_finish_losses_mm3=bevel_losses, tube_stock=spec.tube_stock,
        category=spec.category, surface_treatment=spec.surface_treatment, base_type=base.type,
        cylinder_seat=spec.cylinder_seat.model_dump(exclude_none=True) if spec.cylinder_seat else None,
        parameters=params, bbox=box, volume_mm3=volume, mass_kg=volume * 1e-9 * dens, thickness=thickness,
        profile=profile, holes=holes, pockets=pockets, bosses=bosses, finishes=finishes, references=refs,
        flat_pattern=flat, bends=bends, shaft_steps=steps, shaft_end_tapers=shaft_end_tapers, properties=dict(spec.properties),
        shaft_tolerances=[s.tolerance for s in base.steps] if isinstance(base, ShaftBase) else [],
        shaft_diameter_deviations=shaft_diameter_deviations,
        shaft_chamfer=shaft_chamfer, shaft_features=shaft_feats, center_holes=center_holes, shaft_bores=shaft_bores, end_holes=end_holes, cross_holes=cross_holes, flange_holes=flange_holes, shoulder_fillets=shoulder_fillets,
        **({"casting": _casting_info(spec)} if spec.casting else {}), gear=gear,
        **({"weld_bodies": [asdict(b) for b in wr.bodies], "welds": wr.welds, "cut_list": wr.cut_list,
            "weld_findings": wr.findings,
            "weld_options": {"end_caps": base.end_caps, "open_ends": wr.open_ends,
                             "stress_relief": base.stress_relief, "process": base.weld_process}}
           if isinstance(base, WeldmentBase) else {}),
    )
    from .clevis import corrected_clevis
    return corrected_clevis(spec, resolved)


def bend_development(thickness: float, radius: float, k_factor: float, angle: float) -> tuple[float, float]:
    """Bend allowance and outside setback in mm for an outside-dimension flange."""
    theta = math.radians(angle)
    return theta * (radius + k_factor * thickness), (radius + thickness) * math.tan(theta / 2)


def flange_development(length: float, allowance: float, setback: float) -> tuple[float, float]:
    """Blank extension and bend centerline inset from the corresponding base edge."""
    inset = setback - allowance / 2
    return length - 2 * inset, inset


def sheet_metal_open_section(part: ResolvedPart) -> dict[str, Any] | None:
    """Locate the open material boundary for a rectangular blank with parallel right-angle bends."""
    profile, bends, thickness = part.profile, part.bends, part.thickness
    if (not profile or profile.shape != "rect" or profile.data["corner_radius"] or not 1 <= len(bends) <= 2
            or any(bend["expect_z"] is None for bend in bends)):
        return None
    edges = {bend["edge"]: bend for bend in bends}
    if len(edges) != len(bends):
        return None
    if len(edges) == 1:
        along_x = next(iter(edges)) in ("left", "right")
    elif set(edges) == {"left", "right"}:
        along_x = True
    elif set(edges) == {"front", "back"}:
        along_x = False
    else:
        return None

    x0, x1, y0, y1 = profile.bbox2d
    if along_x:
        low, high, across, width, axis = x0, x1, y0, y1 - y0, 1
        low_edge, high_edge = "left", "right"
    else:
        low, high, across, width, axis = y0, y1, x0, x1 - x0, 0
        low_edge, high_edge = "front", "back"

    if len(bends) == 1:
        bend = bends[0]
        up = bend["direction"] == "up"
        free, corner = (high, low) if bend["edge"] == low_edge else (low, high)
        base = 0.0 if up else thickness
        end = bend["length"] if up else thickness - bend["length"]
        profile_points = [(free, base), (corner, base), (corner, end)]
        stock_segment, stock_z = 0, 1 if up else -1
    else:
        first, last = edges[low_edge], edges[high_edge]
        first_down = first["direction"] == "down"
        last_down = last["direction"] == "down"
        # Trace the bottom face of the stock. A downward return shares the bend's inner boundary
        # with that face, so its vertical segment is one thickness inside the finished extent.
        a, b = low + thickness * first_down, high - thickness * last_down
        if b <= a:
            return None
        a_end = thickness - first["length"] if first_down else first["length"]
        b_end = thickness - last["length"] if last_down else last["length"]
        profile_points = [(a, a_end), (a, 0.0), (b, 0.0), (b, b_end)]
        stock_segment, stock_z = 1, 1

    section = [(u, across, z) if along_x else (across, u, z) for u, z in profile_points]
    return {"section": section, "axis": axis, "width": width, "stock_segment": stock_segment, "stock_z": stock_z}


def _single_flange_free_corners(bounds, thickness, flange):
    """Midpoints of the sheet-thickness edges at the two free ends of an L bracket."""
    x0, x1, y0, y1 = bounds
    end_z = flange["length"] if flange["direction"] == "up" else thickness - flange["length"]
    half = thickness / 2
    edge = flange["edge"]
    if edge in ("left", "right"):
        base_x, flange_x = (x1, x0 + half) if edge == "left" else (x0, x1 - half)
        return [(base_x, y, half) for y in (y0, y1)] + [(flange_x, y, end_z) for y in (y0, y1)]
    base_y, flange_y = (y1, y0 + half) if edge == "front" else (y0, y1 - half)
    return [(x, base_y, half) for x in (x0, x1)] + [(x, flange_y, end_z) for x in (x0, x1)]


def _check_rounded_taper_land(steps, tapers, bores, finishes):
    """Screen the flat annulus at a selected outer end fillet, in the meridian plane."""
    for side, (length, tip) in tapers.items():
        start = side == "start"
        end_z = 0.0 if start else sum(step[0] for step in steps)
        opening = max((b["d"] for b in bores if b["z0" if start else "z1"] == end_z), default=0.)
        if not opening:
            continue
        slope = (steps[0 if start else -1][1] - tip) / (2 * length)
        for finish in finishes:
            if finish["type"] != "fillet" or not any(
                abs(z - end_z) < 1e-7 and abs(math.hypot(x, y) - tip / 2) < 1e-7
                for x, y, z in finish["edge_points"]
            ):
                continue
            # Arc centre is one radius behind the end face and one radius
            # normal to the cone. Use 1/(hypot(1,k)+k) to avoid cancellation.
            inset = finish["size"] / (math.hypot(1, slope) + slope)
            land = (tip - opening) / 2 - inset
            if land < MIN_SHAFT_BORE_WALL_MM:
                raise CadError(SPEC_INVALID, f"{side} 锥端圆角后径向余壁 {land:g} mm < {MIN_SHAFT_BORE_WALL_MM:g} mm")


def _shaft_bore_volume(bores: list[dict[str, Any]]) -> float:
    """Union of coaxial circular cuts. Keyways, splines and edge finishes remain separate estimates."""
    bounds = sorted({z for bore in bores for z in (bore["z0"], bore["z1"])})
    cuts = []
    for start, end in zip(bounds, bounds[1:]):
        # Each slab has a constant section. The largest active bore contains
        # all smaller ones, including a through pilot under either counterbore.
        diameter = max((b["d"] for b in bores if b["z0"] <= start and end <= b["z1"]), default=0.0)
        cuts.append(math.pi * diameter * diameter / 4 * (end - start))
    return math.fsum(cuts)


def shaft_bore_wall(steps: list[tuple[float, float]], z0: float, z1: float, diameter: float) -> float:
    """Minimum radial wall along the axial span of a concentric bore."""
    start, wall = 0.0, math.inf
    for length, outside in steps:
        end = start + length
        if start < z1 - 1e-9 and end > z0 + 1e-9:
            wall = min(wall, (outside - diameter) / 2)
        start = end
    return wall


def _shoulder_fillets(base, steps, shaft_feats, ev) -> list[dict[str, Any]]:
    """每个轴肩的根部（小端一侧）倒圆 R；该处小端有环槽紧靠轴肩时不倒（槽已让开砂轮/刀具）。"""
    R = ev(base.shoulder_fillet)
    if R <= 0:
        return []
    out, z = [], 0.0
    for i in range(len(steps) - 1):
        z += steps[i][0]
        (La, da), (Lb, db) = steps[i], steps[i + 1]
        if abs(da - db) < 1e-9:
            continue
        small = i if da < db else i + 1
        if any(f["kind"] == "groove" and f["step"] == small and (abs(f["z1"] - z) < 1e-6 or abs(f["z0"] - z) < 1e-6)
               for f in shaft_feats):
            continue
        h = abs(da - db) / 2
        if R > h - 0.2 or R > steps[small][0] / 2:
            raise CadError(SPEC_INVALID, f"轴肩圆角 R{R:g} 太大：轴段 {i}/{i + 1} 处台阶高 {h:g}、小端段长 {steps[small][0]:g}",
                           hint="减小 shoulder_fillet")
        out.append({"z": z, "r": min(da, db) / 2, "R": R, "step": small})
    return out


def _heat_treatment(spec: PartSpec, steps) -> dict[str, Any]:
    ht = spec.heat_treatment
    if ht is None:
        return {}
    tbl = materials.HEAT_TREATMENT.get(spec.material)
    out: dict[str, Any] = {"text": "", "local": []}
    if ht.process != "none":
        hard = ht.hardness or (tbl or {}).get(ht.process)
        if hard is None:
            raise CadError(SPEC_INVALID, f"材料 {spec.material} 没有 {materials.HEAT_PROCESS[ht.process]}的经验硬度，请给出 hardness",
                           hint=f"有经验值的材料：{sorted(materials.HEAT_TREATMENT)}")
        out["text"] = f"{materials.HEAT_PROCESS[ht.process]} {hard}"
    if ht.local:
        if tbl is None and any(lh.hardness is None or lh.depth is None for lh in ht.local):
            raise CadError(SPEC_INVALID, f"材料 {spec.material} 不宜表面淬火或没有经验值：请给出 hardness 与 depth，或改用 45#/40Cr")
        if not steps:
            raise CadError(SPEC_INVALID, "局部淬火目前只支持轴类（target = step:<段号>）")
    for lh in ht.local:
        try:
            i = int(lh.target.split(":", 1)[1]) if lh.target.startswith("step:") else -1
        except ValueError:
            i = -1
        if not 0 <= i < len(steps):
            raise CadError(SPEC_INVALID, f"局部淬火 target {lh.target!r} 须为 step:<0..{len(steps) - 1}>")
        h0, d0 = (tbl or {}).get("local_induction", (None, None))
        z0 = sum(L for L, _ in steps[:i])
        how = "高频感应淬火" if lh.method == "induction" else "火焰淬火"
        out["local"].append({"step": i, "z0": z0, "z1": z0 + steps[i][0], "method": lh.method,
                             "text": f"{how} {lh.hardness or h0}，淬硬层深 {lh.depth or d0}"})
    return out


def shaft_thread_points(p: "ResolvedPart", f: dict) -> tuple[list[float], list[float]]:
    """轴外螺纹的选边点（模型坐标 mm，CAD 无关）：
    (螺纹圆柱面在起始端的圆边上一点, 起始端面上一条圆边上一点)。轴端有倒角时圆柱面的端边在倒角处、端面边为倒角小圆。"""
    Ltot, c, r = p.bbox.zmax, p.shaft_chamfer or 0.0, f["d"] / 2
    if f["side"] == "end":
        z = f["z1"]
        on_end = abs(z - Ltot) < 1e-6 and c > 0
        return [r, 0.0, z - c if on_end else z], [r - c if on_end else r, 0.0, z]
    z = f["z0"]
    on_end = z < 1e-6 and c > 0
    return [r, 0.0, z + c if on_end else z], [r - c if on_end else r, 0.0, z]


def _cross_holes(base, steps, feats, bores, chamfer, ev) -> list[dict[str, Any]]:
    """径向横孔：位置、孔径、深度校验；不与键槽/环槽/螺纹/其它横孔重叠，离轴肩/端面（含倒角）≥ 1 mm。"""
    from ..standards import ext_thread
    out: list[dict[str, Any]] = []
    Lt = sum(L for L, _ in steps)
    for k, h in enumerate(base.cross_holes):
        name = f"XH{k + 1}"
        i = h.step
        if not 0 <= i < len(steps):
            raise CadError(SPEC_INVALID, f"cross_holes[{k}]: step {i} 超出范围 0..{len(steps) - 1}")
        if (h.diameter is None) == (h.size is None):
            raise CadError(SPEC_INVALID, f"cross_holes[{k}]: diameter（光孔）与 size（螺孔）须且只能给一个")
        L, D = steps[i]
        sz0 = sum(LL for LL, _ in steps[:i])
        pos = ev(h.position) if h.position is not None else L / 2
        thread = None
        if h.size is not None:
            d, pitch, _, _ = ext_thread(h.size)
            hole = round(d - pitch, 2)
            thread = {"size": h.size, "d": d, "pitch": pitch, "tol": h.tolerance or "6H"}
        else:
            d = hole = ev(h.diameter)
        through = h.depth is None
        r_in = max((b["d"] / 2 for b in bores if b["z0"] < sz0 + pos + d / 2 and b["z1"] > sz0 + pos - d / 2), default=0.0)
        depth = drill = None
        if not through:
            depth = ev(h.depth)
            drill = ev(h.drill_depth) if h.drill_depth is not None else (depth + math.ceil(0.5 * d) if thread else depth)
            if depth <= 0 or drill < depth:
                raise CadError(SPEC_INVALID, f"横孔 {name}：孔深须 > 0（螺孔底孔深 ≥ 螺纹深）")
            if r_in > 0:
                raise CadError(CAPABILITY_UNSUPPORTED, f"横孔 {name}：空心轴/套类上只支持通孔", hint="去掉 depth")
            if drill > D - 2:
                raise CadError(SPEC_INVALID, f"横孔 {name} 深 {drill:g} 超过轴径 Φ{D:g}", hint="改通孔（去掉 depth）")
        if d > 0.5 * D:
            raise CadError(SPEC_INVALID, f"横孔 {name} Φ{d:g} 大于轴段 {i}（Φ{D:g}）直径的一半，轴被削弱过多",
                           hint="减小孔径或加大轴径")
        edge0 = chamfer if i == 0 else 0.0
        edge1 = chamfer if i == len(steps) - 1 else 0.0
        if pos - d / 2 < edge0 + 1 - 1e-9 or pos + d / 2 > L - edge1 - 1 + 1e-9:
            raise CadError(SPEC_INVALID, f"横孔 {name}：孔边离轴段 {i} 端面（含倒角）须 ≥ 1 mm",
                           hint=f"position 取 {edge0 + 1 + d / 2:g}–{L - edge1 - 1 - d / 2:g}")
        z = sz0 + pos
        for f in feats:
            if f["step"] == i and f["kind"] != "gear" and f["z0"] - 1 < z + d / 2 and z - d / 2 < f["z1"] + 1:
                raise CadError(SPEC_INVALID, f"横孔 {name} 与 {f['name']} 重叠（间距须 ≥ 1 mm）")
            if f["kind"] == "gear" and f["step"] == i:
                raise CadError(CAPABILITY_UNSUPPORTED, f"横孔 {name} 不能开在齿轮段上")
        for o in out:
            if abs(o["z"] - z) < (o["d"] + d) / 2 + 1:
                raise CadError(SPEC_INVALID, f"横孔 {name} 与 {o['name']} 重叠")
        if r_in > 0 and D / 2 - r_in < 1:
            raise CadError(SPEC_INVALID, f"横孔 {name}：壁厚不足")
        if r_in > 0 and hole / 2 > r_in:
            raise CadError(CAPABILITY_UNSUPPORTED, f"横孔 {name} Φ{hole:g} 大于内孔 Φ{2 * r_in:g}（剖视画法未支持）")
        tol = "" if thread else (h.tolerance or "")
        if thread:
            code = f"{h.size.replace('x', '×')}-{thread['tol']}"
            callout = f"{code} 通" if through else f"{code}↓{depth:g} 孔↓{drill:g}"
        else:
            callout = f"Φ{d:g}{tol} 通" if through else f"Φ{d:g}{tol}↓{depth:g}"
        wall = 2 * math.sqrt(max(D * D / 4 - hole * hole / 4, 0)) - (2 * r_in if r_in else 0)
        vol = math.pi * hole * hole / 4 * (wall if through else drill)
        if h.at_assembly:
            callout += " 配作"
        out.append({"name": name, "step": i, "z": z, "d": d, "hole": hole, "D": D, "through": through,
                    "at_assembly": h.at_assembly, "dir": h.direction,
                    "depth": depth, "drill": drill, "thread": thread, "tol": tol, "callout": callout, "volume": vol,
                    "pos": pos})
    return out
