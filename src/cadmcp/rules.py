"""企业设计规则（与 CAD 无关，在 IR 解析结果上运行）。

规则来源应由资深工程师维护；这里是首批通用机加工/钣金规则。每条结果：
{rule, severity: error|warning|info, target, message, fix}
error 会阻止 cad_change_commit（由 policy 决定）。
"""
from __future__ import annotations

import math
from dataclasses import replace
from itertools import combinations
from typing import Any, Mapping, Sequence

from .bore_web import counterbore_webs
from .ir.assembly_resolve import ResolvedAssembly
from .ir.resolve import (ResolvedPart, dist_to_outline, face_depth, face_outline, open_rect_edge_step, open_rect_pocket_axis,
                         point_in_polygon)
from .ir.counterbore_channels import counterbore_channels
from .ir.profile_clearance import plate_clearances, segment_distance
from .ir.opposed_drills import opposed_drill_pairs
from .ir.side_drills import counterbore_crossings, side_drill_clearances
from .ir.transverse_cut import opening_cuts
from .library import Library, example_note, is_example
from .materials import MATERIALS
from .occurrence_poses import resolved_coincidences

Finding = dict[str, Any]


def _example_findings(rule: str, refs: Sequence[tuple[str, str]]) -> list[Finding]:
    """引用了示例件（library.yaml status: example）时提示。refs 为 (库引用, 出现位置)。"""
    if not refs:
        return []
    items, out, seen = Library.default().items, [], set()
    for ref, where in refs:
        code = ref.partition("?")[0]
        if code not in seen and is_example(items.get(code)):
            seen.add(code)
            out.append(_f(rule, "warning", code, f"{where} 引用了示例件 {code}：{example_note(items[code])}",
                          "换用已核对的库条目，或按供应商样本核对后登记"))
    return out


def assembly_tree_findings(root: ResolvedAssembly, subassemblies: Mapping[str, ResolvedAssembly],
                           failures: Mapping[str, Sequence[str]]) -> list[Finding]:
    """Check registered definitions before BOM rows lose component identity.

    Visit a reused definition once. Keep an example occurrence for each distinct
    source/configuration. Imported subassembly internals need native BOM review.
    """
    out = []
    seen = set()
    numbers = {}
    examples: list[tuple[str, str]] = []
    pending = [(root, root.name)]
    while pending:
        assembly, path = pending.pop()
        if assembly.name in seen:
            continue
        seen.add(assembly.name)
        members = [(i.id, i.source) for i in assembly.instances]
        members.extend((f"extra[{i}]", s) for i, (s, _, _) in enumerate(assembly.extras))
        examples += [(src.source.removeprefix("lib:"), f"{path}/{label}")
                     for label, src in members if src.source.startswith("lib:")]
        for label, src in members:
            member = f"{path}/{label}"
            number = src.part_no.strip().casefold()
            if number:
                identity = src.source, src.native_configuration
                numbers.setdefault(number, {}).setdefault(identity, member)
            kind, _, ref = src.source.partition(":")
            if kind == "asm":
                pending.append((subassemblies[ref], member))
    out += _example_findings("A013", examples)
    for name, errors in sorted(failures.items()):
        if errors:
            out.append(_f("A010", "error", name, "下级模型未通过 " + "、".join(sorted(set(errors))),
                          "先修正下级模型，再逐级重建并复查总装"))
    for number, sources in sorted(numbers.items()):
        if len(sources) > 1:
            rows = [dict(source=s, configuration=c, occurrence=p) for (s, c), p in sources.items()]
            out.append({**_f("A011", "error", number, "同一图号对应多个组件来源或配置",
                             "核实型号、图号和配置后重建，禁止按同号合并采购"), "members": rows})
    # Definition traversal cannot catch duplicate placements across separate branches.
    sample = []
    count = 0
    try:
        for count, pair in enumerate(resolved_coincidences(root), 1):
            if count <= 10:
                sample.append(pair)
    except ValueError as exc:
        out.append(_f("A012", "warning", root.name, f"同位姿核查未完成，{exc}",
                      "分组复核实际装配位姿与配置"))
    else:
        if count:
            out.append({**_f("A012", "warning", root.name, f"同来源同配置存在 {count} 对重合位姿",
                             "核对引用路径及排除范围，复验实体，不自动删件或扣减用量"),
                        "pair_count": count, "examples": sample})
    return out


def rectangular_through_hole_conflict(bounds: Sequence[float],
                                      holes: Sequence[tuple[str, Sequence[float], float]]) -> str | None:
    """Check that round through holes in rectangular stock remain separate closed cuts."""
    x0, x1, y0, y1, *_ = bounds
    for name, (x, y), diameter in holes:
        radius = diameter / 2
        if not (x0 + radius < x < x1 - radius and y0 + radius < y < y1 - radius):
            return f"hole {name} breaks through a plate edge"
    if any(math.dist(a, b) <= (da + db) / 2 for (_, a, da), (_, b, db) in combinations(holes, 2)):
        return "drilled plate contains overlapping or tangent holes"
    return None


def _f(rule: str, severity: str, target: str, message: str, fix: str | None = None) -> Finding:
    d = {"rule": rule, "severity": severity, "target": target, "message": message}
    if fix:
        d["fix"] = fix
    return d


def _finished_root_radius(part, pocket, *, symmetric=False):
    """Smallest vertical root fillet of a rectangular end-open pocket.

    An edge pick must identify each of the two closed corners, not a rim,
    floor, or outside corner. Restrict the inference to a single cut.
    """
    profile = part.profile
    if (part.base_type != "extrude" or not profile or profile.shape != "rect"
            or profile.data.get("corner_radius") or len(part.pockets) != 1
            or pocket["through"] or pocket["face"] != "top"):
        return None
    top = pocket["at"] if pocket["at"] is not None else part.thickness
    if abs(top - part.thickness) > 1e-7 or not 0 < pocket["depth"] < top:
        return None
    x0, x1, y0, y1 = pocket["profile"].bbox2d
    left, right, front, back = profile.bbox2d
    if not (left <= x0 < x1 <= right and front <= y0 < y1 <= back):
        return None
    if sum((x0 == left, x1 == right, y0 == front, y1 == back)) != 1:
        return None
    roots = [(x, y) for x in (x0, x1) for y in (y0, y1) if left < x < right and front < y < back]
    radii = []
    for x, y in roots:
        hits = [f for f in part.finishes if f["edges"] == "points"
                for px, py, pz in f["edge_points"]
                if abs(x-px) < 1e-7 and abs(y-py) < 1e-7 and top-pocket["depth"] < pz < top]
        if len(hits) != 1 or hits[0]["type"] != "fillet":
            return None
        radii.append(hits[0]["size"])
    if len(radii) != 2 or 2 * max(radii) >= min(x1-x0, y1-y0):
        return None
    if symmetric and radii[0] != radii[1]:
        return None
    return min(radii)


