"""Offline checks of compiled SW instructions for generated STEP plate drafts."""
from collections import Counter, defaultdict
import math
import re

from ...detailing import HOLE_FACE_VIEWS, VIEW_AXES, plan_part_drawing, vc, vrange
from ...errors import CadError
from ...ir import DrawingSpec, PartSpec
from ...ir.resolve import resolve_part
from ...render_svg import render
from .compile import compile_drawing, compile_part
from .table_process_notes import size_text


def _hole_text(text, hole, count, view):
    if hole.cbore and ("背面" in text) != (view == HOLE_FACE_VIEWS[hole.face][-1]):
        return False
    text = text.removesuffix("（背面）")
    text = text.replace("<HOLE-SPOT>", "柱形沉孔").replace("<HOLE-DEPTH>", "深")
    text = re.sub(r"\s+", "", text).replace("，背面沉孔", "柱形沉孔")
    prefix = f"{count}×" if count > 1 else ""
    if hole.type == "tapped":
        return (hole.through and abs(hole.thread_depth-hole.depth) <= 1e-6
                and text == f"{prefix}{hole.size_label}-6H通"+("均布" if hole.circular and count > 1 else ""))
    expected = prefix+f"Φ{hole.drill:g}通"
    if hole.cbore:
        diameter, depth = hole.cbore
        expected += f"柱形沉孔Φ{diameter:g}深{depth:g}"
    if hole.circular and count > 1:
        expected += "均布"
    return text == expected


def _pitch_note(hole, refs, view, ops):
    if len(refs) != 1 or refs[0].op != "leader_note" or view != "top":
        return False
    args = refs[0].args
    c = hole.circular
    pt = args.get("at_model") or ()
    anchor = args.get("anchor") or ()
    match = re.fullmatch(r"Φ([0-9.]+) 分布圆 首孔[+]X逆时针([0-9.]+)°", args.get("text", ""))
    if (not match or args["view"] != view or len(pt) != 2 or len(anchor) != 2
            or not all(map(math.isfinite, (*pt, *anchor)))):
        return False
    center = c["center_u"], c["center_v"]
    rim = args.get("exit_rim") or {}
    exports = [op.args for op in ops if op.op == "export" and op.args.get("format") == "pdf"]
    if len(exports) != 1 or not exports[0].get("required") or not exports[0].get("reopen_saved"):
        return False
    checks = [item for item in exports[0].get("reverse_counterbores", []) if item["ref"] == hole.name+".pcd"]
    if checks != [dict(ref=hole.name+".pcd", role=view, text=args["text"], rim=rim)]:
        return False
    diameter = hole.cbore[0] if hole.cbore and hole.face == "top" else hole.drill
    hits = [i for i in hole.instances if abs(math.dist(pt, i.uv)-diameter/2) <= 1e-6]
    if len(hits) != 1:
        return False
    site, = hits
    depth = hole.depth if hole.face == "bottom" else 0.
    return (abs(float(match[1])-c["pcd"]) <= 1e-6
            and abs(float(match[2])-c["start_angle"]) <= 1e-8
            and abs(math.dist(pt, center)-c["pcd"]/2) <= 1e-6
            and rim.get("instance") == site.index and rim.get("diameter_mm") == diameter
            and rim.get("axis") == list(site.normal)
            and rim.get("center_mm") == [x-depth*n for x, n in zip(site.xyz, site.normal)])


