"""板类特征：长槽、型腔、托盘、通道等的标注几何。"""
from __future__ import annotations

import math

from ..errors import CadError, SPEC_INVALID
from ..expr import evaluate
from ..ir.drawing import DrawingSpec
from ..ir.resolve import face_point, polygon_fillet_geometry, ResolvedPart, sheet_metal_open_section
from .base import Dim, DrawingPlan, HOLE_FACE_VIEWS, _project, vc, VIEW_AXES, _view_box, vrange
from .geometry import _uv_sheet


def _tray_end_hole_section(p: ResolvedPart):
    tray = p.tray
    sine, _, cosine = tray.hole_normal
    tangent = (-cosine, 0., sine)
    center = tuple(value - p.thickness * normal / 2
                   for value, normal in zip(tray.hole_centers[0], tray.hole_normal, strict=True))
    silhouettes = [tuple(v + sign * tray.hole_diameter / 2 * t for v, t in zip(center, tangent, strict=True))
                   for sign in (-1., 1.)]
    return center, silhouettes


def _tray_formed_dimensions(plan: DrawingPlan, p: ResolvedPart) -> None:
    tray = p.tray
    views = {v.type: v for v in plan.views}
    if "flat_pattern" in views:
        return
    x0, x1, y0, y1 = p.profile.bbox2d
    t = p.thickness
    radius = tray.bends[0]["radius"]
    angle = math.radians(tray.side_angle)
    side_setback = radius * math.tan(angle / 2)
    near = tray.fillets[1][1]
    far = tray.fillets[0][1]
    sin_end, _, cos_end = tray.hole_normal
    end_length = tray.bends[0]["length"]
    x_start = x0 + tray.end_bend_setback

    def add(view, ref, axis, value, points, orient, *, setback=13, above=7, **extra):
        v = views[view]
        ha, va = VIEW_AXES[view]
        sheet = [_uv_sheet(v, p.bbox, (vc(q, ha), vc(q, va))) for q in points]
        x, y = [sum(coords) / 2 for coords in zip(*sheet, strict=True)]
        cx, cy = v.origin_on_sheet
        w, h = v.size_mm
        if orient == "aligned":
            a, b = sheet
            span = math.dist(a, b)
            nx, ny = (b[1] - a[1]) / span, (a[0] - b[0]) / span
            clearance = max(0., x - plan.frame_left_mm - 6.)
            offset = min(setback, clearance / -nx) if nx < 0 else setback
            position = (x + offset * nx, y + offset * ny)
        else:
            position = (x, cy + h / 2 + above) if orient == "h" else (cx + w / 2 + 10, y - 5)
        plan.dims.append(Dim(view, "linear", axis, value, f"{round(value, 2):g}", ref,
                             extra={"model_edge_points": points, "sheet_pts": sheet,
                                    "sheet_pos": position, "orient": orient, **extra}))

    middle = (x_start + x1) / 2
    side_leg = math.dist(tray.side_profiles[0][0], tray.side_profiles[0][3])
    end_mid = (tray.end_bend_setback + end_length - near) / 2
    tip = (x0 - end_length * cos_end - t / 2 * sin_end, y0 + near,
           t + end_length * sin_end - t / 2 * cos_end)
    if "front" in views:
        add("front", "tray_plate_thickness", "z", t,
            [(middle, y0 + side_setback, z) for z in (0., t)], "v")
        d = (side_setback + side_leg - max(near, far)) / 2
        y = y0 - d * math.cos(angle) - t * math.sin(angle)
        z = t + d * math.sin(angle) - t * math.cos(angle)
        add("front", "tray_bottom_length", "x", x1 - x_start, [(x, y, z) for x in (x_start, x1)], "h")
        end_extension = t * math.tan(math.radians(tray.bends[0]["angle"]) / 2)
        sharp = (x0 - end_extension, y0, 0.)
        wall = (x0 - end_mid * cos_end - t * sin_end, y0, t + end_mid * sin_end - t * cos_end)
        base = (middle, y0 + side_setback, 0.)
        add("front", "tray_end_flange_length", None, end_length + end_extension, [tip, sharp], "aligned",
            setback=24, sharp_edges=[wall, base])
        positions = tray.hole_positions
        if positions and all(abs(distance - positions[0][1]) < 1e-6 for _, distance in positions):
            center, silhouettes = _tray_end_hole_section(p)
            add("front", "tray_end_hole_setback", None, end_length - positions[0][1], [tip, center], "aligned",
                silhouettes=silhouettes)
    if "left" in views:
        x = x0 - end_mid * cos_end - t * sin_end
        z = t + end_mid * sin_end - t * cos_end
        add("left", "tray_base_width", "-y", y1 - y0, [(x, y, z) for y in (y1, y0)], "h")
        sin_side, cos_side = math.sin(angle), math.cos(angle)
        side_mid = (side_setback + side_leg - near) / 2
        sharp = (x_start, y1 + t * math.tan(angle / 2), 0.)
        wall = (x_start + tray.edge_break[0], y1 + side_mid * cos_side + t * sin_side,
                t + side_mid * sin_side - t * cos_side)
        base = (x_start, (y0 + y1) / 2, 0.)
        lip = (x_start + near, y1 + side_leg * cos_side + t / 2 * sin_side,
               t + side_leg * sin_side - t / 2 * cos_side)
        add("left", "tray_side_flange_length", None, tray.side_length, [lip, sharp], "aligned", sharp_edges=[wall, base])
        # SolidWorks adds projected witnesses for the hole pitch. Create the
        # flange's virtual sharp before adding those witnesses.
        if _tray_has_single_hole_pitch(tray):
            outer = [tuple(value - t * n for value, n in zip(center, tray.hole_normal, strict=True))
                     for center in tray.hole_centers]
            pitch = abs(tray.hole_centers[1][1] - tray.hole_centers[0][1])
            add("left", "tray_end_pitch", "-y", pitch, outer, "h", above=2,
                circle_radius=tray.hole_diameter / 2, inner_centers=tray.hole_centers)


