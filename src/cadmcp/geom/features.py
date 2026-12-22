"""从 B-rep 认出平面、孔、外圆，并给出由几何决定的编号。CAD 无关，坐标为产品（STEP）坐标系，长度 mm。

只下几何能证明的结论：圆柱面围满一周才算孔或外圆，未满一周的记为 arc；孔端是否开口用点在实体内外判断，
判断不了记 None（未决）。样条面等其他曲面不识别，只计数，不能据此说“没有孔”。

编号 = 类型-几何摘要@文件摘要。几何摘要只由取整后的位置、方向、尺寸算出，与遍历顺序无关；
文件内容变了，@ 后面的部分就变，旧编号随之失效。两个对象几何完全重合时编号相同，标 ambiguous。
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from typing import Any

from . import require
from .step_io import IDENTITY, StepModel, StepNode, compose

LINEAR_TOL = 0.01  # mm：同轴、首尾相接、直径相同的判断。小于常见配合间隙，大于 STEP 往返误差
PARALLEL_TOL = 1e-4  # 两轴方向夹角的正弦（约 0.006°）
FULL_TURN_TOL = 1e-3  # rad：围满一周允许缺的角度
PROBE_AXIAL = 0.05  # mm：判断孔端开口时探测点离孔端的距离。轴向大于径向，斜面、曲面上的孔口也能落到实体外
PROBE_RADIAL = 0.005  # mm：探测点离孔壁的距离
CLASSIFY_TOL = 1e-4  # mm：点在实体内外判断的容差
BOTTOM_DEPTH = 1.2  # 盲孔锥底、球底的深度不超过半径的这个倍数（118° 钻尖 0.6，90° 锥底和球底 1.0）
OUTLINE_DEFLECTION = 0.02  # mm：曲线轮廓折线化的弦高误差
POSITION_DIGITS = 4  # 编号所用坐标、尺寸的小数位（mm）
DIRECTION_DIGITS = 6
KINDS = {"solids": "SO", "planes": "PL", "holes": "HO", "bosses": "BO", "arcs": "AR"}


# ---------------- 小工具 ----------------
def dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


def cross(a, b) -> list[float]:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def unit(v) -> list[float]:
    n = math.hypot(*v)
    return [x / n for x in v]


def along(p, d, t: float) -> list[float]:
    return [a + b * t for a, b in zip(p, d)]


def in_plane_x(normal) -> list[float]:
    """平面内的缺省 X 方向：坐标系 X 轴在面内的投影；面法向接近 X 轴时改用 Y 轴。"""
    base = [1.0, 0.0, 0.0] if abs(normal[0]) < 0.9 else [0.0, 1.0, 0.0]
    k = dot(base, normal)
    return unit([b - k * n for b, n in zip(base, normal)])


def _positive(d) -> bool:
    """方向的规范符号：第一个不为零的分量为正。"""
    return next((c > 0 for c in d if abs(c) > 1e-6), True)


def _xyz(p) -> list[float]:
    return [p.X(), p.Y(), p.Z()]


def _round(values, digits: int) -> list[float]:
    return [round(v, digits) + 0.0 for v in values]


def _explore(shape, kind) -> list:
    from OCP.TopExp import TopExp_Explorer

    out, explorer = [], TopExp_Explorer(shape, kind)
    while explorer.More():
        out.append(explorer.Current())
        explorer.Next()
    return out


# ---------------- 单个实体（定义坐标系） ----------------
def _loops(face, origin, x, y) -> list:
    """平面的全部边界：整圆记 {c, r}，其余记顶点折线；坐标在 (origin, x, y) 平面系内。"""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepTools import BRepTools_WireExplorer
    from OCP.GCPnts import GCPnts_TangentialDeflection
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line
    from OCP.TopAbs import TopAbs_REVERSED, TopAbs_WIRE
    from OCP.TopoDS import TopoDS

    def flat(p) -> list[float]:
        d = [a - b for a, b in zip(_xyz(p), origin)]
        return _round((dot(d, x), dot(d, y)), POSITION_DIGITS)

    out = []
    for item in _explore(face, TopAbs_WIRE):
        curves, walker = [], BRepTools_WireExplorer(TopoDS.Wire(item), face)
        while walker.More():
            edge = walker.Current()
            curves.append((BRepAdaptor_Curve(edge), edge.Orientation() == TopAbs_REVERSED))
            walker.Next()
        if not curves:
            continue
        if all(c.GetType() == GeomAbs_Circle for c, _ in curves):
            rings = [(flat(c.Circle().Location()), c.Circle().Radius()) for c, _ in curves]
            (center, r), turn = rings[0], sum(c.LastParameter() - c.FirstParameter() for c, _ in curves)
            if (all(math.dist(center, p) <= LINEAR_TOL and abs(r - q) <= LINEAR_TOL for p, q in rings)
                    and abs(turn - 2 * math.pi) <= FULL_TURN_TOL):
                out.append({"c": center, "r": round(r, POSITION_DIGITS)})
                continue
        points: list = []
        for curve, back in curves:
            if curve.GetType() == GeomAbs_Line:
                row = [curve.Value(curve.FirstParameter()), curve.Value(curve.LastParameter())]
            else:
                sampler = GCPnts_TangentialDeflection(curve, 0.2, OUTLINE_DEFLECTION)
                row = [sampler.Value(i) for i in range(1, sampler.NbPoints() + 1)]
            points += [flat(p) for p in (row[::-1] if back else row)][:-1]
        out.append(points)
    return out


def _full(arcs: list[tuple[float, float]]) -> tuple[bool, float]:
    """[(中点角, 半宽)] 的并集 → (是否围满一周, 覆盖角度 rad)。"""
    spans = []
    for mid, half in arcs:
        if half >= math.pi - FULL_TURN_TOL / 2:
            return True, 2 * math.pi
        lo = (mid - half) % (2 * math.pi)
        spans += [(lo, min(lo + 2 * half, 2 * math.pi))]
        if lo + 2 * half > 2 * math.pi:
            spans.append((0.0, lo + 2 * half - 2 * math.pi))
    covered = end = 0.0
    for lo, hi in sorted(spans):
        covered += max(0.0, hi - max(lo, end))
        end = max(end, hi)
    return covered >= 2 * math.pi - FULL_TURN_TOL, covered


def _axes(rows: list[dict]) -> list[list[dict]]:
    """把回转面按轴线归组，组内统一轴线基点和方向，并把轴向位置、角度换算到该轴线上。"""
    for row in rows:
        d = row["d"] if _positive(row["d"]) else [-v for v in row["d"]]
        row["foot"] = along(row["p"], d, -dot(row["p"], d))  # 轴线上离原点最近的点
        row["canon"] = d
    rows.sort(key=lambda r: (r["foot"], r["canon"], r["r"], r["t"]))
    groups: list[list[dict]] = []
    for row in rows:
        middle = along(row["p"], row["d"], sum(row["t"]) / 2)
        home = None
        for group in reversed(groups):
            p, d = group[0]["foot"], group[0]["canon"]
            if row["foot"][0] - p[0] > 1.0:  # 已按基点 X 排序，更早的组只会更远
                break
            off = [a - b for a, b in zip(middle, p)]
            if (math.hypot(*cross(d, row["d"])) <= PARALLEL_TOL
                    and math.hypot(*cross(off, d)) <= LINEAR_TOL):
                home = group
                break
        if home is None:
            groups.append(home := [])
        home.append(row)
    for group in groups:
        p, d = group[0]["foot"], group[0]["canon"]
        x = in_plane_x(d)
        y = cross(d, x)
        for row in group:
            sign = 1.0 if dot(row["d"], d) > 0 else -1.0
            base = dot([a - b for a, b in zip(row["p"], p)], d)
            ends = sorted((base + sign * t, r) for t, r in zip(row["t"], row["r"]))
            row.update(t=[e[0] for e in ends], r=[e[1] for e in ends], line=(p, d),
                       arc=(math.atan2(dot(row["mid"], y), dot(row["mid"], x)), row["half"]))
    return groups


def _bands(group: list[dict]) -> tuple[list[dict], list[dict]]:
    """同轴的面 → (围满一周的回转段, 未满一周的圆柱段)。同半径、轴向相接的圆柱面片合成一段。"""
    merged: list[dict] = []
    for row in sorted(group, key=lambda r: (r["type"], r["concave"], [round(v, 3) for v in r["r"]], r["t"])):
        last = merged[-1] if merged else None
        same = last and (last["type"], last["concave"]) == (row["type"], row["concave"]) and all(
            abs(a - b) <= LINEAR_TOL for a, b in zip(last["r"], row["r"]))
        if same and (row["t"][0] <= last["t"][1] + LINEAR_TOL if row["type"] == "cylinder" else
                     all(abs(a - b) <= LINEAR_TOL for a, b in zip(last["t"], row["t"]))):
            last["t"][1] = max(last["t"][1], row["t"][1])
            last["arcs"].append(row["arc"])
        else:
            merged.append(dict(type=row["type"], concave=row["concave"], r=list(row["r"]), t=list(row["t"]),
                               arcs=[row["arc"]], line=row["line"]))
    full, partial = [], []
    for band in merged:
        band["full"], band["turn"] = _full(band.pop("arcs"))
        if band["full"]:
            full.append(band)
        elif band["type"] == "cylinder":
            partial.append(band)
    return full, partial


def _chains(bands: list[dict]) -> list[list[dict]]:
    """首尾相接的同轴段连成一个台阶孔或台阶轴；圆角（torus）须两端半径也对得上。"""
    chains: list[list[dict]] = []
    for band in sorted(bands, key=lambda b: (b["t"], b["r"])):
        near = [c for c in chains if abs(c[-1]["t"][1] - band["t"][0]) <= LINEAR_TOL and (
            "torus" not in (c[-1]["type"], band["type"]) or abs(c[-1]["r"][1] - band["r"][0]) <= LINEAR_TOL)]
        if near:
            min(near, key=lambda c: abs(c[-1]["r"][1] - band["r"][0])).append(band)
        else:
            chains.append([band])
    return [c for c in chains if any(b["type"] == "cylinder" for b in c)]


def _rim(center, r: float) -> tuple:
    return (*_round(center, 2), round(r, 2))


def _rims(planes: list[dict]) -> dict[tuple, list]:
    """平面上的整圆边界 → 平面外法向。孔端落在垂直于轴线的平面上时直接查表，不必做点分类（每点约 2 ms）。"""
    out: dict[tuple, list] = {}
    for row in planes:
        for loop in row["loops"]:
            if isinstance(loop, dict):
                (u, v), y = loop["c"], cross(row["normal"], row["x"])
                center = [a + u * b + v * c for a, b, c in zip(row["at"], row["x"], y)]
                out.setdefault(_rim(center, loop["r"]), []).append(row["normal"])
    return out


def _opening(inside, rims: dict, chain: list[dict], end: int) -> bool | None:
    """孔的一端（0 低端、1 高端）是否开口；None = 判断不了。"""
    p, d = chain[0]["line"]
    x = in_plane_x(d)
    y = cross(d, x)
    out = 1.0 if end else -1.0
    t, r = chain[-end]["t"][end], chain[-end]["r"][end]
    facing = {round(out * dot(n, d), 6) for n in rims.get(_rim(along(p, d, t), r), ())}
    if facing in ({1.0}, {-1.0}):  # 平面朝外是孔口，朝孔内是孔底
        return facing == {1.0}
    center = along(p, d, t + out * PROBE_AXIAL)
    ring = r + PROBE_RADIAL
    around = [inside([c + ring * (math.cos(a) * u + math.sin(a) * v) for c, u, v in zip(center, x, y)])
              for a in (0.1, 1.67, 3.24, 4.81)]
    if not any(around):
        return True
    if all(around) and (inside(center) or inside(along(p, d, t + out * BOTTOM_DEPTH * r))):
        return False
    return None


def _solid(shape) -> dict[str, Any]:
    """一个实体在自身坐标系里的识别结果。"""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.BRepGProp import BRepGProp
    from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Plane, GeomAbs_Torus
    from OCP.gp import gp_Pnt
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_FACE, TopAbs_IN, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    volume = props.Mass()
    faces = [TopoDS.Face(f) for f in _explore(shape, TopAbs_FACE)]
    planes, turned, other = [], [], Counter()
    for face in faces:
        surface = BRepAdaptor_Surface(face, True)
        # 实体整体反向（体积为负）时面的朝向也反着
        flip = (face.Orientation() == TopAbs_REVERSED) != (volume < 0)
        kind = surface.GetType()
        if kind == GeomAbs_Plane:
            frame = surface.Plane().Position()
            normal = cross(_xyz(frame.XDirection()), _xyz(frame.YDirection()))
            if flip:
                normal = [-v for v in normal]
            area = GProp_GProps()
            BRepGProp.SurfaceProperties_s(face, area)
            at, x = _xyz(area.CentreOfMass()), in_plane_x(normal)
            planes.append(dict(at=at, normal=normal, x=x, area=abs(area.Mass()),
                               loops=_loops(face, at, x, cross(normal, x))))
            continue
        if kind not in (GeomAbs_Cylinder, GeomAbs_Cone, GeomAbs_Torus):
            other[str(kind).rpartition("_")[2].casefold()] += 1
            continue
        u0, u1 = surface.FirstUParameter(), surface.LastUParameter()
        v0, v1 = surface.FirstVParameter(), surface.LastVParameter()
        body, name = ((surface.Cylinder(), "cylinder") if kind == GeomAbs_Cylinder else
                      (surface.Cone(), "cone") if kind == GeomAbs_Cone else (surface.Torus(), "torus"))
        frame = body.Position()
        X, Y = _xyz(frame.XDirection()), _xyz(frame.YDirection())
        if name == "cylinder":
            t, r = [v0, v1], [body.Radius()] * 2
        elif name == "cone":
            a = body.SemiAngle()
            t, r = [v * math.cos(a) for v in (v0, v1)], [body.RefRadius() + v * math.sin(a) for v in (v0, v1)]
        else:
            t = [body.MinorRadius() * math.sin(v) for v in (v0, v1)]
            r = [body.MajorRadius() + body.MinorRadius() * math.cos(v) for v in (v0, v1)]
        # 左手坐标系的曲面自然法向朝轴线；再叠加面的朝向
        turned.append(dict(type=name, concave=name != "torus" and frame.Direct() == flip, p=_xyz(frame.Location()),
                           d=_xyz(frame.Direction()), t=t, r=r, half=(u1 - u0) / 2,
                           mid=[math.cos((u0 + u1) / 2) * a + math.sin((u0 + u1) / 2) * b for a, b in zip(X, Y)]))

    classifier = BRepClass3d_SolidClassifier(shape)

    def inside(p) -> bool:
        classifier.Perform(gp_Pnt(*p), CLASSIFY_TOL)
        return (classifier.State() == TopAbs_IN) != (volume < 0)

    holes, bosses, arcs, rims = [], [], [], _rims(planes)
    for group in _axes(turned):
        full, partial = _bands(group)
        arcs += partial
        convex = [b for b in full if b["type"] == "cylinder" and not b["concave"]]
        for chain in _chains([b for b in full if b["concave"] or b["type"] == "torus"]):
            groove = any(c["r"][0] < b["r"][0] and min(c["t"][1], b["t"][1]) - max(c["t"][0], b["t"][0]) > LINEAR_TOL
                         for b in chain for c in convex)
            holes.append(dict(line=chain[0]["line"], bands=chain, annular=groove,
                              open=[_opening(inside, rims, chain, 0), _opening(inside, rims, chain, 1)]))
        for chain in _chains([b for b in full if not b["concave"]]):
            bosses.append(dict(line=chain[0]["line"], bands=chain))
    return dict(volume=abs(volume), center=_xyz(props.CentreOfMass()), faces=len(faces), planes=planes, holes=holes,
                bosses=bosses, arcs=arcs, other=other, valid=BRepCheck_Analyzer(shape).IsValid())


# ---------------- 换到产品坐标系、编号 ----------------
def _identify(kind: str, signature: list, tag: str) -> str:
    text = json.dumps([kind, signature], separators=(",", ":"))
    return f"{KINDS[kind]}-{hashlib.sha256(text.encode()).hexdigest()[:10]}@{tag}"


def _segments(bands: list[dict], start: float, sign: float) -> list[dict]:
    """从 start 沿 -sign 方向量深度的各段；圆锥给两端直径。"""
    out = []
    for band in (bands if sign < 0 else bands[::-1]):
        near, far = (0, 1) if sign < 0 else (1, 0)
        row = {"from_mm": round(abs(band["t"][near] - start), POSITION_DIGITS) + 0.0,
               "to_mm": round(abs(band["t"][far] - start), POSITION_DIGITS) + 0.0}
        d = _round((2 * band["r"][near], 2 * band["r"][far]), POSITION_DIGITS)
        out.append(row | ({"d_mm": d[0]} if band["type"] == "cylinder" else {"shape": band["type"], "d_mm": d}))
    return out


def _form(segments: list[dict], annular: bool) -> str:
    sizes = [s["d_mm"] for s in segments if "shape" not in s]
    if annular:
        return "annular_groove"
    if len(sizes) == 1:
        return "plain"
    return "counterbore" if len(sizes) == 2 and sizes[0] > sizes[1] else "stepped"


def _turned(row: dict, kind: str, point, turn) -> dict[str, Any]:
    p, d = point(row["line"][0]), turn(row["line"][1])
    bands = row["bands"]
    low, high = bands[0]["t"][0], bands[-1]["t"][1]
    opened = row.get("open", [None, None])
    # 轴向：只有一端开口的孔朝外；其余取规范符号，不受建模方向影响
    if opened.count(True) == 1:
        sign = 1.0 if opened[1] else -1.0
    else:
        sign = 1.0 if _positive(d) else -1.0
    start = high if sign > 0 else low
    segments = _segments(bands, start, sign)
    sizes = [s["d_mm"] for s in segments if "shape" not in s]
    ends = [_round(along(p, d, t), POSITION_DIGITS) for t in ((low, high) if sign > 0 else (high, low))]
    out = dict(d_mm=min(sizes) if kind == "holes" else max(sizes), depth_mm=round(high - low, POSITION_DIGITS),
               axis=_round([sign * v for v in d], DIRECTION_DIGITS), ends_mm=ends, segments=segments)
    if kind == "bosses":
        return out
    flags = opened if sign > 0 else opened[::-1]
    known = None not in flags
    return out | dict(through=all(flags) if known else False if False in flags else None, open_ends=flags,
                      form=_form(segments, row["annular"]))


def _placed(kind: str, row: dict, m: tuple) -> dict[str, Any]:
    def turn(v):
        return [dot(m[4 * i:4 * i + 3], v) for i in range(3)]

    def point(v):
        return [a + m[4 * i + 3] for i, a in enumerate(turn(v))]

    if kind == "solids":
        return dict(center_mm=_round(point(row["center"]), POSITION_DIGITS),
                    volume_mm3=round(row["volume"], 3), faces=row["faces"])
    if kind == "planes":
        loops = row["loops"]
        xs = [v for q in loops for v in ([q["c"][0] - q["r"], q["c"][0] + q["r"]] if isinstance(q, dict)
                                         else [p[0] for p in q])]
        ys = [v for q in loops for v in ([q["c"][1] - q["r"], q["c"][1] + q["r"]] if isinstance(q, dict)
                                         else [p[1] for p in q])]
        return dict(at_mm=_round(point(row["at"]), POSITION_DIGITS), normal=_round(turn(row["normal"]), DIRECTION_DIGITS),
                    x_dir=_round(turn(row["x"]), DIRECTION_DIGITS), area_mm2=round(row["area"], 3),
                    range_mm=_round((min(xs), max(xs), min(ys), max(ys)), POSITION_DIGITS) if xs else None, loops=loops)
    if kind == "arcs":
        p, d = row["line"]
        axis = turn(d)
        return dict(d_mm=round(2 * row["r"][0], POSITION_DIGITS), concave=row["concave"],
                    angle_deg=round(math.degrees(row["turn"]), 2), depth_mm=round(row["t"][1] - row["t"][0], POSITION_DIGITS),
                    axis=_round(axis if _positive(axis) else [-v for v in axis], DIRECTION_DIGITS),
                    at_mm=_round(point(along(p, d, sum(row["t"]) / 2)), POSITION_DIGITS))
    return _turned(row, kind, point, turn)


def _leaves(node: StepNode, pose: tuple, path: str):
    here, name = compose(pose, node.location), f"{path}/{node.name}" if path else node.name
    if node.is_assembly:
        for child in node.children:
            yield from _leaves(child, here, name)
    else:
        yield node, here, name


def read_features(model: StepModel, sha256: str) -> dict[str, Any]:
    """{solids, planes, holes, bosses, arcs, tag, other_faces, loose_faces, problems}，各列表按编号排序。"""
    require()
    from OCP.Standard import Standard_Failure
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID

    tag = sha256[:8]
    out: dict[str, Any] = {kind: [] for kind in KINDS}
    other, loose, bad = Counter(), 0, set()
    solved: dict[str, list[dict]] = {}
    for root in model.roots:
        for leaf, pose, path in _leaves(root, IDENTITY, ""):
            if leaf.ref not in solved:
                try:
                    solved[leaf.ref] = [_solid(s) for s in _explore(leaf.shape, TopAbs_SOLID)]
                except Standard_Failure as exc:  # 内核异常不是 RuntimeError
                    raise ValueError(f"几何内核识别 {path} 的面和孔时出错：{type(exc).__name__} {exc}") from exc
            loose += len(_explore(leaf.shape, TopAbs_FACE)) - sum(s["faces"] for s in solved[leaf.ref])
            for local in solved[leaf.ref]:
                solid = _placed("solids", local, pose)
                owner = _identify("solids", [solid["center_mm"], solid["volume_mm3"], solid["faces"]], tag)
                other.update(local["other"])
                if not local["valid"]:
                    bad.add(owner)
                out["solids"].append(dict(id=owner, path=path, matrix=_round(pose, DIRECTION_DIGITS), **solid))
                for kind in ("planes", "holes", "bosses", "arcs"):
                    for row in local[kind]:
                        placed = _placed(kind, row, pose)
                        signature = [v for k, v in placed.items() if k not in ("loops", "form")]
                        out[kind].append(dict(id=_identify(kind, signature, tag), solid=owner, **placed))
    for kind in KINDS:
        out[kind].sort(key=lambda r: (r["id"], r.get("solid", ""), r.get("path", "")))
        counts = Counter(r["id"] for r in out[kind])
        for row in out[kind]:
            if counts[row["id"]] > 1:
                row["ambiguous"] = counts[row["id"]]
    problems = []
    if not out["solids"]:
        problems.append("STEP 里没有实体，孔和外圆无法判定")
    if loose:
        problems.append(f"{loose} 个面不属于任何实体，未识别")
    if bad:
        problems.append(f"{len(bad)} 个实体未通过几何有效性检查，孔、面可能不全：{sorted(bad)[:5]}")
    return out | dict(tag=tag, other_faces=dict(sorted(other.items())), loose_faces=loose, problems=problems)