def _upright_access(part):
    """Circular counterbore entry at the closed end of an end-open milled channel."""
    if len(part.pockets) != 1 or len(part.bosses) != 1:
        return
    pocket, boss = part.pockets[0], part.bosses[0]
    if (boss["face"] != "top" or pocket.get("entry_flare")
            or any(f["profile"].shape != "rect" or f["profile"].data.get("corner_radius")
                   for f in (pocket, boss))):
        return
    root = _finished_root_radius(part, pocket, symmetric=True)
    if not root:
        return
    stock, slot, leg = (profile.bbox2d for profile in (part.profile, pocket["profile"], boss["profile"]))
    top = part.thickness
    floor = top - pocket["depth"]
    for hole in part.holes:
        if not hole.cbore or hole.slot or hole.at is None or not hole.instances:
            continue
        normal = hole.instances[0].normal
        if normal[2]:
            continue
        axis = 0 if normal[0] else 1
        side = int(normal[axis] > 0)
        mouth, closed = 2*axis + side, 2*axis + 1-side
        lo, hi = 2*(1-axis), 2*(1-axis)+1
        if (slot[mouth] != stock[mouth] or abs(slot[closed]-hole.at) > 1e-7
                or abs(leg[mouth]-hole.at) > 1e-7 or abs(boss["z0"]-top) > 1e-7
                or leg[lo] > slot[lo] or leg[hi] < slot[hi]
                or any(not (leg[lo] <= i.xyz[1-axis] <= leg[hi]) for i in hole.instances)):
            continue
        radius = hole.cbore[0]/2
        screen = max(2., hole.nominal/2)
        ceiling = top + boss["height"]
        lower, upper = -math.inf, math.inf
        rows = []
        for inst in hole.instances:
            u, z = inst.xyz[1-axis], inst.xyz[2]
            # At the closed face the fillets consume one radius on each side.
            # Above the base, only the circular segment below the rim is obstructed.
            lateral = max(0., min(u-slot[lo]-root, slot[hi]-root-u))
            corner_gap = math.hypot(lateral, max(0., z-top)) - radius
            floor_gap = z - radius - floor
            minimum = floor + radius
            if lateral < radius:
                minimum = max(minimum, top + math.sqrt((radius-lateral)*(radius+lateral)))
            lower = max(lower, minimum-z)
            upper = min(upper, ceiling-screen-radius-z)
            rows.append((inst.index, floor_gap, corner_gap, ceiling-z-radius))
        for index, floor_gap, corner_gap, top_wall in rows:
            target = f"{hole.name}[{index}]"
            gap = min(floor_gap, corner_gap)
            if gap > 1e-7 and top_wall >= screen:
                continue
            obstacle = "槽底" if floor_gap <= corner_gap else "槽根"
            reason = (f"沉孔入口与{obstacle}干涉 {-gap:.4g} mm" if gap < -1e-7 else
                      f"沉孔入口与{obstacle}相切，未留加工间隙" if gap <= 1e-7 else
                      f"沉孔顶边余壁 {top_wall:.4g} mm，低于预筛值 {screen:.4g} mm")
            fix = (f"固定孔距时沿 Z 整组平移需同时 ≥ {lower:.4g} mm 且 ≤ {upper:.4g} mm。"
                   + ("无可行平移，复核立边高度、孔距或槽形。" if lower > upper+1e-7 else "")
                   + "另核刀具、安装间隙、公差、承载及配套孔位。")
            yield dict(_f("R017", "error" if gap < -1e-7 else "warning", target, reason, fix),
                       channel=pocket["name"], upright=boss["name"], top_screen_mm=screen,
                       fixed_axis_height_increase_mm=max(0., -upper),
                       floor_gap_mm=floor_gap, root_gap_mm=corner_gap, top_wall_mm=top_wall,
                       min_shift_z_mm=lower, max_shift_z_mm=upper,
                       shift_shortfall_mm=max(0., lower-upper))


def _sharp_inner_corners(box, pocket, limit_deg: float = 150.0) -> int:
    """整个在外形内的多边形型腔里，内角小于 limit 的角数。伸到外形边上的缺口不算。"""
    if pocket["face"] not in ("top", "bottom"):
        return 0
    u0, u1, v0, v1 = pocket["profile"].bbox2d
    if not (box.xmin < u0 and u1 < box.xmax and box.ymin < v0 and v1 < box.ymax):
        return 0
    pts = pocket["profile"].outline
    area = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(pts, [*pts[1:], pts[0]]))
    count = 0
    for i, (x, y) in enumerate(pts):
        (ax, ay), (bx, by) = pts[i - 1], pts[(i + 1) % len(pts)]
        ux, uy, wx, wy = x - ax, y - ay, bx - x, by - y
        turn = math.degrees(math.atan2(ux * wy - uy * wx, ux * wx + uy * wy)) * (1 if area > 0 else -1)
        count += 180 - turn < limit_deg - 1e-6
    return count


def _open_pocket_corners(part, pocket):
    """A cutter can pass the sketch corner if one wall continues into empty space."""
    if not part.bosses and part.profile and part.profile.shape == "polygon" and part.finishes:
        from .ir.arm_plate import arm_geometry

        try:
            arm_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes)
        except ValueError:
            return False
        return True
    if (part.bosses or part.profile is None or part.profile.shape != "rect" or part.profile.data["corner_radius"]
            or pocket["face"] not in ("top", "bottom") or pocket["at"] is not None or pocket["through"]):
        return False
    x0, x1, y0, y1 = pocket["profile"].bbox2d
    box = part.bbox
    if not (box.xmin <= x0 < x1 <= box.xmax and box.ymin <= y0 < y1 <= box.ymax):
        return False
    adjacent = []
    for q in part.pockets:
        pr = q["profile"]
        if (q is pocket or q["face"] != pocket["face"] or q["at"] is not None or pr.shape != "rect"
                or q["depth"] < pocket["depth"]):
            continue
        adjacent.append((*pr.bbox2d, pr.data["corner_radius"]))
    for x in (x0, x1):
        for y in (y0, y1):
            if x in (box.xmin, box.xmax) or y in (box.ymin, box.ymax):
                continue
            # Require a shared straight side extending into the cut. Point contact is insufficient.
            for a, b, c, d, r in adjacent:
                if ((x == x0 and b == x or x == x1 and a == x) and c+r <= y <= d-r
                        and max(y0, c+r) < min(y1, d-r)):
                    break
                if ((y == y0 and d == y or y == y1 and c == y) and a+r <= x <= b-r
                        and max(x0, a+r) < min(x1, b-r)):
                    break
            else:
                return False
    return True


def _flare_clearance(pk, hole, inst):
    """Return None for a hole fully inside the straight walls, else clearance to the mouth."""
    pr = pk["profile"]
    a, b, radius = hole.capsule(inst)
    x0, x1, y0, y1 = pr.bbox2d
    r = pr.data["corner_radius"]
    left, right, low, high = x0+r, x1-r, y0+r, y1-r

    def distance(pt):
        x, y = pt
        dx, dy = max(left-x, x-right), max(low-y, y-high)
        return math.hypot(max(dx, 0), max(dy, 0)) + min(0, max(dx, dy))

    if max(distance(a), distance(b)) + radius <= r:
        return None
    core = [(left, low), (right, low), (right, high), (left, high)]
    gap = min(segment_distance(a, b, core[i-1], q) for i, q in enumerate(core))
    return min(gap, distance(a), distance(b)) - r - pk["entry_flare"]["offset"] - radius