def _tray_has_single_hole_pitch(tray) -> bool:
    return len(tray.hole_positions) == 2 and math.isclose(
        tray.hole_positions[0][1], tray.hole_positions[1][1], abs_tol=1e-6)


def _tray_hole_dimensions(p: ResolvedPart, views, hole_callouts: bool) -> list[Dim]:
    tray = p.tray
    centers = tray.hole_centers
    if not centers:
        return []
    dims = []
    flat = "flat_pattern" in views
    if hole_callouts and (flat or "front" in views):
        diameter = tray.hole_diameter
        extra = {"tray_holes": True, "count": len(centers)}
        if flat:
            extra["center"] = tray.flat_hole_centers[0]
        else:
            extra["silhouettes"] = _tray_end_hole_section(p)[1]
        dims.append(Dim("flat_pattern" if flat else "front", "diameter", None, diameter,
                        f"{len(centers)}×Φ{diameter:g} 通", "tray_end_diameter", extra=extra))
    if flat and _tray_has_single_hole_pitch(tray):
        pitch = abs(centers[1][1] - centers[0][1])
        dims.append(Dim("flat_pattern", "linear", "v", pitch, f"{pitch:g}", "tray_end_pitch",
                        extra={"tray_holes": True, "centers": tray.flat_hole_centers, "radius": tray.hole_diameter / 2}))
    return dims


def _plan_face_notes(plan: DrawingPlan, spec: DrawingSpec, p: ResolvedPart) -> DrawingPlan:
    views = {view.type: view for view in plan.views}
    for index, note in enumerate(spec.face_notes, 1):
        if note.view not in views or views[note.view].breaks or any(s.view == note.view for s in plan.sections):
            raise CadError(SPEC_INVALID, f"face note {index} requires an uncut {note.view} model view")
        point = [evaluate(coordinate, p.parameters) for coordinate in note.point]
        if not all(math.isfinite(value) for value in point):
            raise CadError(SPEC_INVALID, f"face note {index} point must be finite")
        plan.face_notes.append({"ref": f"face_note_{index}", "view": note.view, "point": point, "text": note.text})
    return plan


def _hole_midplane_offset(plan: DrawingPlan, spec: DrawingSpec, part: ResolvedPart) -> None:
    request = spec.hole_midplane_offset
    if request is None:
        return
    ref = f"midplane:{request.hole}"
    view = next((v for v in plan.views if v.type == "top"), None)
    if not view or view.breaks or any(s.view == "top" for s in plan.sections):
        raise CadError(SPEC_INVALID, f"{ref}: expected an uncut top view")
    hole = next((h for h in part.holes if h.name == request.hole), None)
    if (not hole or hole.type != "simple" or hole.face != "top" or hole.slot or hole.at
            or not hole.instances or len({i.xyz[0] for i in hole.instances}) != 1):
        raise CadError(SPEC_INVALID, f"{ref}: expected one column of simple top holes")
    x, y, z = max(i.xyz for i in hole.instances)
    box = part.bbox
    mid = (box.xmin + box.xmax) / 2
    nominal = round(abs(x - mid), 9)
    limit = request.plus_minus_mm
    if limit >= nominal or round(limit, 6) != limit:
        raise CadError(SPEC_INVALID, f"{ref}: invalid midplane distance or symmetric tolerance")
    if (any(abs(i.xyz[0] - x) < 1e-6 for h in part.holes if h is not hole for i in h.instances)
            or abs(z - box.zmax) > 1e-6):
        raise CadError(SPEC_INVALID, f"{ref}: expected an unshared hole column on the upper face")
    # Replace only this column's automatic X location. Keep the Y locations and datum.
    locations = [d for d in plan.dims if d.kind == "ordinate" and d.view == "top" and d.axis == "x"
                 and d.at in [i.uv for i in hole.instances]]
    if len(locations) != 1:
        raise CadError(SPEC_INVALID, f"{ref}: expected one automatic X ordinate for this hole column")
    points = [(x, y), (mid, y)]
    picks = [_project(view, part, (u, v, z)) for u, v in points]
    pos = _project(view, part, ((x + mid) / 2, request.line_y_mm, z))
    if (nominal * view.scale < 22 or not box.ymin < request.line_y_mm < box.ymax
            or any(abs(request.line_y_mm - i.xyz[1]) * view.scale < hole.drill * view.scale / 2 + 4
                   for i in hole.instances)):
        raise CadError(SPEC_INVALID, f"{ref}: insufficient room for the dimension inside the top view")
    plan.dims.remove(locations[0])
    plan.dims.append(Dim("top", "linear", "x", nominal, f"{nominal:g} ±{limit:g}", ref,
                         extra={"sheet_pts": sorted(picks), "sheet_pos": pos, "orient": "h",
                                "projected_edge_points": points, "deviations": (-limit, limit),
                                "midplane": {"center_mm": [x, y, z], "radius_mm": hole.drill / 2,
                                             "sides_mm": [box.xmin, box.xmax],
                                             "mid_y_mm": (box.ymin + box.ymax) / 2}}))


