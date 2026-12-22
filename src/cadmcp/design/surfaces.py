"""产品几何（inputs 里 STEP 的 facts.geometry）的查询，以及布置对象里基准、目标与产品面孔的核对。

只用读入时存下的识别结果，不依赖几何内核。产品几何都是名义尺寸，STEP 里没有公差和螺纹。
"""
from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from typing import Any

from ..errors import DOC_NOT_FOUND, SPEC_INVALID, CadError
from ..geom.features import KINDS, LINEAR_TOL, along, cross, dot, in_plane_x, unit
from ..ir.assembly_resolve import apply, invert_rigid, matmul
from .layout import Datum, Layout, Target
from .posegraph import _datum as datum_frame
from .posegraph import _joint

POINT_TOL = LINEAR_TOL  # mm：填写的点与产品面、孔轴线的允许差，与接口孔位、包络核对一致
ANGLE_TOL_DEG = 0.05  # 填写的方向与面法向、孔轴线的允许偏角；三位小数的单位向量取整误差约 0.03°
SYMMETRY_TOL = 0.01  # mm：判断两个面或孔在产品上地位相同的距离差
PAGE = 40
_PREFIX = {v: k for k, v in KINDS.items()}
_LABEL = {"solids": "实体", "planes": "平面", "holes": "孔", "bosses": "外圆", "arcs": "未满一周的圆柱面"}
FILTERS = ("筛选（& 连接）：d=8.4 或 d=8~9（直径 mm）；through=yes|no|unknown；dir=0,0,1（面法向或轴线方向）；"
           "solid=<实体编号>；min_area=100（mm²）；near=x,y,z（按距离排序）；page=2")


def geometry_of(row: Mapping) -> dict[str, Any] | None:
    return row["facts"].get("geometry")


def anchors(geometry: Mapping) -> dict[str, str]:
    """可引用的锚点：编号 → 说明。"""
    out = {}
    for r in geometry["planes"]:
        out[r["id"]] = f"平面：形心 {r['at_mm']} mm，外法向 {r['normal']}，面积 {r['area_mm2']} mm2"
    for kind in ("holes", "bosses"):
        for r in geometry[kind]:
            out[r["id"]] = (f"{_LABEL[kind]}：直径 {r['d_mm']} mm，深 {r['depth_mm']} mm，轴向 {r['axis']}，"
                            f"两端 {r['ends_mm'][0]} 和 {r['ends_mm'][1]} mm")
    return out


# ---------------- 查询 ----------------
def _place(row: Mapping) -> list[float]:
    """代表点：平面形心、实体重心、孔和外圆的轴向中点。"""
    if "ends_mm" in row:
        return [(a + b) / 2 for a, b in zip(*row["ends_mm"])]
    return row.get("at_mm") or row["center_mm"]


def _brief(kind: str, row: Mapping, single: bool) -> dict[str, Any]:
    drop = {"loops", "faces", "open_ends"} | ({"solid"} if single else set())
    if kind in ("holes", "bosses") and len(row["segments"]) == 1:
        drop.add("segments")
    out = {k: v for k, v in row.items() if k not in drop}
    if kind == "planes":
        out["inner_outlines"] = len(row["loops"]) - 1
    return out


def summary(geometry: Mapping, ident: str) -> dict[str, Any]:
    sizes: dict[tuple, dict] = {}
    for r in geometry["holes"]:
        key = (r["d_mm"], r["form"], r["through"])
        sizes.setdefault(key, dict(d_mm=key[0], form=key[1], through=key[2], count=0, example=r["id"]))["count"] += 1
    big = sorted(geometry["planes"], key=lambda r: (-r["area_mm2"], r["id"]))[:8]
    single = len(geometry["solids"]) == 1
    return dict(
        counts={kind: len(geometry[kind]) for kind in KINDS},
        solids=[{k: r[k] for k in ("id", "path", "center_mm", "volume_mm3")} for r in geometry["solids"][:10]],
        hole_sizes=sorted(sizes.values(), key=lambda s: (-s["count"], s["d_mm"], s["form"]))[:15],
        largest_planes=[_brief("planes", r, single) for r in big],
        ambiguous=sum("ambiguous" in r for kind in KINDS for r in geometry[kind]),
        unrecognized_faces=geometry["other_faces"], problems=geometry["problems"],
        note="坐标为 STEP 坐标系，mm。through 表示两端都开口（可能通到另一个孔或型腔）。圆锥、样条等面不单列，"
             "unrecognized_faces 不为空时不能断定没有别的孔。螺纹和公差不在 STEP 几何里",
        query=f"cad_project_get(part='inputs/{ident}/holes?d=8~9&page=1')，类别 {'、'.join(KINDS)}；"
              f"单个对象用 part='inputs/{ident}/<编号>'。{FILTERS}")


