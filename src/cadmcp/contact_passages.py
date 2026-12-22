"""Join actual open bore paths at a contact plane and trial their geometry on a panel."""
import math
from itertools import combinations

from .ir import DrawingSpec, PartSpec
from .ir.assembly_resolve import apply
from .ir.resolve import resolve_part
from .module_board import _check_board
from .row_registration import EPS, _direction
from .rules import check_part, summarize


def bind_paths(rims, matrix, member, seat):
    """Use edge identity on both parts. A matching mouth alone is not an open path."""
    paths = []
    for rim in rims:
        if len(rim["seat_edges"]) != 1:
            continue
        source = [(a, b) for ends in member["plane_to_plane_bores"] for a, b in (ends, ends[::-1])
                  if a["rim_edges"] == rim["member_edges"]
                  and not a["identified_shoulder"] and not b["identified_shoulder"]]
        targets = [t for t in seat["point_exits"] if t["rim_edges"] == rim["seat_edges"][0]]
        if len(source) != 1 or len(targets) != 1:
            continue
        (mouth, opposite), = source
        target, = targets
        front, contact = [apply(matrix, item["rim_center_mm"]) for item in (opposite, mouth)]
        if (math.dist(contact, target["rim_center_mm"]) > EPS
                or math.dist(_direction(contact, front), target["inward"]) > 1e-8
                or abs(mouth["pilot_diameter_mm"]-target["pilot_diameter_mm"]) > EPS):
            continue
        paths.append(dict(member_start_mm=front, contact_mm=contact, seat=target,
                          member_length_mm=math.dist(front, contact), member_edges=mouth["rim_edges"],
                          empty_path_length_mm=math.dist(front, target["exit_center_mm"]),
                          seal_verified=False, pin_verified=False))
    return paths


def _centers(out, spec, thickness):
    panel = out["panel"]
    basis, pitch = out["local_to_contact"], panel["station_pitch_mm"]
    first = None
    for i, row in enumerate(out["matches"]):
        if len(row["omitted_rims"]) != 2 or len(row["open_paths"]) != 2:
            return
        points = []
        for path in row["open_paths"]:
            target = path["seat"]
            x, y, z = apply(basis, path["contact_mm"])
            if (abs(z) > EPS or abs(target["axial_depth_mm"]-thickness) > EPS
                    or abs(target["pilot_diameter_mm"]-spec.diameter_mm) > EPS
                    or abs(target["straight_depth_mm"]-spec.straight_depth_mm) > EPS
                    or abs(target["included_angle_deg"]-spec.included_angle_deg) > 1e-6
                    or math.dist(apply(basis, target["exit_center_mm"]), (x, y, -thickness)) > EPS):
                return
            points.append((x-i*pitch, y))
        if first is None:
            first = sorted(points, key=lambda p: (round(p[0], 6), p[1]))
        elif any(sum(math.dist(a, b) <= EPS for b in points) != 1 for a in first):
            return
    n = panel["stations"]
    return [[round(x+(k-(n-1)/2)*pitch, 6), round(y, 6)] for k in range(n) for x, y in first]