def _edge_distances(plan: DrawingPlan, spec: DrawingSpec, part: ResolvedPart) -> None:
    views = {v.type: v for v in plan.views}
    for distance in spec.edge_distances:
        ref = f"edge:{distance.name}"
        view = views.get(distance.view)
        if (not view or view.breaks or any(section.view == distance.view for section in plan.sections)
                or any(dim.ref == ref for dim in plan.dims)):
            raise CadError(SPEC_INVALID, f"{ref}: expected a unique name and an uncut {distance.view} view")
        front = distance.view == "front"
        horizontal = distance.side in ("above", "below")
        axis = "x" if horizontal else "z" if front else "y"
        bounds = part.bbox
        points = []
        for u, v in distance.points:
            x, h = evaluate(u, part.parameters), evaluate(v, part.parameters)
            lo, hi = (bounds.zmin, bounds.zmax) if front else (bounds.ymin, bounds.ymax)
            if not (bounds.xmin <= x <= bounds.xmax and lo <= h <= hi):
                raise CadError(SPEC_INVALID, f"{ref}: projected edge point outside the part bounds")
            points.append((x, h))
        i = 0 if horizontal else 1
        points.sort(key=lambda point: point[i])
        nominal = round(points[1][i] - points[0][i], 9)
        limit = distance.plus_minus_mm
        if limit >= nominal or round(limit, 6) != limit:
            raise CadError(SPEC_INVALID, f"{ref}: symmetric tolerance must be smaller than the distance, up to six decimal places")
        picks = [_project(view, part, (x, 0, h) if front else (x, h, 0)) for x, h in points]
        x0, y0, x1, y1 = _view_box(view)
        offset = distance.offset_mm
        mid = sum(pt[i] for pt in picks) / 2
        # A short span cannot accommodate both arrows and the ± text.
        # Place the text beyond the witness lines, allowing for the frame.
        start, end = sorted(pt[i] for pt in picks)
        if end - start < 18:
            lower = plan.frame_left_mm if horizontal else 5
            upper = plan.sheet_size[i] - 5
            options = (start - 13, end + 13) if horizontal else (end + 13, start - 13)
            mid = next((v for v in options if lower + 9 < v < upper - 9), None)
            if mid is None:
                raise CadError(SPEC_INVALID, f"{ref}: insufficient space for external dimension text")
        if horizontal:
            pos = (mid, y1 + offset if distance.side == "above" else y0 - offset)
        else:
            pos = (x0 - offset if distance.side == "left" else x1 + offset, mid)
        if not (plan.frame_left_mm < pos[0] < plan.sheet_size[0] - 5 and 5 < pos[1] < plan.sheet_size[1] - 5):
            raise CadError(SPEC_INVALID, f"{ref}: dimension outside drawing frame")
        # An explicit distance from the stock minimum to an open groove end
        # replaces its automatic corner ordinate on the opposite projection.
        if horizontal and not front and points[0][0] == bounds.xmin:
            for pocket in part.pockets:
                if pocket.get("end_groove_axis") != "x" or pocket["face"] != view.type:
                    continue
                left, right, low, high = pocket["profile"].bbox2d
                if right == bounds.xmax and points[1][0] == left and low < points[1][1] < high:
                    plan.dims[:] = [d for d in plan.dims if not (
                        d.kind == "ordinate" and d.view == "top" and d.axis == "x"
                        and d.at in ((left, low), (left, high)) and abs(d.value - nominal) < 1e-7)]
        plan.dims.append(Dim(view.type, "linear", axis, nominal, f"{nominal:g} ±{limit:g}", ref,
                             extra={"sheet_pts": sorted(picks, key=lambda pt: pt[i]), "sheet_pos": pos,
                                    "orient": "h" if horizontal else "v", "projected_edge_points": points,
                                    "deviations": (-limit, limit)}))


def _centered_slot_grid(spec: DrawingSpec, part: ResolvedPart, views: set[str]) -> dict:
    if spec.centered_slot_grid is None:
        return {}
    hole = next((hole for hole in part.holes if hole.name == spec.centered_slot_grid), None)
    if (spec.dimensions != "auto" or part.base_type != "extrude" or not part.profile or part.profile.shape != "rect"
            or hole is None or not hole.slot or not hole.through or hole.face not in {"top", "bottom"} or hole.face not in views):
        raise CadError(SPEC_INVALID, "centered_slot_grid requires a through-slot group on the visible broad face of a rectangular plate")
    centers = sorted(tuple(round(value, 6) for value in inst.xyz) for inst in hole.instances)
    xs, ys, zs = ({point[i] for point in centers} for i in range(3))
    left, right, bottom, top = part.profile.bbox2d
    if (len(centers) != 4 or len(set(centers)) != 4 or (len(xs), len(ys), len(zs)) != (2, 2, 1)
            or not math.isclose(sum(xs), left + right, rel_tol=0, abs_tol=1e-5)
            or not math.isclose(sum(ys), bottom + top, rel_tol=0, abs_tol=1e-5)):
        raise CadError(SPEC_INVALID, "centered_slot_grid requires a rectangular 2×2 pattern centered on the plate")
    return {"group": hole.name, "view": hole.face, "centers": centers,
            "stock": [left, right, bottom, top, next(iter(zs))]}