def _check_cylinder_seat(part):
    """Derive the channel and bore from the current resolved cut geometry."""
    from .calc import cylinder_seat
    from .errors import CadError

    params = dict(part.cylinder_seat)
    channel, bore = params.pop("channel"), params.pop("bore")
    basis = params.pop("basis")

    def issue(message):
        return _f("seat_fit", "error", part.name, message)

    if len(part.pockets) != 1 or part.pockets[0]["name"] != channel:
        return issue("气缸座需要唯一且与指定名称一致的开口槽。")
    pocket = part.pockets[0]
    profile = pocket["profile"]
    if (profile.shape != "rect" or profile.data.get("corner_radius") or pocket.get("entry_flare")
            or not (radius := _finished_root_radius(part, pocket, symmetric=True))):
        return issue("无法确认顶面开口矩形槽及两侧等半径根部圆角。")
    x0, x1, y0, y1 = profile.bbox2d
    if x1 != part.profile.bbox2d[1] or any(
        b["face"] != "top" or b["profile"].bbox2d[1] > x0 for b in part.bosses
    ):
        return issue("需沿 +X 开口，凸台须位于槽闭端外侧。")
    holes = [h for h in part.holes if h.name == bore]
    if len(holes) != 1:
        return issue("气缸座需唯一指定导向孔。")
    hole = holes[0]
    if (hole.type != "simple" or not hole.through or hole.slot or hole.face != "top"
            or len(hole.instances) != 1):
        return issue("导向孔须为单个从槽底贯穿的圆孔。")
    x, y, z = hole.instances[0].xyz
    if (abs(z - (part.thickness - pocket["depth"])) > 1e-8 or abs(z - hole.depth) > 1e-8
            or abs(y - (y0+y1)/2) > 1e-8 or not x0 < x < x1):
        return issue("导向孔需在槽中心线上，从槽底贯穿至背面。")
    params.update(channel_width_mm=y1-y0, root_radius_mm=radius, end_distance_mm=x-x0,
                  bore_diameter_mm=hole.drill, channel_depth_mm=pocket["depth"], bore_length_mm=hole.depth)
    try:
        report = cylinder_seat(params)
    except CadError as exc:
        return issue(str(exc))
    result = report["result"]
    problems = list(report["warnings"])
    if min(x1-x, x-x0, (y1-y0)/2) <= hole.drill/2:
        problems.append("导向孔在槽底破边或相切。")
    message = (f"截面间隙下界 {result['remaining_mm']:.6g} mm，"
               f"削平段伸出 {result['flat_reach_margin_mm']:.6g} mm，"
               f"导向覆盖 {result['pilot_overlap_min_mm']:.6g} mm。")
    return dict(_f("seat_fit", "error" if problems else "info", part.name, message + "".join(problems)),
                basis=basis, inputs=params, result=result)


def _deepest_cuts(p: ResolvedPart) -> ResolvedPart:
    """Conservative union of nominal and positive axial deviations for collision checks."""
    holes = []
    changed = False
    for h in p.holes:
        pilot = max(0., (h.pilot_depth_tolerance or (0., 0.))[1])
        thread = max(0., (h.thread_depth_tolerance or (0., 0.))[1])
        seat = max(0., (h.counterbore_depth_tolerance or (0., 0.))[1])
        if pilot or thread or seat:
            h = replace(h, depth=h.depth+pilot,
                        thread_depth=None if h.thread_depth is None else h.thread_depth+thread,
                        cbore=None if h.cbore is None else (h.cbore[0], h.cbore[1]+seat))
            changed = True
        holes.append(h)
    return replace(p, holes=holes) if changed else p


def hole_edge_screen_mm(nominal_mm: float) -> float:
    """Project R002 screening value, not a load or strength calculation."""
    return max(2.0, 0.5 * nominal_mm)


def angle_edge_review(p: ResolvedPart) -> dict | None:
    """Screen extension of the two free ends with bend and slot centres fixed."""
    from .ir.sheet_metal_mass import slotted_angle

    plan = slotted_angle(p)
    if not plan:
        return None
    bend, = p.bends
    cross = plan["cross"]
    lo, hi = p.profile.bbox2d[:2] if cross else p.profile.bbox2d[2:]
    corner = p.finishes[0]["size"] if p.finishes else 0.
    extensions = {"base": 0., "flange": 0.}
    holds = set()
    for h in p.holes:
        flange = h.face == bend["edge"]
        leg = "flange" if flange else "base"
        limit = bend["length"] if flange else plan["span"]
        for inst in h.instances:
            a, b, radius = h.capsule(inst)
            required = radius + hole_edge_screen_mm(h.nominal)
            for end in (a, b):
                if flange:
                    along = end[0]
                    reach = end[1] if bend["direction"] == "up" else p.thickness-end[1]
                else:
                    along = end[1-cross]
                    reach = plan["sign"]*(end[cross]-plan["start"])
                side = min(along-lo, hi-along)
                if side < required-1e-8:
                    holds.add("side_edge")
                if reach-bend["radius"]-p.thickness < required-1e-8:
                    holds.add("bend_tangent")
                # Offset the convex free boundary by the desired clearance.
                setback = required
                if corner and p.finishes[0]["type"] == "chamfer":
                    setback = max(required, corner+math.sqrt(2)*required-side)
                elif required <= side < corner:
                    setback = corner-math.sqrt(max(0., (corner-required)**2-(corner-side)**2))
                extensions[leg] = max(extensions[leg], reach+setback-limit)
    extra = {k: math.ceil(max(0., v-1e-9)*1000)/1000 for k, v in extensions.items()}
    return dict(scope="R002_free_ends_only", extension_mm=extra, fixed_edge_holds=sorted(holds),
                added_volume_mm3=sum(extra.values())*(hi-lo)*p.thickness,
                assembly_verified=False, production_release=False)