def _numbers(name: str, text: str, count: int) -> list[float]:
    try:
        values = [float(v) for v in text.split(",")]
    except ValueError:
        values = []
    if len(values) != count or not all(map(math.isfinite, values)):
        raise CadError(SPEC_INVALID, f"筛选 {name}={text} 不合法", hint=FILTERS)
    return values


def _filters(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in filter(None, text.split("&")):
        name, _, value = item.partition("=")
        if name == "d":
            low, mark, high = value.partition("~")
            span = [*_numbers(name, low, 1), *_numbers(name, high if mark else low, 1)]
            out[name] = (span[0] - LINEAR_TOL, span[1] + LINEAR_TOL)
        elif name == "through" and value in ("yes", "no", "unknown"):
            out[name] = {"yes": True, "no": False, "unknown": None}[value]
        elif name in ("dir", "near"):
            out[name] = _numbers(name, value, 3)
            if name == "dir" and not any(out[name]):
                raise CadError(SPEC_INVALID, "筛选 dir 不能是零向量")
        elif name == "min_area":
            out[name] = _numbers(name, value, 1)[0]
        elif name == "page" and value.isdigit() and int(value):
            out[name] = int(value)
        elif name == "solid":
            out[name] = value
        else:
            raise CadError(SPEC_INVALID, f"不认识的筛选 {item}", hint=FILTERS)
    return out


def _keep(kind: str, row: Mapping, want: Mapping) -> bool:
    if "d" in want:
        sizes = [s["d_mm"] for s in row.get("segments", ()) if "shape" not in s] or [row.get("d_mm", math.nan)]
        if not any(want["d"][0] <= v <= want["d"][1] for v in sizes):
            return False
    if "through" in want and row.get("through", "") is not want["through"]:
        return False
    if "dir" in want:
        have = row.get("normal") or row.get("axis")
        if have is None or _angle(have, want["dir"], either=kind != "planes") > ANGLE_TOL_DEG:
            return False
    return row.get("area_mm2", 0) >= want.get("min_area", 0) and want.get("solid") in (None, row.get("solid"), row["id"])


def query(row: Mapping, selector: str) -> dict[str, Any]:
    """selector：空=摘要，<类别>?<筛选>=分页清单，<编号>=单个对象全部数据。"""
    geometry, ident = geometry_of(row), row["id"]
    if geometry is None:
        raise CadError(DOC_NOT_FOUND, f"{ident} 没有读出产品几何：{row['reason'] or '读取结果是旧版本'}",
                       hint="确认已安装几何内核（cadmcp[step]），用原文件重新调用 cad_project_begin；这不表示产品没有孔")
    if not selector:
        return {"id": ident, **summary(geometry, ident)}
    kind, _, text = selector.partition("?")
    if kind not in KINDS:
        found = _find(geometry, selector)
        out = {"id": ident, "kind": _PREFIX[selector[:2]], "value": found}
        return out | ({} if selector.startswith(("SO", "AR")) else {"symmetric_with": symmetric_with(geometry, found)[:20]})
    want = _filters(text)
    rows = [r for r in geometry[kind] if _keep(kind, r, want)]
    if "near" in want:
        rows.sort(key=lambda r: (math.dist(_place(r), want["near"]), r["id"]))
    page, pages = want.get("page", 1), max(1, math.ceil(len(rows) / PAGE))
    if page > pages:
        raise CadError(DOC_NOT_FOUND, f"只有 {pages} 页")
    single = len(geometry["solids"]) == 1
    return {"id": ident, "kind": kind, "total": len(rows), "page": page, "pages": pages,
            "rows": [_brief(kind, r, single) for r in rows[(page - 1) * PAGE:page * PAGE]],
            "problems": geometry["problems"], "unrecognized_faces": geometry["other_faces"]}


# ---------------- 引用 ----------------
def _find(geometry: Mapping, ref: str) -> dict[str, Any]:
    """按编号取对象；旧文件的编号、没有的编号、几何重合分不开的编号都报错。"""
    kind = _PREFIX[ref[:2]]
    found = next((r for r in geometry[kind] if r["id"] == ref), None)
    if found is None:
        tag, old = geometry["tag"], ref.partition("@")[2]
        if old != tag:
            raise CadError(DOC_NOT_FOUND, f"编号 {ref} 属于另一版产品文件（当前文件标记 {tag}），已失效",
                           hint="重新查询当前文件的面和孔")
        raise CadError(DOC_NOT_FOUND, f"产品几何里没有 {_LABEL[kind]} {ref}", hint="用 cad_project_get 查询可用编号")
    if n := found.get("ambiguous"):
        raise CadError(SPEC_INVALID, f"编号 {ref} 对应 {n} 个几何完全重合的{_LABEL[kind]}，无法区分",
                       hint="检查产品文件里是否有重复实体，或改用别的面、孔")
    return found


def _own(row: Mapping) -> tuple:
    """与位置、方向无关的自身尺寸。"""
    if "loops" in row:
        return ("plane", round(row["area_mm2"], 1), len(row["loops"]))
    return ("turned", row.get("form", "boss"), round(row["d_mm"], 2), round(row["depth_mm"], 2), len(row["segments"]))


def symmetric_with(geometry: Mapping, row: Mapping) -> list[str]:
    """与它尺寸相同、且到其余各面孔的距离分布也相同的对象：只凭形状分不出是哪一个（旋转或镜像对称）。"""
    everything = [r for kind in ("planes", "holes", "bosses") for r in geometry[kind]]
    own = _own(row)
    twins = [r for r in everything if r["id"] != row["id"] and _own(r) == own]
    if not twins:
        return []
    marks = [(_own(r), _place(r)) for r in everything]

    def distances(r) -> dict[tuple, list[float]]:
        here, out = _place(r), {}
        for key, p in marks:
            out.setdefault(key, []).append(math.dist(here, p))
        return {k: sorted(v) for k, v in out.items()}

    mine = distances(row)
    return [r["id"] for r in twins if all(abs(a - b) <= SYMMETRY_TOL for k, v in distances(r).items()
                                          for a, b in zip(v, mine[k]))]


def _angle(a, b, *, either: bool = False) -> float:
    a, b = unit(a), unit(b)
    c = dot(a, b)
    return math.degrees(math.atan2(math.hypot(*cross(a, b)), abs(c) if either else c))


def margin(face: Mapping, point) -> float:
    """点（投影到面上）到面边界的距离：在面内为正，在孔里或轮廓外为负。"""
    x = face["x_dir"]
    y = cross(face["normal"], x)
    d = [a - b for a, b in zip(point, face["at_mm"])]
    p = (dot(d, x), dot(d, y))
    inside, nearest = False, math.inf
    for loop in face["loops"]:
        if isinstance(loop, dict):
            gap = loop["r"] - math.dist(p, loop["c"])
            inside ^= gap > 0
            nearest = min(nearest, abs(gap))
            continue
        for a, b in zip(loop, loop[1:] + loop[:1]):
            if (a[1] > p[1]) != (b[1] > p[1]) and p[0] < a[0] + (p[1] - a[1]) * (b[0] - a[0]) / (b[1] - a[1]):
                inside = not inside
            e = (b[0] - a[0], b[1] - a[1])
            size = dot(e, e)
            k = max(0.0, min(1.0, dot((p[0] - a[0], p[1] - a[1]), e) / size)) if size else 0.0
            nearest = min(nearest, math.dist(p, (a[0] + k * e[0], a[1] + k * e[1])))
    return nearest if inside else -nearest


def _show(v) -> str:
    return "[" + ", ".join(f"{round(x, 4) + 0.0:.10g}" for x in v) + "]"


def _mismatch(what: str, given, want, detail: str) -> CadError:
    return CadError(SPEC_INVALID, f"{what} 填的是 {_show(given)}，按产品几何应为 {_show(want)}（{detail}）",
                    hint="删掉该数值由程序计算，或改成一致的值")


def _hole_end(hole: Mapping, ref: str, normal) -> tuple[list[float], list[float]]:
    """孔口 (点, 朝外方向)。两端都开口或开口未判定时要靠 normal 指明哪一端。"""
    axis, flags = hole["axis"], hole["open_ends"]
    if normal is None:
        if flags.count(True) != 1 or None in flags:
            raise CadError(SPEC_INVALID, f"{ref} {'两端都开口' if all(flags) else '开口端未判定'}，分不出从哪一端进",
                           hint="同时给 face（孔口所在的面），或给方向")
        end = flags.index(True)
    else:
        if _angle(normal, axis, either=True) > ANGLE_TOL_DEG:
            raise _mismatch("方向", normal, axis, f"{ref} 的轴线，正反均可")
        end = 1 if dot(normal, axis) > 0 else 0
        if flags[end] is False:
            raise CadError(SPEC_INVALID, f"{ref} 在 {_show(normal)} 一侧是封闭的孔底，不是孔口", hint="改用另一侧方向")
    return hole["ends_mm"][end], [v if end else -v for v in axis]


# ---------------- 基准、目标 ----------------
def _datum(geometry: Mapping, d: Datum, warn) -> tuple[Datum, str]:
    face = _find(geometry, d.face) if d.face else None
    hole = _find(geometry, d.hole) if d.hole else None
    if face:
        normal = face["normal"]
        if d.normal is not None and _angle(d.normal, normal) > ANGLE_TOL_DEG:
            raise _mismatch("normal", d.normal, normal, f"{d.face} 的外法向")
        origin = face["at_mm"]
        if hole:
            if _angle(hole["axis"], normal, either=True) > ANGLE_TOL_DEG:
                raise CadError(SPEC_INVALID, f"{d.hole} 的轴线 {_show(hole['axis'])} 不垂直于 {d.face}",
                               hint="换成垂直于该面的孔")
            end = hole["ends_mm"][0]
            t = dot([a - b for a, b in zip(origin, end)], normal) / dot(hole["axis"], normal)
            origin = along(end, hole["axis"], t)
            if min(math.dist(origin, e) for e in hole["ends_mm"]) > POINT_TOL:
                warn("datum_hole_not_on_face", f"{d.hole} 的孔口不在 {d.face} 上，原点取轴线与该面的交点 {_show(origin)}",
                     "确认引用的面和孔是一对")
        elif d.origin_mm is not None:  # 面内位置由使用者定，只核对在面所在的平面上
            off = dot([a - b for a, b in zip(d.origin_mm, origin)], normal)
            if abs(off) > POINT_TOL:
                raise CadError(SPEC_INVALID, f"origin_mm {_show(d.origin_mm)} 离 {d.face} 所在平面 {off:.4g} mm",
                               hint="改成面上的点，或删掉由程序取面的形心")
            origin = along(d.origin_mm, normal, -off)
    else:
        origin, normal = _hole_end(hole, d.hole, d.normal)
    if hole and d.origin_mm is not None and math.dist(d.origin_mm, origin) > POINT_TOL:
        raise _mismatch("origin_mm", d.origin_mm, origin, f"{d.hole} 的轴线与孔口所在面的交点")
    x, source = d.x_dir, "given"
    if d.x_to:
        target = _find(geometry, d.x_to)
        v = [a - b for a, b in zip(_place(target), origin)]
        flat = [a - dot(v, normal) * n for a, n in zip(v, normal)]
        if math.hypot(*flat) <= POINT_TOL:
            raise CadError(SPEC_INVALID, f"x_to {d.x_to} 与基准原点在同一条法线上，定不出 x_dir", hint="换另一个孔或面")
        source, want = d.x_to, unit(flat)
        if x is not None and _angle(x, want) > ANGLE_TOL_DEG:
            raise _mismatch("x_dir", x, want, f"原点指向 {d.x_to}")
        x = want
    elif x is None:
        x, source = in_plane_x(normal), "default"
        warn("datum_x_default", f"没有给 x_dir 和 x_to，取产品坐标轴在面内的投影 {_show(x)}", "确认转角基准，或用 x_to 引用第二个孔")
    elif abs(_angle(x, normal) - 90) > ANGLE_TOL_DEG:
        raise CadError(SPEC_INVALID, f"x_dir {_show(x)} 不在基准面内（法向 {_show(normal)}）", hint="改成面内方向")
    k = dot(x, normal)
    x = unit([a - k * n for a, n in zip(x, normal)])
    for ref, row in ((d.face, face), (d.hole, hole)):
        if row and (same := symmetric_with(geometry, row)):
            warn("datum_symmetric", f"{ref} 与 {'、'.join(same[:3])}{' 等' if len(same) > 3 else ''}"
                 f"（共 {len(same)} 个）在产品上位置对称，只凭形状分不出，产品可能换向放入", "确认防错或允许换向")
    return d.model_copy(update=dict(origin_mm=list(origin), normal=list(normal), x_dir=x)), source


def _target(geometry: Mapping, t: Target, warn) -> Target:
    row = _find(geometry, t.feature)
    if "loops" in row:
        normal = row["normal"]
        if t.direction is not None and _angle(t.direction, normal) > ANGLE_TOL_DEG:
            raise _mismatch("direction", t.direction, normal, f"{t.feature} 的外法向")
        point = t.point_mm or row["at_mm"]
        off = dot([a - b for a, b in zip(point, row["at_mm"])], normal)
        if abs(off) > POINT_TOL:
            raise CadError(SPEC_INVALID, f"point_mm {_show(point)} 离 {t.feature} 所在平面 {off:.4g} mm", hint="改成面上的点")
        if (gap := margin(row, point)) < 0:
            raise CadError(SPEC_INVALID, f"{'point_mm' if t.point_mm else '面的形心'} {_show(point)} 不在 {t.feature} 的实际范围内"
                           f"（落在孔里或轮廓外，离边界 {-gap:.3g} mm）", hint="把点移到面的实体部分")
        return t.model_copy(update=dict(point_mm=list(point), direction=list(normal)))
    mouth, outward = _hole_end(row, t.feature, t.direction)
    point = t.point_mm or mouth
    d = [a - b for a, b in zip(point, mouth)]
    depth = -dot(d, outward)
    off = math.hypot(*cross(d, outward))
    if off > POINT_TOL:
        raise CadError(SPEC_INVALID, f"point_mm {_show(point)} 偏离 {t.feature} 的轴线 {off:.4g} mm", hint="改成轴线上的点")
    if not -POINT_TOL <= depth <= row["depth_mm"] + POINT_TOL:
        raise CadError(SPEC_INVALID, f"point_mm {_show(point)} 不在 {t.feature} 的孔深范围内（0–{row['depth_mm']:g} mm）",
                       hint="改成孔内的点")
    if t.pin_d_mm is not None:
        sizes = [s["d_mm"] for s in row["segments"] if "shape" not in s]
        if t.pin_d_mm > max(sizes) or (len(set(sizes)) == 1 and t.pin_d_mm >= sizes[0]):
            raise CadError(SPEC_INVALID, f"定位销直径 {t.pin_d_mm:g} mm 进不去 {t.feature}（孔径 {max(sizes):g} mm）",
                           hint="改销径或换孔")
        fit = (f"名义间隙 {sizes[0] - t.pin_d_mm:.4g} mm" if len(set(sizes)) == 1 else
               f"台阶孔各段直径 {'、'.join(f'{s:g}' for s in sizes)} mm，配合段未定")
        warn("locator_fit_unresolved", f"定位销 {t.pin_d_mm:g} mm 与 {t.feature}：{fit}；销径为填写值，未与机构零件核对，"
             "孔和销的公差、插入深度未决", "工程师按图纸公差核对配合和插入深度", "pending")
    elif t.point_mm is None or depth <= POINT_TOL:
        warn("locator_fit_unresolved", f"目标引用了 {t.feature}，没有给 pin_d_mm；若此处是定位销，直径和配合未核对",
             "是定位销就给 pin_d_mm；不是则确认", "pending")
    return t.model_copy(update=dict(point_mm=list(point), direction=list(outward)))


def resolve(out, layout: Layout, inputs: Mapping) -> tuple[Layout | None, list[dict[str, Any]]]:
    """把布置里引用的面、孔换算成数值并核对填写值。

    返回 (数值齐全的布置，引用不成立时为 None；各基准的取值及来源)。没有引用的写法照旧可用，但列为未核对。"""
    files = {f["id"]: f for f in inputs["files"]}
    geometry = {p.id: geometry_of(files[p.file]) if p.file in files else None for p in layout.products}
    reasons = {p.id: files[p.file]["reason"] if p.file in files else "" for p in layout.products}
    failed, rows, products = False, [], []

    def add(path):
        return lambda code, message, fix, level="warning": out.add(level, code, path, message, fix)

    def guarded(path, product, solve):
        nonlocal failed
        try:
            if geometry[product] is None:
                raise CadError(DOC_NOT_FOUND, f"产品 {product} 没有读出面和孔（{reasons[product] or '读取结果是旧版本'}），引用无法核对",
                               hint="安装几何内核后用原文件重新调用 cad_project_begin")
            return solve(geometry[product])
        except CadError as exc:
            failed = True
            out.add("error", "product_geometry_ref", path, exc.message, exc.hint or "改正引用")
            return None

    loose: dict[str, list[str]] = {p.id: [] for p in layout.products}
    for i, p in enumerate(layout.products):
        datums = []
        for j, d in enumerate(p.datums):
            path = f"layout.products[{i}].datums[{j}]"
            source = "unverified"
            if d.referenced:
                found = guarded(path, p.id, lambda g, d=d, path=path: _datum(g, d, add(path)))
                if found is None:
                    continue
                d, source = found
            else:
                loose[p.id].append(f"基准 {d.id}")
            datums.append(d)
            rows.append(dict(product=p.id, datum=d.id, face=d.face, hole=d.hole, x_from=source,
                             origin_mm=[round(v, 4) + 0.0 for v in d.origin_mm],
                             normal=[round(v, 6) + 0.0 for v in d.normal], x_dir=[round(v, 6) + 0.0 for v in d.x_dir]))
        products.append(p.model_copy(update={"datums": datums}))
    targets = []
    for i, t in enumerate(layout.targets):
        path = f"layout.targets[{i}]"
        if t.feature is None:
            loose[t.product].append(f"目标 {t.id}")
        elif (t := guarded(path, t.product, lambda g, t=t, path=path: _target(g, t, add(path)))) is None:
            continue
        targets.append(t)
    for i, p in enumerate(layout.products):
        if loose[p.id]:
            out.add("pending", "product_geometry_unverified", f"layout.products[{i}]",
                    f"产品 {p.id} 的{'、'.join(loose[p.id])}未与产品几何核对，数值由填写人负责",
                    "引用产品的面或孔编号（基准 face、hole，目标 feature），或由工程师对照产品图核对")
    solved = {(p.id, d.id): d for p in products for d in p.datums}
    for i, row in enumerate(layout.placements):
        d = solved.get((row.product, row.datum))
        if d is None or not d.face or d.hole:
            continue
        joint = matmul(datum_frame(d.origin_mm, d.normal, d.x_dir), invert_rigid(_joint(row.offset_mm, 0.0, row.clock_deg)))
        point = apply(joint, (0.0, 0.0, 0.0))
        gap = margin(_find(geometry[row.product], d.face), point)
        if gap < 0:
            out.add("pending", "support_off_face", f"layout.placements[{i}]",
                    f"{row.on} 的接口原点对着 {d.face} 的孔或轮廓外（产品坐标 {_show(point)}，离边界 {-gap:.3g} mm），"
                    "实际支承范围未核对", "移动支承点，或由工程师核对支承面")
    if layout.placements:
        out.add("pending", "not_checked", "machine.not_checked.product_contact",
                "未检查：支承面与产品面的实际接触面积，产品的公差、螺纹和变形（STEP 只有名义几何）", "工程师人工复核")
    if failed:
        return None, rows
    return layout.model_copy(update={"products": products, "targets": targets}), rows