def _layout_slot_grid(plan: DrawingPlan, part: ResolvedPart):
    grid = plan.slot_grid
    if not grid:
        return
    role = grid["view"]
    view = next(v for v in plan.views if v.type == role)
    if any(section.view == role for section in plan.sections):
        raise CadError(SPEC_INVALID, "centered_slot_grid requires an uncut face view")
    ha, va = VIEW_AXES[role]
    points = [(vc(point, ha), vc(point, va), point) for point in grid["centers"]]
    cx, cy = view.origin_on_sheet
    width, height = view.size_mm
    tolerance_lanes = {orient: [d.extra["sheet_pos"] for d in plan.dims if d.view == role and d.extra
                               and d.extra.get("orient") == orient and "deviations" in d.extra]
                       for orient in ("h", "v")}
    for axis, orient, column in ((ha, "h", 0), (va, "v", 1)):
        # Use the upper row and left column, away from right-hand hole ordinates.
        pair = sorted(sorted(points, key=lambda point: point[0] if column else -point[1])[:2],
                      key=lambda point: point[column])
        model = [point[2] for point in pair]
        paper = [_uv_sheet(view, part.bbox, point[:2]) for point in pair]
        if orient == "h":
            y = max([cy + height / 2 + 7, *(p[1] + 9 for p in tolerance_lanes["h"])])
            pos = ((paper[0][0] + paper[1][0]) / 2, y)
        else:
            x = min([cx - width / 2 - 5, *(p[0] - 9 for p in tolerance_lanes["v"])])
            pos = (x, (paper[0][1] + paper[1][1]) / 2)
        distance = pair[1][column] - pair[0][column]
        ref = f"{grid['group']}.spacing_{axis[-1]}"
        plan.dims.append(Dim(role, "linear", axis, distance, f"{distance:g}", ref,
                             extra={"slot_grid": True, "model_edge_points": model, "sheet_pts": paper,
                                    "sheet_pos": pos, "orient": orient}))


def _sample_channel_section(plan, part):
    """Sample both faces of each straight wall in an angle or upward channel end view."""
    if part.base_type != "sheet_metal" or part.tray:
        return
    if len(part.bends) == 2 and any(bend["direction"] != "up" for bend in part.bends):
        return
    profile = sheet_metal_open_section(part)
    if profile is None:
        return
    axis = profile["axis"]
    lateral = 1 - axis
    radius = part.bends[0]["radius"] + part.thickness
    section = profile["section"]
    # An angle is traced from the free end towards the bend. Its interior
    # may lie on either side of the polyline, depending on edge and direction.
    stock = profile["stock_segment"]
    travel = section[stock + 1][lateral] - section[stock][lateral]
    side = math.copysign(1., travel) * profile["stock_z"]
    witnesses = []
    for index, (a, b) in enumerate(zip(section, section[1:])):
        distance = math.dist(a, b)
        start, end = (radius if index else 0.), (distance - radius if index < len(section) - 2 else distance)
        if end - start <= part.thickness:
            return
        du, dz = (b[lateral] - a[lateral]) / distance, (b[2] - a[2]) / distance
        for fraction in (.2, .5, .8):
            along = start + (end - start) * fraction
            for thickness in (0., side * part.thickness):
                point = list(a)
                point[lateral] += along * du - thickness * dz
                point[2] += along * dz + thickness * du
                witnesses.append(point)
    views = ("front", "back") if axis == 1 else ("left", "right")
    for view in plan.views:
        if view.type in views and view.full_section is None and part.thickness * view.scale > .75:
            axes = VIEW_AXES[view.type]
            view.section_outline_samples_mm = [tuple((vc(point, direction) - sum(vrange(part.bbox, direction)) / 2)
                                                    * view.scale for direction in axes) for point in witnesses]


def _polygon_side_span(part, view, axis):
    """A projected bevel can put a second edge close to the true stock extremum."""
    return (part.base_type == "extrude" and part.profile is not None and part.profile.shape == "polygon"
            and view in ("front", "back", "left", "right") and axis == VIEW_AXES[view][0])


def _open_seat_pick(part, hole, center, axis):
    """Keep an ordinate on a surviving part of the counterbore rim."""
    from ..ir.resolve import dist_to_outline

    if not (hole.cbore and hole.face == "top" and part.profile and not hole.plate_box):
        return None
    r = hole.cbore[0] / 2
    outline = part.profile.outline
    if dist_to_outline(center, outline) > r:
        return None
    x, y = center
    points = [(x, y + r), (x, y - r)] if axis == "x" else [(x + r, y), (x - r, y)]
    pick = max(points, key=lambda p: dist_to_outline(p, outline))
    return pick if dist_to_outline(pick, outline) > 1e-6 else None


