"""Screen perimeter changes in the original part frame, with every hole fixed."""
from copy import deepcopy
import math

from .errors import CadError
from .ir import PartSpec
from .ir.profile_clearance import plate_clearances
from .ir.resolve import resolve_part
from .rules import check_part, hole_edge_screen_mm

_EPS = 1e-6


def edge_rows(part, allowance_mm=0.):
    rows = {r["target"]: r for r in plate_clearances(part)}
    for h in part.holes:
        for inst in h.instances:
            row = rows.get(f"{h.name}[{inst.index}]")
            if row is None:
                return []
            radius = h.capsule(inst)[2]
            center = row["wall_mm"] + radius
            envelope = max(radius, h.nominal/2) if h.type == "tapped" else radius
            screen = hole_edge_screen_mm(h.nominal)
            row.update(thread=h.size_label if h.type == "tapped" else None, center_distance_mm=center,
                       pilot_wall_mm=center-h.drill/2, envelope_radius_mm=envelope,
                       envelope_wall_mm=center-envelope, screen_mm=screen,
                       reserve_mm=center-envelope-screen-allowance_mm,
                       shortfall_mm=max(0., screen+allowance_mm+envelope-center))
    return list(rows.values())


def _corners(p):
    # Retain the original corner cuts. Only straight rectangle sides move.
    b = p.bbox
    if (p.finishes or p.profile.shape not in ("rect", "polygon")
            or p.profile.data.get("corner_radius") or p.pockets or p.bosses):
        return None
    pts = p.profile.outline
    x, y = b.xmin, b.ymin
    u, v = b.xmax, b.ymax
    if len(pts) == 4:
        expected = [(x, y), (u, y), (u, v), (x, v)]
        c = 0.
    elif len(pts) == 8:
        c = min(a-x for a, _ in pts if a > x)
        if not 0 < 2*c < min(u-x, v-y):
            return None
        expected = [(x, y+c), (x+c, y), (u-c, y), (u, y+c),
                    (u, v-c), (u-c, v), (x+c, v), (x, v-c)]
    else:
        return None
    if any(math.dist(a, b) > _EPS for a, b in zip(sorted(pts), sorted(expected))):
        return None
    return c


def _growth(p, rows, allowance_mm):
    b = p.bbox
    offsets = [0., 0., 0., 0.]
    for row in rows:
        x, y = row["center_uv_mm"]
        radius = row["screen_mm"] + row["envelope_radius_mm"] + allowance_mm
        for i, gap in enumerate((x-b.xmin, b.xmax-x, y-b.ymin, b.ymax-y)):
            offsets[i] = max(offsets[i], radius-gap)
    return offsets


def _signature(p):
    return [(h.name, h.face, h.type, h.drill, h.nominal, h.cbore, h.depth, h.thread_depth,
             [i.xyz for i in h.instances]) for h in p.holes]