def _coverage(part, plan, ops):
    direct = defaultdict(list)
    tags, rows = Counter(), defaultdict(list)
    views = {v.type for v in plan.views}
    issues = []
    if plan.missing_views or plan.section_skipped:
        issues.append("missing_view_or_section")
    for op in ops:
        args = op.args
        if op.op in ("leader_note", "through_hole_diameter"):
            direct[args["ref"]].append(op)
        elif op.op == "hole_tags":
            tags.update(tag["text"] for tag in args["tags"] if not tag["origin"])
        elif op.op == "hole_table":
            for tag, x, y, text in args["rows"]:
                rows[tag].append((x, y, text))
    table = plan.hole_table or []
    if (len({r["tag"] for r in table}) != len(table) or tags != Counter(r["tag"] for r in table)
            or set(rows) != set(tags) or any(len(row) != 1 for row in rows.values())):
        issues.append("unmatched_hole_tags")
    table_view = plan.hole_table_view
    groups = []
    for hole in part.holes:
        count = len(hole.instances)
        refs = direct[hole.name]
        cells = [r for r in table if r["group"] == hole.name]
        valid = False
        method = "unresolved"
        if cells and not refs and table_view in HOLE_FACE_VIEWS[hole.face] and table_view in views:
            method = "hole_table"
            valid = sorted(r["index"] for r in cells) == list(range(1, count+1))
            coords = {inst.index+1: tuple(round(vc(inst.xyz, axis)-vrange(part.bbox, axis)[0], 2)
                                            for axis in VIEW_AXES[table_view]) for inst in hole.instances}
            for row in cells:
                valid &= coords.get(row["index"]) == (row["x"], row["y"])
                tag = row["tag"]
                expected = (f"{row['x']:g}", f"{row['y']:g}", size_text(row["size"]))
                valid &= (tags[tag] == 1 and rows[tag] == [expected] and _hole_text(expected[2], hole, 1, table_view))
        elif len(refs) == 1 and not cells:
            op, = refs
            method, args = op.op, op.args
            anchor = args.get("anchor") or ()
            valid = (args["view"] in views and args["view"] in HOLE_FACE_VIEWS[hole.face]
                     and len(anchor) == 2 and all(map(math.isfinite, anchor)))
            if method == "through_hole_diameter":
                valid &= (hole.plain_through_hole and abs(args["diameter"]-hole.drill) <= 1e-6
                          and args["prefix"] == (f"{count}×" if count > 1 else ""))
            else:
                valid &= _hole_text(args["text"], hole, count, args["view"])
        if hole.circular and part.bosses and part.profile.shape == "circle":
            if method == "through_hole_diameter":
                valid &= refs[0].args.get("suffix") == " 通 均布"
            pitch = direct[hole.name+".pcd"]
            if len(refs) != 1 or not _pitch_note(hole, pitch, refs[0].args["view"], ops):
                issues.append("pitch_circle:"+hole.name)
                valid = False
        if not valid:
            issues.append("hole_callout:"+hole.name)
        groups.append(dict(group=hole.name, instances=count, method=method, matched=valid))
    if {r["group"] for r in table} - {h.name for h in part.holes}:
        issues.append("unknown_hole_group")
    return groups, issues


def check_plate_drawing(draft):
    """Compile without opening SolidWorks. A match says nothing about the saved PDF."""
    result = dict(status="hold", native_verified=False, production_release=False, groups=[], issues=[])
    try:
        spec = PartSpec.model_validate(draft["part"])
        part = resolve_part(spec)
        part_ops = compile_part(spec, part)
        plan = plan_part_drawing(DrawingSpec.model_validate(draft["drawing"]), part)
        ops = compile_drawing(plan, part.name+".SLDPRT")
        groups, issues = _coverage(part, plan, ops)
        for h in part.holes:
            if h.type != "tapped":
                continue
            threads = [op.args for op in part_ops if op.op == "cosmetic_thread" and op.args["feature"] == h.name]
            points = [[i.xyz[0]+h.drill/2, i.xyz[1], i.xyz[2]] for i in h.instances]
            if (h.face not in ("top", "bottom") or len(threads) != 1 or threads[0]["size"] != h.size_label
                    or threads[0]["diameter"] != h.nominal
                    or threads[0]["depth"] != h.thread_depth or threads[0]["edge_pts"] != points):
                issues.append("cosmetic_thread:"+h.name)
        _, metrics = render(plan, part)
        flags = ("collisions", "crossings", "dash_crossings", "frame_clashes", "outside")
        result["layout"] = {key: len(metrics[key]) for key in flags}
        issues.extend("layout:"+key for key in flags if metrics[key])
    except (CadError, ValueError, ArithmeticError) as exc:
        result["issues"].append(f"compile_failed: {exc}")
        return result
    result.update(status="hold" if issues else "compiled", groups=groups, issues=issues,
                  sheet=plan.sheet, views=[v.type for v in plan.views])
    return result