def _window_corner_arcs(part, pocket, finish):
    """Identify a closed through window rounded by one four-corner fillet set."""
    stock = part.profile
    if (part.base_type != "extrude" or not stock or stock.shape != "rect" or stock.data["corner_radius"]
            or part.bosses or pocket["at"] is not None):
        return {}
    a, b, c, d = stock.bbox2d
    x0, x1, y0, y1 = pocket["profile"].bbox2d
    radius = finish["size"]
    if not (a < x0 < x1 < b and c < y0 < y1 < d and 0 < 2 * radius < min(x1 - x0, y1 - y0)):
        return {}
    # One finish may cover several windows. Each corner needs exactly one
    # vertical-edge pick. Back relief can shorten only some of these edges.
    arcs = {}
    offset = radius * (1 - math.sqrt(.5))
    for x, dx in ((x0, offset), (x1, -offset)):
        for y, dy in ((y0, offset), (y1, -offset)):
            matches = [tuple(pt) for pt in finish["edge_points"] if math.dist(pt[:2], (x, y)) < 1e-7]
            if len(matches) != 1 or not 0 < matches[0][2] < part.thickness:
                return {}
            arcs[matches[0]] = (x + dx, y + dy)
    return arcs


def _flared_layout_witness(part, axis, coordinate):
    """Longest surviving straight segment at an ordinate, including an adjacent pocket's far wall."""
    spans = []
    for pk in part.pockets:
        profile = pk["profile"]
        if pk["face"] != "top" or profile.shape != "rect":
            continue
        x0, x1, y0, y1 = profile.bbox2d
        a, b, lo, hi = (x0, x1, y0, y1) if axis == "x" else (y0, y1, x0, x1)
        if coordinate not in (a, b):
            continue
        radius = profile.data["corner_radius"]
        pieces = [(lo + radius, hi - radius)]
        for other in part.pockets:
            if other is pk or other["face"] != "top":
                continue
            x0, x1, y0, y1 = other["profile"].bbox2d
            start, end, u, v = (x0, x1, y0, y1) if axis == "x" else (y0, y1, x0, x1)
            off = other.get("entry_flare", {}).get("offset", 0)
            if start-off <= coordinate <= end+off:
                pieces = [(s, t) for l, h in pieces for s, t in ((l, min(h, u-off)), (max(l, v+off), h)) if s < t]
        spans.extend(pieces)
    if spans:
        lo, hi = max(spans, key=lambda pair: pair[1]-pair[0])
        mid = (lo+hi)/2
        return ((coordinate, mid) if axis == "x" else (mid, coordinate)), (hi-lo)/2


def _channel_walls(part, pocket):
    """Pick straight wall midpoints clear of the flared mouth and adjoining cuts."""
    pr = pocket["profile"]
    if (pocket["face"] != "top" or pr.shape != "rect" or pr.data["corner_radius"]
            or not any(q.get("entry_flare") and q["face"] == "top" for q in part.pockets)):
        return []
    x0, x1, y0, y1 = pr.bbox2d
    cx, cy = pr.data["center"]
    walls = []
    for x, y in ((x0, cy), (x1, cy), (cx, y0), (cx, y1)):
        if not (part.bbox.xmin < x < part.bbox.xmax and part.bbox.ymin < y < part.bbox.ymax):
            continue
        for q in part.pockets:
            if q is pocket or q["face"] != "top":
                continue
            a, b, c, d = q["profile"].bbox2d
            margin = q.get("entry_flare", {}).get("offset", 0.) + 1e-7
            if a-margin <= x <= b+margin and c-margin <= y <= d+margin:
                break
        else:
            walls.append((x, y))
    return walls


def _corner_notch(part, pocket):
    """Return the root and removed stock corner of a flush, two-sided through cut."""
    stock, pr = part.profile, pocket["profile"]
    if (part.base_type not in ("extrude", "sheet_metal") or part.bends
            or not stock or stock.shape != "rect" or stock.data["corner_radius"]
            or part.bosses or pocket["face"] != "top" or not pocket["through"] or pocket["at"] is not None
            or pr.shape != "rect" or pr.data["corner_radius"]):
        return None
    a, b, c, d = stock.bbox2d
    x0, x1, y0, y1 = pr.bbox2d
    if not (a <= x0 < x1 <= b and c <= y0 < y1 <= d
            and (x0 == a) != (x1 == b) and (y0 == c) != (y1 == d)):
        return None
    x, outer_x = (x1, x0) if x0 == a else (x0, x1)
    y, outer_y = (y1, y0) if y0 == c else (y0, y1)
    return x, y, outer_x, outer_y