def extend_panel(out, spec, stock, built):
    panel = out["panel"]
    lo, hi = spec.diameter_deviations_mm
    if not all(math.isfinite(v) for v in (lo, hi)) or lo > hi or spec.diameter_mm+lo <= 0:
        raise ValueError("invalid trial diameter deviations")
    centers = _centers(out, spec, stock.thickness_mm)
    if not centers:
        panel["issues"].append("unconfirmed_point_exit_pair")
        return
    diameter = spec.diameter_mm
    radius = max(diameter, diameter+hi)/2
    length, width, depth = panel["length_mm"], panel["width_mm"], spec.straight_depth_mm
    web = min(min(length/2-abs(x), width/2-abs(y))-radius for x, y in centers)
    web = min(web, min(math.dist(a, b)-2*radius for a, b in combinations(centers, 2)),
              min(math.dist(a, b)-radius-panel["bore_mm"]/2 for a in centers for b in panel["centers_mm"]))
    if web < stock.min_web_mm:
        panel["issues"].append("passage_web")
        return
    angle = spec.included_angle_deg
    exit_diameter = diameter-2*(stock.thickness_mm-depth)*math.tan(math.radians(angle/2))
    if not 0 < exit_diameter < diameter:
        panel["issues"].append("point_exit_geometry")
        return
    job = panel["job"]
    feature = dict(feature="hole", type="simple", face="top", name="Passages", size=diameter,
                   positions=centers, diameter_tolerance=dict(lower=lo, upper=hi), depth=depth,
                   drill_point_angle=angle, drill_point_breakthrough=True)
    part = PartSpec.model_validate(dict(job["part"], features=[*job["part"]["features"], feature]))
    resolved = resolve_part(part)
    panel["checks"] = summarize(check_part(resolved))
    if not panel["checks"]["passed"]:
        panel["issues"].append("passage_part_rules")
        return
    panel["web_mm"] = min(web, panel["web_mm"])
    panel["passages"] = dict(basis=spec.basis, centers_mm=centers, diameter_mm=diameter,
                             included_angle_deg=angle, straight_depth_mm=depth, exit_diameter_mm=exit_diameter,
                             seal_verified=False, pin_verified=False)
    job["part"] = part.model_dump(mode="json")
    job["drawing"]["notes"].append(f"Φ{diameter:g}孔深为直段深，钻尖{angle:g}°穿出背面。")
    if not _sheet(panel, resolved, len(centers)+len(panel["centers_mm"])):
        return
    if built is not None:
        panel["export_check"] = _check_board(built, length, width, stock.thickness_mm,
                                              panel["bore_mm"], panel["centers_mm"], passages=panel["passages"])
        if not panel["export_check"]["matched"]:
            panel["issues"].append("export_mismatch")


def thread_panel(out, thread, stock):
    """Apply an explicit through-thread hypothesis only to the mounting grids."""
    from .standards import tapped_size

    panel = out["panel"]
    major, pilot, size = tapped_size(thread.size)
    if (abs(pilot-panel["bore_mm"]) > EPS or not out.get("mounting_sites")
            or any(abs(site["drill_diameter_mm"]-pilot) > EPS
                   or site["clearance_diameter_mm"] <= major+EPS for site in out["mounting_sites"])):
        panel["issues"].append("thread_interface_mismatch")
        return
    centers = panel["centers_mm"]
    web = min(stock.margin_mm-major/2, min(math.dist(a, b)-major for a, b in combinations(centers, 2)))
    job = panel["job"]
    part = PartSpec.model_validate(job["part"])
    part.parameters.pop("Bore")
    for group in part.features:
        if group.name == "Passages":
            radius = (group.size+max(0., group.diameter_tolerance.upper))/2
            web = min(web, min(math.dist(a, b)-major/2-radius for a in centers for b in group.positions))
        else:
            group.type, group.size = "tapped", size
    if web < stock.min_web_mm:
        panel["issues"].append("thread_web")
        return
    resolved = resolve_part(PartSpec.model_validate(part.model_dump()))
    panel["checks"] = summarize(check_part(resolved))
    if not panel["checks"]["passed"]:
        panel["issues"].append("thread_part_rules")
        return
    panel["web_mm"] = min(web, panel["web_mm"])
    panel["thread"] = dict(basis=thread.basis, size=size, count=len(centers), major_mm=major,
                           pilot_mm=pilot, verified_by_step=False, production_release=False)
    job["part"] = part.model_dump(mode="json")
    _sheet(panel, resolved, len(centers)+len(panel.get("passages", {}).get("centers_mm", [])))


def _sheet(panel, resolved, expected):
    from .detailing import check_drawing, plan_part_drawing

    job = panel["job"]
    panel["sheet_checks"] = []
    for size in ("A3", "A2", "A1", "A0"):
        sheet = DrawingSpec(**dict(job["drawing"], sheet=size, part_left_reserve_mm=25))
        drawing = plan_part_drawing(sheet, resolved)
        blockers = [f["rule"] for f in check_drawing(drawing) if f["severity"] == "error" or f["rule"] == "D018"]
        if len(drawing.hole_table) != expected:
            blockers.append("incomplete_table")
        panel["sheet_checks"].append(dict(sheet=size, blockers=blockers))
        if not blockers:
            job["drawing"]["sheet"] = size
            return True
    panel["issues"].append("contact_drawing_layout")
    return False