def check_part(p: ResolvedPart) -> list[Finding]:
    out: list[Finding] = _example_findings("R020", [(m["item_ref"], f"mount {m['name']}") for m in p.mounts])
    if p.cylinder_seat:
        out.append(_check_cylinder_seat(p))
    reference = MATERIALS.get(p.material, {}).get("density")
    if reference and not math.isclose(p.density, reference, rel_tol=1e-9):
        out.append(dict(_f("R018", "warning", "material_density_kg_m3",
                           f"{p.material} 规格密度 {p.density:g} kg/m³ 与项目库 {reference:g} kg/m³ 不同，"
                           f"同体积按库值计算质量变化 {reference / p.density - 1:+.2%}",
                           "保留历史规格，核对牌号、材料证明及质量覆盖，确认前勿据此选型或报价"),
                        material=p.material, specified_density_kg_m3=p.density,
                        library_density_kg_m3=reference))
    # R001 属性完整性
    if p.material == "不锈钢":
        out.append(_f("R001", "error", "material", "仅记录了不锈钢材料类别，未确认牌号",
                      "从材料清单或设计要求核实牌号，不能按密度推断"))
    for key, val in (("part_no", p.part_no), ("title", p.title), ("material", p.material)):
        if not val:
            out.append(_f("R001", "error", p.name, f"缺少 {key}", f"在 spec 中填写 {key}"))
    if p.category in ("machined", "sheet_metal", "weldment") and not p.surface_treatment:
        out.append(_f("R001", "warning", p.name, "未指定表面处理", "填写 surface_treatment，如 '阳极氧化黑'/'镀锌'/'无'"))

    out += [dict(f) for f in p.weld_findings]  # W001–W005 焊接件规则（解析时生成）
    out.extend(_upright_access(p))
    screen_cuts = (p.base_type == "extrude" and p.profile and p.profile.shape == "rect"
                   and not p.profile.data.get("corner_radius") and not p.bosses
                   and any(pk.get("through") and pk["profile"].shape == "polygon" for pk in p.pockets))
    # R002/R003 孔边距、孔是否破边
    walls = {row["target"]: row["wall_mm"] for row in plate_clearances(p)}
    if p.pockets and p.finishes and not p.bosses and p.profile and p.profile.shape == "polygon":
        from .ir.arm_plate import arm_geometry

        try:
            _, _, (root, end, lower, upper) = arm_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes)
        except ValueError:
            pass
        else:
            for group in p.holes:
                if group.face == "left":
                    for site in group.instances:
                        u, v = site.uv
                        gap = min(u-root, end-u, v-lower, upper-v)
                        walls[f"{group.name}[{site.index}]"] = gap-group.max_dia/2
    for h in p.holes:
        outline = face_outline(h.face, h.plate_box or p.bbox, None if h.plate_box else p.profile, h.at,
                               extrude=p.base_type == "extrude")
        min_wall = hole_edge_screen_mm(h.nominal)
        for inst in h.instances:
            p1, p2, rad = h.capsule(inst)
            tgt = f"{h.name}[{inst.index}]"
            if p.tube_stock:
                from .ir.tube_stock import tangent_gap

                flat = tangent_gap(p.profile, h.face, inst.uv[0], rad)
                if flat < min_wall:
                    out.append({**_f("R002", "warning", tgt,
                        f"管孔边至圆角切线净距 {flat:g} mm，低于项目预筛值 {min_wall:g} mm",
                        "核对弯角实测范围、孔位偏差与连接强度。移孔前联查对壁孔和装配销轴"),
                        "bend_mm": flat, "screen_mm": min_wall, "face": h.face})
            if screen_cuts and h.at is None and not h.plate_box and not h.sheet_base_box:
                for cut in opening_cuts(p, h, inst):
                    clearance = cut["projected_gap_mm"]
                    if clearance <= 1e-7:
                        tangent = abs(clearance) <= 1e-7
                        contact = "相切" if tangent else "重叠"
                        out.append({**_f("R019", "warning", tgt,
                            f"孔口与横向贯穿切口 {cut['pocket']} 在入口面投影{contact}，间距 {clearance:.3f} mm",
                            "核对切口起点、孔位和开口直径偏差，复测过渡面。仅增加端壁未必能消除接触"),
                            **cut, "face": h.face, "contact": "tangent" if tangent else "overlap"})
            if tgt in walls:
                wall = walls[tgt]
            else:
                gap = min(dist_to_outline(p1, outline), dist_to_outline(p2, outline))
                if h.slot and gap > 0:
                    gap = min(segment_distance(p1, p2, outline[i-1], q) for i, q in enumerate(outline))
                wall = gap - rad
            if wall <= 1e-6:
                message = "孔与零件轮廓相切，孔边无壁" if wall >= -1e-6 else "孔超出零件轮廓"
                out.append(_f("R003", "error", tgt, message, "调整孔位置或零件外形"))
            elif wall < min_wall:
                fix = f"按预筛值核对孔中心线至边界距离 ≥ {rad + min_wall:.2f} mm，复核工况和公差"
                if p.base_type == "extrude" and not p.bosses and not h.plate_box and not h.sheet_base_box:
                    # Any translation must fit the fixed-orientation capsule plus both margins.
                    # This bounding-box test can prove infeasibility, never feasibility.
                    for axis in range(2):
                        coords = [pt[axis] for pt in outline]
                        span = max(coords) - min(coords)
                        width = abs(p2[axis] - p1[axis]) + 2 * rad
                        limit = (span - width) / 2
                        if limit < min_wall - 1e-6:
                            fix = (f"面内{'UV'[axis]}向跨度 {span:.2f} mm，孔投影宽 {width:.2f} mm，"
                                   f"两侧最小余壁上限 {limit:.2f} mm。仅平移孔无法达到预筛值，"
                                   f"该方向至少需 {width + 2 * min_wall:.2f} mm。复核外形、紧固接口和公差，"
                                   "另行校核强度")
                            break
                out.append(_f("R002", "warning", tgt, f"孔边距不足：壁厚 {wall:.2f} mm < {min_wall:.2f} mm",
                              fix))
        # R004 盲孔深度
        if not h.through:
            extent = face_depth(h.face, h.sheet_base_box or h.plate_box or p.bbox, h.at)
            extra = max(0., (h.pilot_depth_tolerance or (0., 0.))[1])
            full_depth = h.depth + extra + h.drill_point_depth
            if h.drill_point_exit_depth is not None:
                out.append(_f("R004", "warning", h.name,
                              f"钻尖按指定深度穿出，出口直径约 {2 * h.drill_point_exit_radius:.3f} mm",
                              "核对背面开口、毛刺、密封和配合要求"))
            elif full_depth >= extent - 0.5:
                basis = "计入底孔深度上偏差，" if extra else ""
                out.append(_f("R004", "error", h.name, f"{basis}盲孔总深 {full_depth:g} 接近/超过料厚 {extent}",
                              "核对钻尖、深度偏差和剩余壁厚，复核后调整设计"))
        # R005 螺纹有效长度
        if h.type == "tapped" and h.thread_depth is not None:
            k = 2.0 if p.material.startswith("AL") or p.material == "POM" else 1.5
            loss = min(0., (h.thread_depth_tolerance or (0., 0.))[0])
            shallow = h.thread_depth + loss
            if shallow < k * h.nominal * 0.75:
                basis = "计入牙深下偏差，" if loss else ""
                out.append(_f("R005", "warning", h.name,
                              f"{basis}螺纹深度 {shallow:g} 偏浅（{p.material} 建议 ≥ {k * h.nominal * 0.75:g}）",
                              "核对有效牙长和载荷，加深前复查底孔余量和钻尖余壁"))
    cuts = _deepest_cuts(p)
    basis = "按名义及深度上偏差包络，" if cuts is not p else ""
    side_checks = side_drill_clearances(cuts)
    seen_pairs = {row["target"] for row in side_checks if row["kind"] == "pair"}
    for pair in opposed_drill_pairs(cuts):
        gap = pair["cut_gap_mm"]
        if pair["target"] in seen_pairs or gap >= 2.0-1e-9:
            continue
        contact = gap <= 1e-6
        reason = "相切或相交" if contact else f"净距 {gap:.4g} mm < 2 mm"
        out.append(_f("R006", "error" if contact else "warning", pair["target"],
                      basis + f"对钻盲孔含钻尖{reason}，两进刀面间距 {pair['entry_span_mm']:.6g} mm",
                      "核对局部进刀面、两侧直段与钻尖、公差和最小余壁要求"))
    for row in side_checks:
        gap = row["wall_mm"]
        if row["kind"] == "pair":
            if gap <= 1e-6:
                out.append(_f("R006", "error", row["target"], basis + "异面盲孔底孔相切或相交，核对钻尖和钻深"))
            elif gap < 2.0:
                out.append(_f("R006", "warning", row["target"], basis + f"异面盲孔底孔间净距 {gap:.2f} mm < 2 mm"))
        elif row["status"] == "no_entry_face":
            out.append(_f("R003", "error", row["target"], "侧面盲孔中心不在指定的进刀面上"))
        elif gap <= 1e-6:
            out.append(_f("R004", "error", row["target"], basis + "盲孔底孔或钻尖与截面轮廓相切或破边"))
        elif gap <= .5:
            out.append(_f("R004", "warning", row["target"], basis + f"侧钻底孔至截面轮廓净距仅 {gap:.3f} mm，复核局部余厚"))
    # R006 孔间距
    reported_crossings = set()
    for row in counterbore_crossings(cuts):
        reported_crossings.add(row["target"])
        xyz = ", ".join(f"{v:.3f}" for v in row["witness_mm"])
        if row["drill_intersects"]:
            reason = f"柱形沉孔与侧面盲孔圆柱段相切或相交，侧钻深度 {row['drill_first_mm']:.3f} mm 处开始接触"
        else:
            reason = "柱形沉孔触及侧孔螺纹公称包络，底孔圆柱段未相交"
        if "thread_envelope_first_mm" in row:
            reason += f"，沿螺纹公称直径延伸至 {row['thread_envelope_first_mm']:.3f} mm 处开始接触"
            if row["thread_envelope_intersects"]:
                reason += "（在标注牙深内或端点）"
            else:
                reason += f"（超过标注牙深 {row['thread_end_to_contact_mm']:.3f} mm）"
        out.append(_f("R006", "error", row["target"], f"{basis}{reason}，核对点 ({xyz}) mm",
                      "核对沉孔支承面、底孔深度与有效牙长，未经复核禁止投产"))
    for channel in counterbore_channels(p):
        target = f"{channel['group']}[{channel['instance']}]"
        cut = channel["pocket"]
        rim = f"孔口圆周受影响 {channel['rim_fraction']:.2%}"
        seat = (f"单槽切除名义支承环面积 {channel['seat_removed_mm2']:.3f} mm²"
                f"（原环面积 {channel['nominal_annulus_mm2']:.3f} mm²）")
        if channel["reaches_seat"]:
            out.append(_f("R016", "error", target, f"横槽 {cut} 到达沉孔环形支承面，{rim}，{seat}，支承完整性待核",
                          "复核槽深和支承面接触范围，调整槽位或沉孔结构后复测"))
        else:
            heights = "、".join(f"{h:g}" for h in channel["wall_levels_mm"])
            out.append(_f("R016", "warning", target,
                          f"横槽 {cut} 改变沉孔孔口，标注深度 {channel['depth_mm']:g} mm，局部孔壁高 {heights} mm，{rim}，{seat}",
                          "按原基面计深，按局部低面复核头部外露及装配间隙"))
    for row in counterbore_webs(cuts):
        gap = row["wall_mm"]
        if row["target"] in reported_crossings or gap >= 2.0:
            continue
        region = "侧孔钻尖" if row["tip_reduces_wall"] else "侧孔底钻圆柱段"
        if row["status"] == "contact_or_overlap":
            message = f"柱形沉孔与{region}相切或相交"
        else:
            label = "极限净距" if basis else "名义净距"
            message = f"柱形沉孔与{region}{label} {gap:.6g} mm < 2 mm"
        if row["tip_reduces_wall"]:
            message += f"，底钻圆柱段净距 {row['cylinder_wall_mm']:.6g} mm"
        out.append(_f("R006", "error" if gap <= 1e-6 else "warning", row["target"], basis + message,
                      "复核沉孔支承面、侧孔钻深、钻尖形状及加工偏差"))
    all_inst = [(h, i) for h in p.holes for i in h.instances]
    for a in range(len(all_inst)):
        for b in range(a + 1, len(all_inst)):
            (ha, ia), (hb, ib) = all_inst[a], all_inst[b]
            if ia.face != ib.face or ha.at != hb.at:
                continue
            a1, a2, ra = ha.capsule(ia)
            b1, b2, rb = hb.capsule(ib)
            wall = segment_distance(a1, a2, b1, b2) - ra - rb
            tgt = f"{ha.name}[{ia.index}]~{hb.name}[{ib.index}]"
            if wall <= 1e-6:  # 相切（壁厚 0）同样打穿
                out.append(_f("R006", "error", tgt, "两孔重叠" if wall < -1e-6 else "两孔相切（孔间无壁）",
                              f"孔距至少 {ra + rb + 2.0:g} mm（孔间壁厚 ≥ 2 mm）"))
            elif wall < 2.0:
                out.append(_f("R006", "warning", tgt, f"孔间壁厚 {wall:.2f} mm < 2 mm"))
    # R007 型腔底厚
    for pk in p.pockets:
        if not pk["through"]:
            floor = face_depth(pk["face"], p.bbox, pk.get("at")) - pk["depth"]
            if floor < 0:
                out.append(_f("R007", "error", pk["name"], "型腔深度超过料厚", "改为 through 或减小深度"))
            elif floor < 1.5:
                out.append(_f("R007", "warning", pk["name"], f"型腔底厚 {floor:.2f} mm < 1.5 mm"))
    # R012 孔骑在型腔侧壁上：同面的孔一部分落在型腔底、一部分落在原表面，钻头单边切削会偏斜，孔口也残缺
    for pk in p.pockets:
        if pk["face"] not in ("top", "bottom") or pk.get("at") is not None:
            continue
        poly = list(pk["profile"].outline)
        for h in p.holes:
            if h.face != pk["face"] or h.at is not None:
                continue
            r = h.max_dia / 2
            for inst in h.instances:
                if pk["through"] and pk["profile"].shape == "slot" and h.slot:
                    # A slot end may cross the notch even when its centre clears it.
                    data = pk["profile"].data
                    angle = math.radians(data["angle"])
                    half = (data["length"] - data["width"]) / 2
                    dx, dy = half * math.cos(angle), half * math.sin(angle)
                    x, y = data["center"]
                    a, b, radius = h.capsule(inst)
                    gap = segment_distance(a, b, (x-dx, y-dy), (x+dx, y+dy)) - radius - data["width"]/2
                    if gap < 1 - 1e-8:
                        out.append(_f("R012", "error" if gap <= 1e-8 else "warning", f"{h.name}[{inst.index}]",
                                      f"腰孔与贯通槽 {pk['name']} 直壁净距 {gap:.2f} mm < 1 mm",
                                      "复核槽端、槽宽、圆角和定位公差"))
                    continue
                if pk.get("entry_flare"):
                    gap = _flare_clearance(pk, h, inst)
                    if gap is not None:
                        if gap < 1:
                            out.append(_f("R012", "error" if gap <= 0 else "warning", f"{h.name}[{inst.index}]",
                                          f"孔与型腔 {pk['name']} 外扩入口净距 {gap:.2f} mm < 1 mm",
                                          "按外扩后的开口避让孔及沉孔"))
                        continue
                    d = r
                else:
                    d = dist_to_outline(inst.uv, poly)  # 型腔内为正
                if d >= r and not pk["through"] and not h.through:
                    # R013 孔在型腔底面内但深度仍从原表面算起：未到型腔底则孔落空；超过则图上孔深/螺纹深与实际
                    # （从型腔底量起）不符，螺纹的一段也落在铣空处
                    floor = p.bbox.zmax - pk["depth"] if pk["face"] == "top" else p.bbox.zmin + pk["depth"]
                    what = "未到型腔底，孔实际不存在" if h.depth <= pk["depth"] + 1e-9 else \
                        f"实际从型腔底只深 {h.depth - pk['depth']:g}，标注孔深与实际不符"
                    out.append(_f("R013", "error", f"{h.name}[{inst.index}]",
                                  f"孔在型腔 {pk['name']} 底面内，深度 {h.depth:g} 却从原表面算起（型腔深 {pk['depth']:g}），{what}",
                                  f"孔改从型腔底面起算：加 at: {floor:g}（同一组孔须都在型腔底内，否则拆成两组）"))
                    continue
                if -r - 1.0 < d < r:
                    out.append(_f("R012", "error" if abs(d) < r else "warning", f"{h.name}[{inst.index}]",
                                  f"孔骑在型腔 {pk['name']} 的侧壁上（孔心距型腔边 {d:+.2f} mm，孔半径 {r:g}）"
                                  if abs(d) < r else f"孔离型腔 {pk['name']} 侧壁仅 {-d - r:.2f} mm < 1 mm",
                                  "孔整个放进型腔底面内，或离型腔边 ≥ 1 mm"))
    # R014 有凸台时顶/底面孔的起算面：未写 at 的孔从零件最外表面（最高凸台顶）起算，
    # 孔心处实际表面若是板面或较低的凸台顶，盲孔会悬空或深度不符；孔骑在凸台边上同样报
    for face in ("top", "bottom"):
        bs = [b for b in p.bosses if b["face"] == face and b.get("at") is None]
        if not bs or p.thickness is None:
            continue
        sgn = 1 if face == "top" else -1
        start = p.bbox.zmax if face == "top" else p.bbox.zmin
        plate = p.bbox.zmin + p.thickness if face == "top" else p.bbox.zmax - p.thickness
        for h in p.holes:
            if h.face != face or h.plate_box is not None:
                continue
            r = h.max_dia / 2
            if h.at is not None:  # 写了起算面：孔位却在更高的凸台范围内 → 孔口埋在凸台实体里
                for inst in h.instances:
                    for b in bs:
                        top_ = b["z0"] + b["height"]
                        if dist_to_outline(inst.uv, list(b["profile"].outline)) > -r and \
                                b["z0"] - 1e-6 <= h.at < top_ - 1e-6:
                            out.append(_f("R014", "error", f"{h.name}[{inst.index}]",
                                          f"孔起算面 at={h.at:g} 在凸台 {b['name']} 内部（凸台顶 {top_:g}），孔口埋在实体里",
                                          f"凸台上的孔改为 at: {top_:g} 或不写 at；凸台内外的孔拆成两组"))
                            break
                continue
            for inst in h.instances:
                surf, edge = plate, None
                for b in bs:
                    d = dist_to_outline(inst.uv, list(b["profile"].outline))
                    if abs(d) < r:
                        edge = b["name"]
                    elif d >= r:
                        surf = max(surf, b["z0"] + b["height"]) if sgn > 0 else min(surf, b["z0"] - b["height"])
                tgt = f"{h.name}[{inst.index}]"
                if edge:
                    out.append(_f("R014", "error", tgt, f"孔骑在凸台 {edge} 的边上（一部分在凸台顶、一部分在板面）",
                                  "孔整个放到凸台顶面内或凸台外"))
                elif abs(surf - start) > 1e-6 and not h.through:
                    gap = abs(start - surf)
                    what = "孔悬空，实际不存在" if h.depth <= gap + 1e-9 else f"实际只深 {h.depth - gap:g}，标注孔深与实际不符"
                    out.append(_f("R014", "error", tgt,
                                  f"孔所在处表面在 {surf:g}，孔深 {h.depth:g} 却从零件最外表面 {start:g} 起算，{what}",
                                  f"孔改从所在表面起算：加 at: {surf:g}（同一组孔须在同一表面上，否则拆成两组）"))
    # R014（型腔）：有凸台时型腔跨凸台边（一部分在凸台顶、一部分在板面）——起算面不唯一
    tops_ = [b for b in p.bosses if b["face"] == "top" and b.get("at") is None]
    for pk in p.pockets:
        if pk["face"] == "top" and pk.get("at") is None and tops_ and abs(p.bbox.zmax - max(
                b["z0"] + b["height"] for b in tops_)) < 1e-9:
            poly = list(pk["profile"].outline)
            ins = [any(dist_to_outline(q, list(b["profile"].outline)) > 0 for b in tops_) for q in poly]
            if any(ins) != all(ins) or any(point_in_polygon(c, poly) for b in tops_ for c in b["profile"].outline) \
                    and not all(ins):
                out.append(_f("R014", "error", pk["name"], "型腔跨凸台边（一部分在凸台顶、一部分在板面），起算面不唯一",
                              "型腔整个放在凸台顶面内或凸台外，或写 at 指定起算面"))
    # R015 凸台须立在板上：凸台轮廓伸出板外（悬空）
    if p.base_type == "extrude" and p.profile is not None:
        outer = list(p.profile.outline)
        for b in p.bosses:
            if b["face"] == "top" and any(dist_to_outline(q, outer) < -1e-6 for q in b["profile"].outline):
                out.append(_f("R015", "error", b["name"], "凸台轮廓伸出板外（悬空部分无法加工/铸出）",
                              "移动凸台或减小凸台尺寸，使其整个落在板面内"))
    # R009 深孔：孔深/钻径 > 10 普通麻花钻难加工（排屑、偏斜）
    for h in p.holes:
        if h.slot:
            continue
        L = h.depth  # Includes the local stock chord for recessed side drilling.
        if h.drill > 0 and L / h.drill > 10:
            out.append(_f("R009", "warning", h.name, f"孔深/孔径 = {L:g}/{h.drill:g} = {L / h.drill:.0f} > 10，属深孔，钻削易偏斜",
                          "加大孔径、两面对钻，或改为台阶孔减少有效深度"))
        # R010 is a project screening allowance, not a tap manufacturer's limit.
        if h.type == "tapped" and not h.through and h.thread_depth is not None:
            pilot = h.depth + (h.pilot_depth_tolerance or (0., 0.))[0]
            thread = h.thread_depth + (h.thread_depth_tolerance or (0., 0.))[1]
            reserve = pilot - thread
            recommended = .5 * h.nominal
            if reserve < recommended - 1e-6:
                basis = ("按两项深度极限" if h.pilot_depth_tolerance and h.thread_depth_tolerance else
                         "缺偏差项按名义值" if h.pilot_depth_tolerance or h.thread_depth_tolerance else "按名义深度")
                out.append(_f("R010", "warning", h.name,
                              f"{len(h.instances)} 处盲螺孔{basis}，底孔直壁深 {pilot:g} 减攻牙深 {thread:g}，"
                              f"余量 {reserve:g} mm，比项目建议 0.5d = {recommended:g} mm 少 {recommended-reserve:g} mm",
                              "核对丝锥切削锥、排屑和深度偏差。改深前复核钻尖余壁、交叉孔、有效啮合及安装孔表"))
    # R011 型腔内角：直角内角铣不出；圆角半径过小时刀具长径比过大
    for pk in ([] if p.casting or p.tube_stock else p.pockets):  # 铸件和已验证管材的固有空腔无需铣出
        pr = pk["profile"]
        if pr.shape == "polygon" and (corners := _sharp_inner_corners(p.bbox, pk)):
            out.append(_f("R011", "warning", pk["name"], f"异形型腔有 {corners} 处尖的内角，立铣刀加工不出（会留刀具半径圆角）",
                          "内角改成圆角（用多点折线近似圆弧，或改用圆、长圆槽），或在图上注明允许留刀具圆角"))
        if pr.shape != "rect":
            continue
        if p.base_type == "extrude" and (open_rect_edge_step(p.bbox, pk)
                                         or (not p.bosses and open_rect_pocket_axis(p.profile, pk))):
            continue
        r = float(pr.data.get("corner_radius") or 0.0)
        depth = face_depth(pk["face"], p.bbox, pk.get("at")) if pk["through"] else pk["depth"]
        if r <= 0:
            r = _finished_root_radius(p, pk) or 0.
        if r <= 0:
            if p.base_type == "extrude" and _open_pocket_corners(p, pk):
                continue
            out.append(_f("R011", "warning", pk["name"], "矩形型腔内角为直角，立铣刀加工不出（会留刀具半径圆角）",
                          f"给 profile 加 corner_radius（建议 ≥ 深度/6 = {depth / 6:.1f}，且取常用刀具半径）"))
        elif depth / (2 * r) > 3 + 1e-9:
            out.append(_f("R011", "info", pk["name"],
                          f"型腔内角 R{r:g}、深 {depth:g}：刀具长径比 {depth / (2 * r):.1f} > 3，需加长刀、效率低",
                          f"内角加大到 R{depth / 6:.1f} 以上"))
    # R008 钣金：孔到折弯边距离 ≥ 2t + r
    if p.base_type == "sheet_metal" and p.thickness:
        if p.tray:
            limit = 2 * p.thickness + p.bends[0]["radius"]
            for i, (_, distance) in enumerate(p.tray.hole_positions, 1):
                gap = distance - p.tray.end_bend_setback - p.tray.hole_diameter / 2
                if gap < limit:
                    out.append(_f("R008", "warning", f"EndClearanceHoles[{i}]",
                                  f"端法兰孔边到折弯切线 {gap:.2f} mm < 2t+r={limit:.2f} mm，折弯可能拉变形"))
        for bend in p.bends:
            limit = 2 * p.thickness + bend["radius"]
            for h in p.holes:
                if h.face == bend["edge"]:  # 翻边上的孔：孔边到底板内表面 ≥ 2t + r
                    for inst in h.instances:
                        # 翻边面内的 v 坐标就是 z，取腰槽靠近底板的一端。
                        a, b, radius = h.capsule(inst)
                        hgt = min(a[1], b[1]) if bend["direction"] == "up" else p.thickness - max(a[1], b[1])
                        d = hgt - p.thickness - radius
                        if d < limit:
                            out.append(_f("R008", "warning", f"{h.name}[{inst.index}]",
                                          f"翻边孔离折弯 {d:.2f} mm < 2t+r={limit:.2f} mm，折弯会拉变形",
                                          "提高孔位或先折弯后加工"))
                    continue
                if h.face not in ("top", "bottom"):
                    continue
                for inst in h.instances:
                    a, b, radius = h.capsule(inst)
                    d = {"front": min(a[1], b[1]) - p.bbox.ymin, "back": p.bbox.ymax - max(a[1], b[1]),
                         "left": min(a[0], b[0]) - p.bbox.xmin, "right": p.bbox.xmax - max(a[0], b[0])}[bend["edge"]] - radius
                    if d < limit:
                        out.append(_f("R008", "warning", f"{h.name}[{inst.index}]",
                                      f"孔离 {bend['edge']} 折弯 {d:.2f} mm < 2t+r={limit:.2f} mm，折弯会拉变形"))
    out += _check_shaft(p)
    out += _check_precision(p)
    return out