def _top_pocket_rounds(part):
    """Locate actual top-view fillets and straight walls after a rectangular cut."""
    arcs, witnesses = {}, {}
    for pk in part.pockets:
        pr = pk["profile"]
        if pk["face"] != "top" or pr.shape != "rect" or pr.data["corner_radius"]:
            continue
        x0, x1, y0, y1 = pr.bbox2d
        surface = part.thickness if pk["at"] is None else pk["at"]
        notch = _corner_notch(part, pk)
        for finish in part.finishes:
            if finish["type"] != "fillet" or finish["edges"] != "points":
                continue
            if pk["through"]:
                if window := _window_corner_arcs(part, pk, finish):
                    arcs.update(window)
                    witnesses[pk["name"]] = ((x0, (y0 + y1) / 2), ((x0 + x1) / 2, y0))
                elif notch:
                    u, v, ox, oy = notch
                    offset = finish["size"] * (1 - math.sqrt(.5))
                    dx, dy = math.copysign(offset, ox - u), math.copysign(offset, oy - v)
                    # The concave root rounds into the opening, both convex tips into stock.
                    for x, y, z in finish["edge_points"]:
                        if not 0 < z < part.thickness:
                            continue
                        if (x, y) == (u, v):
                            arcs[x, y, z] = (x + dx, y + dy)
                        elif (x, y) in ((ox, v), (u, oy)):
                            arcs[x, y, z] = (x - dx, y - dy)
                        elif x in (part.bbox.xmin, part.bbox.xmax) and y in (part.bbox.ymin, part.bbox.ymax):
                            # One fillet set can span a tip and an untouched stock corner.
                            arcs[x, y, z] = (x + (offset if x == part.bbox.xmin else -offset),
                                             y + (offset if y == part.bbox.ymin else -offset))
                continue
            radius = finish["size"]
            offset = radius * (1 - math.sqrt(.5))
            for x, y, z in finish["edge_points"]:
                if not (math.isclose(x, x0, abs_tol=1e-7)
                        and math.isclose(z, surface - pk["depth"] / 2, abs_tol=1e-7)):
                    continue
                if math.isclose(y, y0, abs_tol=1e-7) and x1 == part.bbox.xmax and y0 > part.bbox.ymin:
                    # The two walls no longer meet at the theoretical corner.
                    if 2 * radius < min(x1 - x0, y1 - y0):
                        witnesses[pk["name"]] = ((x0, (y0 + y1) / 2), ((x0 + radius + x1) / 2, y0))
                    arcs[x, y, z] = (x + offset, y + offset)
                elif math.isclose(y, y1, abs_tol=1e-7) and (x1 == part.bbox.xmax or y0 == part.bbox.ymin):
                    arcs[x, y, z] = (x + offset, y - offset)
    return arcs, witnesses


def _side_bevel_callout(pk, box, view):
    """Project the sloped edge of a triangular corner cut, including opposite views."""
    face, profile = pk["face"], pk["profile"]
    if (face not in ("front", "back", "left", "right") or view not in HOLE_FACE_VIEWS[face]
            or not pk["through"] or pk.get("at") is not None
            or profile.shape != "polygon" or len(profile.outline) != 3):
        return None
    low, high = vrange(box, "y" if face in ("left", "right") else "x")
    # One vertex must be a stock corner, with the other two on adjacent stock edges.
    for u, z in profile.outline:
        if u not in (low, high) or z not in (box.zmin, box.zmax):
            continue
        horizontal = [x for x, y in profile.outline if y == z and low < x < high]
        vertical = [y for x, y in profile.outline if x == u and box.zmin < y < box.zmax]
        if horizontal and vertical:
            dx, dz = horizontal[0] - u, vertical[0] - z
            midpoint = face_point(face, (u + dx / 2, z + dz / 2), box)
            return (f"斜面 理论高{abs(dz):g} 水平差{abs(dx):g}",
                    tuple(vc(midpoint, axis) for axis in VIEW_AXES[view]))
    return None


def _front_ramp_anchor(pk, box):
    """A through cut from the top into a lower, flat right-hand flange."""
    pr = pk["profile"]
    if pk["face"] != "front" or not pk["through"] or pr.shape != "polygon" or len(pr.outline) != 4:
        return None
    (x0, z0), (x1, z1), (x2, z2), (x3, z3) = sorted(pr.outline)
    if (box.xmin < x0 < x1 < x2 == x3 == box.xmax and
            box.zmin < z1 == z2 < z0 == z3 == box.zmax):
        return ((x0 + x1) / 2, (z0 + z1) / 2)
    return None


def _side_open_slot(pr, box, role):
    """Dimension the finished fork, not the tool sweep beyond the upper face."""
    if role not in ("left", "right", "top") or pr.shape != "slot" or pr.data["angle"] % 180 != 90:
        return None
    u, z = pr.data["center"]
    width = pr.data["width"]
    inset = (pr.data["length"] - width) / 2
    if role == "top":
        # End of the straight walls lies at or beyond the +Y stock edge.
        inset_to_root = box.ymax - (z - inset)
        if not (0 < inset_to_root <= 2 * inset + 1e-8 and pr.bbox2d[2] > box.ymin
                and box.xmin < pr.bbox2d[0] < pr.bbox2d[1] < box.xmax):
            return None
        return f"开口槽 宽{width:g} 圆心距开口{inset_to_root:g}", (u, pr.bbox2d[2])
    if not (z == box.zmax and inset > 0 and pr.bbox2d[2] > box.zmin
            and box.ymin < pr.bbox2d[0] < pr.bbox2d[1] < box.ymax):
        return None
    point = (0, u, z - inset - width / 2)
    return f"开口槽 宽{width:g} 圆心距开口{inset:g}", tuple(vc(point, ax) for ax in VIEW_AXES[role])