def _option(trial, p, rows, scope, changes, corner, allowance_mm):
    option = dict(scope=scope, status="hold", production_release=False, assembly_verified=False,
                  extension_mm=dict(zip(("xmin", "xmax", "ymin", "ymax"), changes)))
    if max(changes) <= _EPS:
        return dict(option, reason="corner_controls")
    part, drawing = deepcopy(trial["part"]), deepcopy(trial["drawing"])
    profile = part["base"]["profile"]
    if profile["shape"] == "polygon" and any(isinstance(a, str) for point in profile["points"] for a in point):
        return dict(option, reason="constrained_outline")
    if profile["shape"] == "rect" and any(isinstance(a, str) for a in
            [profile["width"], profile["height"], *profile.get("center", [])]):
        return dict(option, reason="constrained_outline")
    params = part["parameters"]
    names = ["ExtendLeft", "ExtendRight", "ExtendBottom", "ExtendTop"]
    if any(key in params for key in names):
        return dict(option, reason="parameter_conflict")
    params.update(zip(names, changes))
    b = p.bbox
    points = []
    for x, y in p.profile.outline:
        sx = "-ExtendLeft" if x <= b.xmin+corner+_EPS else "+ExtendRight"
        sy = "-ExtendBottom" if y <= b.ymin+corner+_EPS else "+ExtendTop"
        points.append([f"{x}{sx}", f"{y}{sy}"])
    part["base"]["profile"] = dict(shape="polygon", points=points)
    part["name"] += "_TapEdge" if scope == "tapped" else "_AllEdges"
    part["part_no"] = drawing["model"] = part["name"]
    part["title"] = "外形加宽试算件"
    props = part["properties"]
    props["CADMCP_REVIEW"] = "hold"
    props["CADMCP_EDGE_TRIAL"] = scope
    note = "外形已改，孔位固定，须复核安装空间、载荷及公差，禁止投产。"
    notes = drawing["notes"]
    index = next((i for i, line in enumerate(notes) if "孔边距预筛报警" in line), min(len(notes), 7))
    notes[index:index+1] = [note]
    props[f"CADMCP_NOTE_{index}"] = note
    try:
        q = resolve_part(PartSpec.model_validate(part))
        after = edge_rows(q, allowance_mm)
        findings = check_part(q)
    except (CadError, ValueError, ArithmeticError) as exc:
        return dict(option, reason="invalid_candidate", detail=str(exc))
    if _signature(p) != _signature(q) or len(after) != len(rows):
        return dict(option, reason="changed_holes")
    expected = ((b.xmax-b.xmin+sum(changes[:2]))*(b.ymax-b.ymin+sum(changes[2:]))
                -(b.xmax-b.xmin)*(b.ymax-b.ymin))*p.thickness
    if not math.isclose(q.volume_mm3-p.volume_mm3, expected, abs_tol=_EPS):
        return dict(option, reason="volume_mismatch")
    remaining = [r["target"] for r in after if r["shortfall_mm"] > _EPS]
    option.update(remaining=remaining, findings=findings, rows=after, added_volume_mm3=expected,
                  added_mass_kg=q.mass_kg-p.mass_kg if q.mass_kg is not None and p.mass_kg is not None else None)
    if any(r["shortfall_mm"] > _EPS and (scope == "all" or r["thread"]) for r in after):
        return dict(option, reason="corner_controls")
    if any(f["severity"] == "error" for f in findings):
        return dict(option, reason="design_rule_error")
    if remaining:
        notes[index] = props[f"CADMCP_NOTE_{index}"] = "外形已改，仍有孔边距待核，须复核安装空间及载荷，禁止投产。"
    return dict(option, part=part, drawing=drawing, fixed_holes=True,
                size_mm=[q.bbox.xmax-q.bbox.xmin, q.bbox.ymax-q.bbox.ymin, q.thickness])


def edge_options(trial, allowance_mm=0.):
    if isinstance(allowance_mm, bool) or not math.isfinite(allowance_mm) or allowance_mm < 0:
        raise ValueError("expected a finite non-negative edge allowance in mm")
    p = resolve_part(PartSpec.model_validate(trial["part"]))
    rows = edge_rows(p, allowance_mm)
    result = dict(rows=rows, options=[], status="hold", production_release=False,
                  tolerance_verified=False, strength_verified=False, selected=None,
                  allowance_mm=allowance_mm,
                  original_size_mm=[p.bbox.xmax-p.bbox.xmin, p.bbox.ymax-p.bbox.ymin, p.thickness])
    if allowance_mm > max(result["original_size_mm"]):
        return dict(result, reason="allowance_exceeds_part_span")
    if not rows or any(h.slot or not h.through for h in p.holes):
        return dict(result, reason="unsupported_holes")
    corner = _corners(p)
    if corner is None:
        return dict(result, reason="unsupported_outline")
    seen = set()
    for scope in ("all", "tapped"):
        targets = [r for r in rows if r["shortfall_mm"] > _EPS and (scope == "all" or r["thread"])]
        if not targets:
            continue
        changes = _growth(p, targets, allowance_mm)
        if tuple(changes) in seen:
            continue
        seen.add(tuple(changes))
        result["options"].append(_option(trial, p, rows, scope, changes, corner, allowance_mm))
    return result