from .precision import IT_GRADE_RA  # noqa: E402  配合精度 → 建议最大 Ra（μm）


def _check_precision(p: ResolvedPart) -> list[Finding]:
    from .ir.part import FORM_TOLS
    out: list[Finding] = []
    letters = [d["name"] for d in p.datums]
    for x in {n for n in letters if letters.count(n) > 1}:
        out.append(_f("G003", "error", f"datum {x}", "基准字母重复", "每个基准用不同字母"))
    for g in p.geotols:
        tgt = f"{g['type']}@{g['target']}"
        for x in g["datums"]:
            if x not in letters:
                out.append(_f("G001", "error", tgt, f"引用了未定义的基准 {x}", f"在 datums 中定义 {x}"))
        if g["type"] in FORM_TOLS and g["datums"]:
            out.append(_f("G002", "warning", tgt, "形状公差不应带基准", "去掉 datums"))
        elif g["type"] not in FORM_TOLS and not g["datums"]:
            out.append(_f("G002", "error", tgt, "方向/位置/跳动公差必须指定基准", "填写 datums"))
        if any(d["target"] == g["target"] for d in p.datums if d["name"] in g["datums"]):
            out.append(_f("G005", "error", tgt, "公差以自身为基准", "改用其他基准"))
    # 配合轴段/孔的粗糙度：IT6/IT7 配合面必须标细粗糙度
    ra_of = {r["target"]: r["ra"] for r in p.roughness}
    for h in p.holes:  # 配合孔（H7 等）
        digits = "".join(ch for ch in (h.tolerance or "") if ch.isdigit())
        need = IT_GRADE_RA.get(int(digits)) if digits else None
        got = ra_of.get(f"hole:{h.name}")
        if need and (got is None or got > need):
            out.append(_f("G004", "warning", f"hole:{h.name}",
                          f"{h.name} 为 {h.tolerance} 配合孔，粗糙度{'未标注' if got is None else f' Ra{got:g} 偏粗'}",
                          f"在 roughness 中加 {{'target': 'hole:{h.name}', 'ra': {need:g}}}"))
    for i, tol in enumerate(p.shaft_tolerances):
        if not tol:
            continue
        digits = "".join(ch for ch in tol if ch.isdigit())
        if not digits:
            continue
        need = IT_GRADE_RA.get(int(digits))
        got = ra_of.get(f"step:{i}")
        if need and (got is None or got > need):
            out.append(_f("G004", "warning", f"step:{i}",
                          f"轴段 {i} 为 {tol} 配合，粗糙度{'未标注' if got is None else f' Ra{got:g} 偏粗'}",
                          f"在 roughness 中加 {{'target': 'step:{i}', 'ra': {need:g}}}"))
    for k, b in enumerate(p.shaft_bores):  # 配合内孔（H7 等）同样要注粗糙度
        digits = "".join(ch for ch in (b["tol"] or "") if ch.isdigit())
        need = IT_GRADE_RA.get(int(digits)) if digits else None
        got = ra_of.get(f"bore:{k}")
        if need and (got is None or got > need):
            out.append(_f("G004", "warning", f"bore:{k}",
                          f"内孔 Φ{b['d']:g}{b['tol']} 粗糙度{'未标注' if got is None else f' Ra{got:g} 偏粗'}",
                          f"在 roughness 中加 {{'target': 'bore:{k}', 'ra': {need:g}}}"))
    # 轴上配合段（IT5–IT7）不注几何公差：装配后跳动无从检验（审图常见退回项）
    fits = [i for i, t in enumerate(p.shaft_tolerances)
            if t and any(ch.isdigit() for ch in t) and int("".join(ch for ch in t if ch.isdigit())) <= 7]
    fits += [f["step"] for f in p.shaft_features if f["kind"] == "gear" and f["step"] not in fits]
    toled = {g["target"] for g in p.geotols}
    bare = [i for i in fits if f"step:{i}" not in toled]
    if len(fits) >= 2 and bare:
        a, b = fits[0], fits[-1]
        out.append(_f("G006", "warning", ",".join(f"step:{i}" for i in bare),
                      f"轴段 {', '.join(map(str, bare))} 为配合段（含齿轮段），未注几何公差",
                      f"常用注法：基准 A = step:{a}、B = step:{b}（两端轴承位），轴承位注圆柱度；"
                      f"其余配合段/齿顶圆注对 A、B 的径向圆跳动（circular_runout，datums [A, B]）"))
    return out