def _open_seat_round(part, point, radius):
    """Locate the middle of a lip on a +Y slot or a +X counterbore."""
    x, y = point
    if y == part.bbox.ymax and part.profile.shape == "rect":
        for pocket in part.pockets:
            pr = pocket["profile"]
            if (pocket["face"] == "top" and pocket["through"] and _side_open_slot(pr, part.bbox, "top")
                    and any(abs(x - edge) < 1e-7 for edge in pr.bbox2d[:2])):
                delta = radius / (2 + math.sqrt(2))
                return x + math.copysign(delta, x - pr.data["center"][0]), y - delta
    if x != part.bbox.xmax or not any(
            a == b == x and min(c, d) < y < max(c, d)
            for (a, c), (b, d) in zip(part.profile.outline, part.profile.outline[1:] + part.profile.outline[:1])):
        return None
    for hole in part.holes:
        if not hole.cbore or hole.face != "top":
            continue
        r = hole.cbore[0] / 2
        for inst in hole.instances:
            u, w = inst.uv
            if not (0 < x - u < r and abs(math.dist(point, (u, w)) - r) < 1e-6):
                continue
            # External tangency to the bore. Bisect the two unit normals.
            cx = x - radius
            cy = w + math.copysign(math.sqrt((r + radius)**2 - (cx - u)**2), y - w)
            dx, dy = 1 + (u - cx) / (r + radius), (w - cy) / (r + radius)
            ratio = radius / math.hypot(dx, dy)
            return cx + dx * ratio, cy + dy * ratio
    return None


def _pocket_round_anchor(part, point, radius):
    x, y, z = point
    for pocket in part.pockets:
        profile = pocket["profile"]
        if (pocket["face"] == "top" and profile.shape == "polygon"
                and part.bbox.zmax - pocket["depth"] < z < part.bbox.zmax):
            arc = polygon_fillet_geometry(profile.outline, (x, y), radius)
            if arc:
                return arc[0]
    return None


def _polygon_corner_finishes(part):
    """Map replaced vertical edges to the finished outline and its two endpoints."""
    points = part.profile.outline
    corners = {}
    for finish in part.finishes:
        if finish["edges"] != "points":
            continue
        size = finish["size"]
        for x, y, z in finish["edge_points"]:
            if not 0 < z < part.thickness:
                continue  # A pick on an end face does not identify a vertical edge.
            geometry = polygon_fillet_geometry(points, (x, y), size)
            if geometry is None:
                continue
            midpoint, ends = geometry
            if finish["type"] == "chamfer":
                # Only a right angle has the same setbacks for C and R of equal size.
                if not all(math.isclose(math.dist((x, y), q), size, abs_tol=1e-7) for q in ends):
                    continue
                midpoint = tuple((a + b) / 2 for a, b in zip(*ends))
            corners[x, y] = midpoint, ends
    return corners


def _polygon_step_anchor(stock, cut):
    """A cut following the outer contour except for one chord exposes a shoulder."""
    from ..ir.resolve import dist_to_outline

    boundary = {frozenset((a, b)) for a, b in zip(stock, stock[1:] + stock[:1])}
    chords = [(a, b) for a, b in zip(cut, cut[1:] + cut[:1]) if frozenset((a, b)) not in boundary]
    if len(chords) == 1:
        a, b = chords[0]
        midpoint = tuple((u + v) / 2 for u, v in zip(a, b))
        if dist_to_outline(midpoint, stock) > 1e-7:
            return midpoint
    return None


def _notch_tap_entry(part, hole):
    """Identify one full-width thread opening on a straight through-notch root."""
    from ..ir.resolve import SIDE_AXIS, face_plane

    if (hole.face not in SIDE_AXIS or not part.profile or part.profile.shape != "rect"
            or part.profile.data.get("corner_radius") or not hole.drill_point_depth):
        return False
    axis, sign = SIDE_AXIS[hole.face]
    outer = face_plane(hole.face, part.bbox)
    if (outer - hole.at) * sign <= 0:
        return False
    radius = hole.nominal / 2
    for inst in hole.instances:
        u, z = inst.xyz[1 - axis], inst.xyz[2]
        if min(z - part.bbox.zmin, part.bbox.zmax - z) <= radius:
            return False
        roots = 0
        for pk in part.pockets:
            cut = pk["profile"]
            x0, x1, y0, y1 = cut.bbox2d
            if pk["face"] in SIDE_AXIS:
                # A side pocket's second coordinate is model Z.
                if y1 < z - radius or y0 > z + radius:
                    continue
                return False
            if pk["face"] not in ("top", "bottom") or pk["at"] is not None:
                return False
            bounds = ((x0, x1), (y0, y1))
            (a, b), (lo, hi) = bounds[axis], bounds[1 - axis]
            if hole.at < a - 1e-7 or hole.at > b + 1e-7 or hi < u - radius or lo > u + radius:
                continue
            root, mouth = (a, b) if sign > 0 else (b, a)
            if (not pk["through"] or cut.shape != "rect" or cut.data.get("corner_radius")
                    or abs(root - hole.at) > 1e-7 or (mouth - outer) * sign < -1e-7
                    or min(u - lo, hi - u) <= radius):
                return False
            roots += 1
        if roots != 1:
            return False
    return True


def _paired_blind_taps(h, part, view, axes, vtypes):
    """Share one end view only for a one-to-one match of the entire projected pattern."""
    opposite = HOLE_FACE_VIEWS[h.face][-1]
    if (h.type not in ("tapped", "simple") or h.through or h.circular or h.plate_box
            or view not in (h.face, opposite) or {h.face, opposite} <= vtypes):
        return False

    def signature(group):
        return (group.callout, group.drill, group.depth, group.thread_depth, group.drill_point_depth,
                sorted(tuple(round(vc(i.xyz, ax), 6) for ax in axes) for i in group.instances))

    wanted = signature(h)
    matching = [other for other in part.holes if other.type == h.type and not other.through
                and not other.circular and not other.plate_box
                and other.face in (h.face, opposite) and signature(other) == wanted]
    if len(matching) != 2 or {g.face for g in matching} != {h.face, opposite}:
        return False
    if h.type == "simple" and (
            h.face not in ("left", "right", "front", "back") or part.base_type != "extrude"
            or any(g.at is not None or g.tolerance or g.diameter_tolerance or g.pilot_depth_tolerance
                   or g.cbore or g.csink or g.slot or g.drill_point_exit_depth is not None for g in matching)):
        return False
    if any(g.at is not None for g in matching):
        if not all(g.at is not None and _notch_tap_entry(part, g) for g in matching):
            return False
    first, second = (g.instances[0] for g in matching)
    span = sum((a - b) * n for a, b, n in zip(first.xyz, second.xyz, first.normal))
    return span > 2 * (h.depth + (h.drill_point_depth or 0)) + 1e-7


def _group_recessed_slot_notes(dims, part):
    """One top-face depth leader only for equal seats paired with through slots."""
    if (part.base_type != "extrude" or not part.pockets or part.bosses or not part.profile
            or not all(pk["profile"].shape == "slot" for pk in part.pockets)):
        return
    from ..ir.recessed_plate import recessed_geometry

    if not recessed_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes):
        return
    names = {pk["name"] for pk in part.pockets}
    notes = [d for d in dims if d.kind == "callout" and d.ref in names]
    seats = [pk["profile"].data for pk in part.pockets]
    keys = {(s["length"], s["width"], s["angle"] % 180) for s in seats}
    if (len(keys) != 1 or len(notes) != len(names) or any(d.view != "top" for d in notes)
            or {d.ref for d in notes} != names):
        return
    (length, width, angle), = keys
    pk = max(part.pockets, key=lambda item: sum(item["profile"].data["center"]))
    leader = next(d for d in notes if d.ref == pk["name"])
    x, y = pk["profile"].data["center"]
    leader.at = (x+length/2, y) if angle == 0 else (x, y+length/2)
    leader.text = f"{len(notes)}×沉槽 宽{width:g} 中心距{length-width:g} 深{pk['depth']:g}"
    leader.extra = {**(leader.extra or {}), "pocket_refs": sorted(names), "recessed_slot": True,
                    "outside_view": True}
    dims[:] = [d for d in dims if d.kind != "callout" or d.ref not in names or d is leader]


def _group_disc_pocket_depths(dims, part):
    """Use a quantity leader only for a complete set of like blind contour cuts."""
    if not part.profile or part.profile.shape != "circle" or len(part.pockets) < 2:
        return
    first = part.pockets[0]
    signature = None
    for pk in part.pockets:
        pr = pk["profile"]
        if (pr.shape != "polygon" or len(pr.outline) != 4 or pk["through"] or pk.get("at") is not None
                or pk["face"] != first["face"] or pk["face"] not in ("top", "bottom")
                or pk["depth"] != first["depth"] or pk.get("entry_flare")
                or "width_tolerance" in pk or "floor_thickness_tolerance" in pk):
            return
        # All six distances in cyclic vertex order, allowing a different start
        # or winding. Equal area alone cannot establish congruence.
        pts = pr.outline
        shape = min(tuple(round(math.dist(q[i], q[j]), 7) for i in range(4) for j in range(i))
                    for seq in (pts, pts[::-1]) for k in range(4) for q in [seq[k:]+seq[:k]])
        if signature is not None and signature != shape:
            return
        signature = shape
    names = {pk["name"] for pk in part.pockets}
    notes = [d for d in dims if d.kind == "callout" and d.ref in names]
    if (len(notes) != len(names) or {d.ref for d in notes} != names
            or any(d.view != first["face"] or d.text != f"轮廓按模型 深{first['depth']:g}" for d in notes)):
        return
    leader = notes[0]
    leader.text = f"{len(notes)}×{leader.text}"
    leader.extra = {**(leader.extra or {}), "pocket_refs": [d.ref for d in notes]}
    dims[:] = [d for d in dims if d.kind != "callout" or d.ref not in names or d is leader]


def _opposite_table_view(spec, part, vtypes):
    names = spec.hole_table_opposite_groups
    if not names:
        return None
    selected = [h for h in part.holes if h.name in names]
    if (len(set(names)) != len(names) or {h.name for h in selected} != set(names)
            or part.base_type != "extrude" or part.bosses
            or spec.hole_table is not True or spec.dimensions != "auto"):
        raise CadError(SPEC_INVALID, "hole_table_opposite_groups requires distinct hole groups on an extrusion, "
                       "hole_table=true and automatic dimensions")
    views = set()
    for h in selected:
        if (h.face not in ("top", "bottom") or h.at is not None or not h.through
                or h.slot or h.cbore or h.csink or h.intermediate_recesses
                or not (h.type == "simple" or h.type == "tapped" and h.thread_depth is not None
                        and abs(h.thread_depth-h.depth) <= 1e-7)):
            raise CadError(SPEC_INVALID, f"{h.name}: opposite table requires plain or fully tapped through holes")
        views.add(HOLE_FACE_VIEWS[h.face][-1])
    if len(views) != 1 or not views <= vtypes:
        raise CadError(SPEC_INVALID, "opposite hole groups must project to one available table view")
    return views.pop()