def _check_shaft(p: ResolvedPart) -> list[Finding]:
    from .standards import KEY_LENGTHS
    out: list[Finding] = []
    for f in p.shaft_features:
        z0, z1 = p.step_z(f["step"])
        if f["z0"] < z0 - 1e-6 or f["z1"] > z1 + 1e-6:
            out.append(_f("S002", "error", f["name"], f"{f.get('callout', f['name'])} 超出所在轴段 {f['step']}（{z0:g}–{z1:g}）",
                          "缩短长度或调整 offset/position"))
            continue
        if f["kind"] == "keyway":
            if f["length"] not in KEY_LENGTHS:
                near = min(KEY_LENGTHS, key=lambda x: abs(x - f["length"]))
                out.append(_f("S001", "warning", f["name"], f"键槽长 {f['length']:g} 不在 GB/T 1096 长度系列",
                              f"改为 {near}"))
            # 自由端和同径分段没有轴肩，不影响另一端的间距检查。
            i = f["step"]
            ends = ((i - 1, f["z0"] - z0), (i + 1, z1 - f["z1"]))
            margin = min((gap for j, gap in ends if 0 <= j < len(p.shaft_steps)
                          and abs(p.shaft_steps[j][1] - p.shaft_steps[i][1]) >= 1e-6), default=math.inf)
            if margin < 2:
                out.append(_f("S003", "warning", f["name"], f"键槽距轴肩 {margin:g} mm < 2 mm，铣刀会碰轴肩",
                              "键槽两端距轴肩留 2–5 mm"))
    feats = sorted(p.shaft_features, key=lambda f: f["z0"])
    for a, b in zip(feats, feats[1:]):
        if b["z0"] < a["z1"] - 1e-6:
            out.append(_f("S004", "error", f"{a['name']}~{b['name']}", "轴上特征沿轴向重叠", "调整位置"))
    out += _check_shaft_design(p)
    for i, ((L, d), (L2, d2)) in enumerate(zip(p.shaft_steps, p.shaft_steps[1:])):
        tol = p.shaft_tolerances
        if abs(d - d2) < 1e-6:
            t1, t2 = (tol[i], tol[i + 1]) if tol else (None, None)
            if (t1 or None) != (t2 or None):
                out.append(_f("S005", "info", f"step{i}/{i + 1}", "相邻轴段同径但公差不同，加工时需分界线", None))
            else:  # 同径同公差却分成两段：图上多一条无意义的轮廓线和重复的直径尺寸
                out.append(_f("S011", "warning", f"step{i}/{i + 1}",
                              f"相邻轴段 {i}、{i + 1} 同为 Φ{d:g} 且公差相同，应为一段",
                              f"合并成长 {L + L2:g} 的一段（键槽等特征的 step/offset 相应调整）"))
    return out


def _check_shaft_design(p: ResolvedPart) -> list[Finding]:
    """轴类结构审查（审图经验，CAD 无关）：
    S006 轴承定位轴肩过低；S007 横孔开在配合面上；S008 磨削配合面靠轴肩无越程槽/圆角；
    S009 螺纹车到轴肩无退刀槽；S010 键槽段无配合公差。"""
    import re
    out: list[Finding] = []
    steps = p.shaft_steps
    tols = p.shaft_tolerances or [None] * len(steps)
    n = len(steps)

    def grade(t):
        m = re.fullmatch(r"([a-z]{1,2})(\d{1,2})", (t or "").strip())
        return (m.group(1), int(m.group(2))) if m else None
    keyed = {f["step"] for f in p.shaft_features if f["kind"] == "keyway"}
    grooves = [f for f in p.shaft_features if f["kind"] == "groove"]
    fillet = bool(p.shoulder_fillets)

    def groove_at(i, z):  # 第 i 段在 z（轴肩处）有紧靠的环槽
        return any(g["step"] == i and min(abs(g["z0"] - z), abs(g["z1"] - z)) < 1e-6 for g in grooves)
    for i, (L, d) in enumerate(steps):
        g = grade(tols[i])
        z0, z1 = p.step_z(i)
        for j, zs in ((i - 1, z0), (i + 1, z1)):  # 相邻较大段的轴肩
            if not 0 <= j < n or steps[j][1] <= d:
                continue
            h = (steps[j][1] - d) / 2
            if g and g[0] in ("js", "k", "m", "n") and g[1] <= 6 and i not in keyed and h < max(0.07 * d, 2.0):
                out.append(_f("S006", "warning", f"step{i}",
                              f"轴承位 Φ{d:g}{tols[i]} 的定位轴肩高 {h:g} mm 偏低（经验 ≥ max(0.07d, 2) = {max(0.07 * d, 2.0):.1f}）",
                              f"把第 {j} 段直径加大到 ≥ Φ{d + 2 * max(0.07 * d, 2.0):.0f}，或按轴承样本的安装尺寸 da 核对"))
            if g and g[1] <= 6 and not groove_at(i, zs) and not fillet:
                out.append(_f("S008", "info", f"step{i}",
                              f"Φ{d:g}{tols[i]} 需磨削，靠第 {j} 段轴肩处无砂轮越程槽也无轴肩圆角",
                              "加 {\"feature\": \"groove\", \"type\": \"grinding\", ...}（缺省靠轴肩）或 base.shoulder_fillet"))
        if i in keyed and not g:
            out.append(_f("S010", "warning", f"step{i}", f"键槽段 Φ{d:g} 未注配合公差（装轮毂/联轴器需要）",
                          "按配合选 k6/m6/n6（过渡）或 h7/js6"))
    for h in p.cross_holes:
        g = grade(tols[h["step"]])
        if g and g[1] <= 7 and not h.get("at_assembly"):
            out.append(_f("S007", "warning", h["name"],
                          f"横孔开在配合面 Φ{steps[h['step']][1]:g}{tols[h['step']]} 上：削弱配合、孔口毛刺划伤配合件",
                          "移到非配合段，或确认是装配后配钻的销孔（技术要求注明）"))
    for f in p.shaft_features:
        if f["kind"] != "thread":
            continue
        i = f["step"]
        z0, z1 = p.step_z(i)
        for j, zs in ((i - 1, z0), (i + 1, z1)):  # 螺纹任一端落在通向较大段的轴肩上
            if 0 <= j < n and steps[j][1] > steps[i][1] and min(abs(f["z0"] - zs), abs(f["z1"] - zs)) < 1e-6 \
                    and not groove_at(i, zs):
                out.append(_f("S009", "warning", f["name"], f"螺纹 {f['callout']} 车到轴肩，没有螺纹退刀槽",
                              "缩短螺纹留出收尾，或在轴肩处加退刀槽（undercut）"))
    return out


def summarize(findings: list[Finding]) -> dict[str, Any]:
    errs = sum(1 for f in findings if f["severity"] == "error")
    warns = sum(1 for f in findings if f["severity"] == "warning")
    return {"passed": errs == 0, "errors": errs, "warnings": warns, "findings": findings}
