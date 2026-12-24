"""零件图与焊接件图出图规划入口。"""
from __future__ import annotations

import itertools
import math
import re
from collections import Counter
from datetime import date
from typing import Any

from ..chamfer_leader import end_step_leader, plate_feature_leader, rect_chamfer_leader
from ..drill_walls import paired_support_taps
from ..errors import CadError, SPEC_INVALID
from ..ir.drawing import DrawingSpec, sheet_dimensions
from ..ir.resolve import Box, face_point, open_rect_pocket_axis, ResolvedPart
from .balloons import layout_balloons
from .base import (
    _as_body, Dim, DrawingPlan, _extent, HOLE_FACE_VIEW, HOLE_FACE_VIEWS, hole_view, MARGIN, _project, reverse_rims,
    _slot_direction, _slot_note_geometry, vc, VIEW_AXES, vrange,)
from .dim_sheets import (
    flat_dim_sheet, _open_groove_dims, ordinate_dim_sheet, _ordinate_nudge_retry, overall_dim_sheet,)
from .geometry import _box_hit, _seg_box, split_deviation, text_width
from .holes import (
    _cut_lane, _hole_ra_section_leader, _hole_ra_to_section, _hole_table, pitch_dim_sheet, _plan_sections,
    _pocket_ra_to_section, _regular_row,)
from .hubs import _disc_center_dims, _disc_keyway_sheet, _hub_t2_retry, _hub_w_retry, _plate_gtol_dx_retry
from .labels import place_labels, precision_sheet
from .notes import _channel_print_targets, _notes_and_title, with_deviations
from .part_retries import (
    callout_retry, _face_ra_slide, _hole_datum_retry, _hole_ra_retry, _overall_limits, _render_bad, _retry_plate_tags,)
from .plate_features import (
    _centered_slot_grid, _channel_walls, _corner_notch, _edge_distances, _flared_layout_witness, _front_ramp_anchor,
    _group_disc_pocket_depths, _group_recessed_slot_notes, _hole_midplane_offset, _layout_slot_grid, _open_seat_pick,
    _open_seat_round, _opposite_table_view, _paired_blind_taps, _plan_face_notes, _pocket_round_anchor,
    _polygon_corner_finishes, _polygon_side_span, _polygon_step_anchor, _sample_channel_section, _side_bevel_callout,
    _side_open_slot, _top_pocket_rounds, _tray_formed_dimensions, _tray_has_single_hole_pitch, _tray_hole_dimensions,)
from .precision import _precision_dims
from .shaft_placement import plan_shaft_drawing, shaft_axis_gaps, shaft_axis_segments
from .sheet_space import (
    _balance_views, center_views, _general_ra_free, _general_ra_retry, _general_ra_room, HOLE_TABLE_W, _place_table,
    right_column_bottom,)
from .views import _layout, _open_step_side_anchor, prune_default_views


def _slot_locators(pr):
    cx, cy = pr.data["center"]
    half, turn = (pr.data["length"] - pr.data["width"]) / 2, pr.data["angle"] % 180
    if round(turn % 90, 6):
        return [(cx, cy)]
    dx, dy = (0, half) if round(turn) == 90 else (half, 0)
    return [(cx - dx, cy - dy), (cx + dx, cy + dy)]


def shape_pockets(p) -> dict[str, tuple[int, list[tuple[float, float]]]]:
    """顶面上、整个在外形内的异形（多边形）型腔：编号和各轮廓点到零件左边、下边的距离，写进技术要求。"""
    if p.base_type != "extrude" or p.profile is None:
        return {}
    b, out = p.bbox, {}
    for pk in p.pockets:
        pr = pk["profile"]
        if (pr.shape != "polygon" or pk["face"] != "top" or pk.get("at") is not None or pk.get("end_groove_axis")
                or pk.get("entry_flare") or "width_tolerance" in pk or len(pr.outline) > 40
                or not (b.xmin < pr.bbox2d[0] and pr.bbox2d[1] < b.xmax and b.ymin < pr.bbox2d[2] and pr.bbox2d[3] < b.ymax)):
            continue
        out[pk["name"]] = len(out) + 1, [(round(x - b.xmin, 3), round(y - b.ymin, 3)) for x, y in pr.outline]
    return out


def _blind_slot_text(p, pk) -> str | None:
    """单独的不通长圆槽：大小、方向和中心位置都写在引线上。与孔或别的型腔重叠的（沉槽等）另有标注。"""
    pr, b = pk["profile"], p.bbox
    x0, x1, y0, y1 = pr.bbox2d
    if (pr.shape != "slot" or pk["through"] or pk["face"] != "top" or pk.get("at") is not None or p.base_type != "extrude"
            or "width_tolerance" in pk or pk.get("entry_flare")
            or not (b.xmin < x0 and x1 < b.xmax and b.ymin < y0 and y1 < b.ymax)
            or any(q is not pk and q["profile"].bbox2d[0] < x1 and x0 < q["profile"].bbox2d[1]
                   and q["profile"].bbox2d[2] < y1 and y0 < q["profile"].bbox2d[3] for q in p.pockets)
            or any(x0 < i.xyz[0] < x1 and y0 < i.xyz[1] < y1 for h in p.holes for i in h.instances)):
        return None
    angle, (cx, cy) = pr.data["angle"] % 180, pr.data["center"]
    return (f"长圆槽 宽{pr.data['width']:g} 全长{pr.data['length']:g}" + (f" 方向{angle:g}°" if round(angle, 6) else "")
            + f" 中心({cx - b.xmin:g}, {cy - b.ymin:g})")


def _slot_size(pr):
    """长圆槽尺寸。正交槽两端圆心已有坐标尺寸，全长是参考尺寸（括号）。"""
    length, width, angle = pr.data["length"], pr.data["width"], pr.data["angle"] % 180
    if round(angle % 90, 6):
        return f"长圆槽 宽{width:g} 全长{length:g} 方向{angle:g}°"
    return f"长圆槽 宽{width:g} 全长({length:g})"


def plan_part_drawing(spec: DrawingSpec, p: ResolvedPart, today: date | None = None, *, preserve_views: bool = False,
                      frame_left_mm: float = 5.0, _notes_extra: float = 0.0, _ra_room: float = 0.0,
                      _cut_reserve: float = 0.0) -> DrawingPlan:
    if spec.balloon_targets_mm:
        raise CadError(SPEC_INVALID, "balloon_targets_mm requires an assembly drawing")
    if spec.balloon_children:
        raise CadError(SPEC_INVALID, "balloon_children requires an assembly drawing")
    if spec.assembly_rim is not None:
        raise CadError(SPEC_INVALID, "assembly_rim requires an assembly drawing")
    frame_left_mm = max(frame_left_mm, spec.part_left_reserve_mm)
    if spec.edge_distances and (p.base_type != "extrude" or p.gear or spec.dimensions != "auto"):
        raise CadError(SPEC_INVALID, "edge_distances requires an extrusion with automatic dimensions")
    if spec.hole_midplane_offset and (p.base_type != "extrude" or not p.profile or p.profile.shape != "rect"
                                      or spec.dimensions != "auto"):
        raise CadError(SPEC_INVALID, "hole_midplane_offset requires a rectangular extrusion with automatic dimensions")
    if spec.overall_plus_minus_mm or spec.overall_deviations_mm:
        flat_sheet = (p.base_type == "sheet_metal" and not p.bends and not p.bosses
                      and set(spec.overall_deviations_mm) == {"z"} and not spec.overall_plus_minus_mm)
        rectangular = (p.base_type == "extrude" or flat_sheet) and p.profile and p.profile.shape == "rect"
        shaft_length = (p.base_type == "shaft" and not p.shaft_bores and not p.shaft_end_tapers
                        and not p.shaft_features and len(p.shaft_steps) == 1
                        and set(spec.overall_deviations_mm) == {"z"} and not spec.overall_plus_minus_mm)
        if not (rectangular or shaft_length) or p.gear or spec.dimensions != "auto":
            raise CadError(SPEC_INVALID, "overall tolerances require automatic dimensions on a rectangular extrusion "
                           "or numeric Z deviations on a flat rectangular sheet or single solid shaft")
        if spec.overall_plus_minus_mm.keys() & spec.overall_deviations_mm.keys():
            raise CadError(SPEC_INVALID, "choose only one overall tolerance per axis")
    if isinstance(spec.sections, list) and any(sp.view == "top" for sp in spec.sections):
        if p.base_type != "extrude" or p.profile is None or p.gear:
            raise CadError(SPEC_INVALID, "独立侧孔剖视要求直拉伸轮廓")
    if spec.datum_style != "template" and p.base_type != "extrude":
        raise CadError(SPEC_INVALID, "方框基准样式仅用于拉伸件工程图")
    if spec.centered_slot_grid and (p.base_type != "extrude" or p.gear):
        raise CadError(SPEC_INVALID, "centered_slot_grid applies to an extruded plate")
    if p.base_type == "shaft":
        plan = plan_shaft_drawing(spec, p, today)
        if (plan.views and plan.views[0].type == "front"
                and (plan.views[0].breaks or shaft_axis_gaps(p, plan.views[0]))):
            plan.shaft_axis = shaft_axis_segments(p, plan.views[0])
        return _overall_limits(_plan_face_notes(_general_ra_retry(plan, p), spec, p), spec)
    if p.base_type == "weldment":
        return _plan_face_notes(plan_weldment_drawing(spec, p, today), spec, p)
    if p.gear:
        from ..gear_drawing import plan_gear_drawing
        return _plan_face_notes(plan_gear_drawing(spec, p, today), spec, p)
    b = p.bbox
    min_feat = min((h.drill for h in p.holes), default=0.0)
    # 焊接件尺寸大、孔是焊后加工的少数特征：按装配图方式选图幅（比例 ≥1:5 的最小图幅）
    kind = "weldment" if p.base_type == "weldment_body" else "part"
    spec, view_infos = prune_default_views(spec, p, min_feat, frame_left_mm=frame_left_mm) if kind == "part" else (spec, [])
    # 焊接件：标题栏之上还有技术要求（约 5 条）与切割清单，视图伸进右侧栏时须让出
    col_h = 77 + 7 * (len(p.cut_list) + 1) if kind == "weldment" else _ra_room
    pnh = 0.0
    if kind == "part":  # 技术要求行多（铸件的铸造要求等）：竖放图幅上方让出超出常规 4 行的高度（横放时可移到标题栏左方）
        n_notes = len(_notes_and_title(spec, p, "A4", 1.0, today)[0])
        pnh = (5.0 * (n_notes - 4) + 2.0 if n_notes > 4 else 0.0) + _notes_extra
    left_lane = 0.0
    if p.base_type == "extrude" and spec.dimensions != "none":
        from ..render_gdt import _widths

        # The left frame occupies a full row of cells plus a 10 mm leader.
        # Put the overall dimension 6 mm beyond it. The grid already allows 22 mm.
        left_lane = max((sum(_widths([g["symbol"], g["zone"], *g["datums"]])) + 16 - 22
                         for g in p.geotols if g["target"] == "face:left"), default=0.)
        if p.profile and p.profile.shape == "polygon" and any(pk.get("end_groove_axis") for pk in p.pockets):
            # Allow room for the stacked width limits and outward pocket leaders.
            left_lane = max(left_lane, 25.)
        left_lane = max(left_lane, _cut_reserve)
    facing_pockets = (kind == "part" and spec.dimensions != "none" and spec.hole_table is not True
                      and {"top", "bottom"} <= {pk["face"] for pk in p.pockets if not pk["through"]})
    sheet, scale, views = _layout(b, spec, p.flat_pattern, spec.sheet, 0.0 if kind == "weldment" else min_feat, kind,
                                  col_h, portrait_notes_h=pnh, frame_left_mm=frame_left_mm + left_lane,
                                  facing_pockets=facing_pockets)
    vtypes = {v.type for v in views}
    table_view = _opposite_table_view(spec, p, vtypes)
    slot_grid = _centered_slot_grid(spec, p, vtypes)
    dims: list[Dim] = []
    slot_ordinates: set[str] = set()
    if spec.dimensions != "none":
        groove_face = next((pk["face"] for pk in p.pockets
                            if ("width_tolerance" in pk or "floor_thickness_tolerance" in pk) and pk["face"] in vtypes), None)
        # 总体尺寸：每个轴在第一个能看到它的视图里标一次
        done: set[str] = set()
        for v in views:
            if v.type not in VIEW_AXES:
                continue
            for axis in VIEW_AXES[v.type]:
                if axis[-1] in done:
                    continue
                if p.tray and axis[-1] != "x":
                    # The finished lip extremes lie on the small edge-break arcs, between drawing vertices.
                    continue
                if groove_face and axis[-1] in ("x", "y") and v.type != groove_face:
                    continue
                if p.base_type == "shaft" and axis[-1] in ("x", "y"):
                    continue
                extra = {"verify_nominal": True} if groove_face else {}
                if (p.base_type == "sheet_metal" and p.bends) or _polygon_side_span(p, v.type, axis):
                    extra.update(part_extent=True, verify_nominal=True)
                dims.append(Dim(v.type, "linear", axis, round(_extent(b, axis), 3), f"{_extent(b, axis):g}",
                                f"overall_{axis[-1]}", extra=extra or None))
                done.add(axis[-1])
        if p.tray and "left" in vtypes and p.tray.side_angle < 90:
            angle = 180 - 2 * p.tray.side_angle
            points = [tuple((u + v) / 2 for u, v in zip(profile[0], profile[3], strict=True))
                      for profile in p.tray.side_profiles]
            dims.append(Dim("left", "angle", None, angle, f"{angle:g}°", "tray_side_angle", extra={"model_points": points}))
        if p.base_type == "shaft":
            z = 0.0
            for i, (L, d) in enumerate(p.shaft_steps):
                view = "front" if "front" in vtypes else next(iter(vtypes))
                dims.append(Dim(view, "diameter", None, d, f"Φ{d:g}", f"step{i}_dia"))
                dims.append(Dim(view, "linear", "z", L, f"{L:g}", f"step{i}_len", (0, z + L / 2)))
                z += L
        if p.profile and p.profile.data.get("corner_radius"):
            r_ = p.profile.data["corner_radius"]
            u0_, u1_, v0_, v1_ = p.profile.bbox2d
            dims.append(Dim("top", "radius", None, r_, f"4×R{r_:g}", "corner_radius",
                            (u1_ - r_ * 0.293, v1_ - r_ * 0.293)))  # 右上圆角弧中点
        # 孔：坐标尺寸（以左下角为基准，机加工常用）+ 孔标注
        missing_views: set[str] = set()
        ordinates: dict[tuple[str, str, float], Dim] = {}
        located: set[str] = set()
        slot_counts = Counter(hole_view(h.face, vtypes) for h in p.holes if h.slot)
        for h in p.holes:
            view = table_view if h.name in spec.hole_table_opposite_groups else hole_view(h.face, vtypes)
            grouped_slot = bool(h.slot and slot_counts[view] > 1)
            if view is None:
                missing_views.add(HOLE_FACE_VIEW[h.face])
                view = next((v.type for v in views if v.type in VIEW_AXES), views[0].type)
            ha, va = VIEW_AXES.get(view, ("x", "y"))
            origin = {ha: vrange(b, ha)[0], va: vrange(b, va)[0]}  # 视图左下角为坐标基准
            if h.circular:  # 圆周均布：标分布圆中心坐标 + 分布圆直径，不逐孔标坐标
                c = h.circular
                cxyz = face_point(h.face, (c["center_u"], c["center_v"]), b, h.at)
                ptc = {ha: vc(cxyz, ha), va: vc(cxyz, va)}
                for ax in (ha, va):
                    val = round(ptc[ax] - origin[ax], 3)
                    dim = ordinates.setdefault((view, ax, val), Dim(view, "ordinate", ax, val, f"{val:g}",
                                                                    f"ord:{view}.{ax}={val:g}", (ptc[ha], ptc[va])))
                    if h.slot:
                        slot_ordinates.add(dim.ref)
                # 落点在分布圆上两孔之间（不落在孔里），取最接近右下 45° 的那个空当
                angs = sorted(math.degrees(math.atan2(vc(i.xyz, va) - ptc[va], vc(i.xyz, ha) - ptc[ha])) % 360
                              for i in h.instances)
                mids = [(a_ + ((b_ - a_) % 360 or 360) / 2) % 360 for a_, b_ in zip(angs, angs[1:] + angs[:1])] or [315.0]
                am = math.radians(min(mids, key=lambda m: abs((m - 315 + 180) % 360 - 180)))
                pitch_label = f"Φ{c['pcd']:g} 分布圆"
                pitch_meta = None
                rim_dia = h.cbore[0] if h.cbore and h.face == "top" else h.drill
                # A plain through pattern needs a selectable edge even without bosses.
                plain_ring = (h.plain_through_hole and len(p.holes) == 2 and
                              any(other.plain_through_hole and len(other.instances) == 1
                                  and math.dist(other.instances[0].uv, (c["center_u"], c["center_v"])) < 1e-7
                                  for other in p.holes if other is not h))
                if (view == "top" and h.through and p.profile
                        and ((p.bosses or plain_ring) and p.profile.shape == "circle"
                             or plain_ring and p.profile.shape == "rect" and not p.bosses
                             and any(f["edges"] == "outer_vertical" and f["type"] == "chamfer" for f in p.finishes))
                        and ((h.cbore and h.face in ("bottom", "top")) or (h.plain_through_hole and h.face == "top"))
                        and 0 < rim_dia < 2*c["pcd"]):
                    # Use the intersection of the pitch circle and a real visible rim.
                    # A leader between stations has no model edge for CAD to select.
                    half = 2*math.asin(rim_dia/(2*c["pcd"]))
                    choices = [math.radians(a)+s*half for a in angs for s in (-1, 1)]
                    def pitch_preference(a):
                        # Prefer the outboard rim near the right edge on clipped plates.
                        target = 330 if p.profile.shape == "rect" else 315
                        delta = abs((math.degrees(a)-target+180) % 360-180)
                        # On equal alternatives leave the rightmost rim for the diameter leader.
                        return (round(delta, 9), math.sin(a)) if plain_ring and not p.bosses else (delta, 0.)

                    am = min(choices, key=pitch_preference)
                    rims = reverse_rims(p, h, view) if h.face == "bottom" else [
                        dict(instance=i.index, center_mm=list(i.xyz), axis=list(i.normal), diameter_mm=rim_dia)
                        for i in h.instances]
                    pitch_meta = {"reverse_rims": rims, "pitch_circle": True}
                    if p.profile.shape == "rect":
                        pitch_meta["outside_view"] = True
                    phase = f"{c['start_angle']:.10f}".rstrip("0").rstrip(".")
                    pitch_label = f"Φ{c['pcd']:.12g} 分布圆 首孔+X逆时针{phase}°"
                dims.append(Dim(view, "diameter", None, c["pcd"], pitch_label, f"{h.name}.pcd",
                                (ptc[ha] + c["pcd"] / 2 * math.cos(am), ptc[va] + c["pcd"] / 2 * math.sin(am)), pitch_meta))
                for inst in h.instances:
                    located.update({f"{h.name}[{inst.index}].{ha}", f"{h.name}[{inst.index}].{va}"})
            shared_side_note = _paired_blind_taps(h, p, view, (ha, va), vtypes)
            row = None if h.circular or shared_side_note else _regular_row(h, ha, va)
            if row is not None:  # 等距一排孔：只标首孔坐标 + 链式节距 n×p(=L)（GB/T 4458.4 等距尺寸简化注法）
                ax_, n_, pitch, first = row
                L_ = round(pitch * (n_ - 1), 3)
                dims.append(Dim(view, "linear", ax_, L_, f"{n_ - 1}×{pitch:g}(={L_:g})", f"{h.name}.pitch",
                                extra={"pitch": True, "prefix": f"{n_ - 1}×{pitch:g}(=", "suffix": ")"}))
            use_grid = h.name == slot_grid.get("group")
            if use_grid:
                located.update(f"{h.name}[{i.index}].{a}" for i in h.instances for a in (ha, va))
            for inst in ([] if h.circular or use_grid else ([row[3]] if row else h.instances)):
                arc_point = None
                if h.slot:
                    cap, other, radius = h.capsule(inst)
                    cap_tip = tuple(a + (a - b_) * radius / h.slot["length"] for a, b_ in zip(cap, other))
                    arc_point = face_point(h.face, cap_tip, b, h.at)
                pt = {ha: vc(inst.xyz, ha), va: vc(inst.xyz, va)}
                for ax in (ha, va):
                    val = round(pt[ax] - origin[ax], 3)
                    key = (view, ax, val)
                    if key not in ordinates:  # 坐标标注：同一坐标值只标一次
                        pick = _open_seat_pick(p, h, inst.uv, ax) if view == "top" else None
                        ordinates[key] = Dim(view, "ordinate", ax, val, f"{val:g}", f"ord:{view}.{ax}={val:g}",
                                             (pt[ha], pt[va]),
                                             {"arc_pick": pick} if pick else
                                             {"arc_pick": (vc(arc_point, ha), vc(arc_point, va)),
                                              # Along a slot, the arc center is offset from the slot center.
                                              # Across it, prefer the arc to a mark under a section line.
                                              "slot_center": p.base_type == "sheet_metal" or (
                                                  p.base_type == "extrude" and abs(vc(arc_point, ax) - pt[ax]) > 1e-6),
                                              "pointed_slot": bool(h.drill_point_depth)}
                                             if arc_point else None)
                    if h.slot:
                        slot_ordinates.add(ordinates[key].ref)
                    located.add(f"{h.name}[{inst.index}].{ax}")
            if row is not None:
                located.update(f"{h.name}[{i.index}].{a}" for i in h.instances for a in (ha, va))
            if spec.hole_callouts:
                first = h.instances[0]
                if shared_side_note and view != h.face:
                    continue
                plain_clearance = (h.type == "clearance" and h.through and h.diameter_tolerance is None
                                   and not (h.tolerance or h.csink or h.cbore))
                visible_opening = h.face in ("top", "bottom") or p.base_type == "sheet_metal" and view == h.face
                through_diameter = (h.drill if (h.plain_through_hole or plain_clearance) and visible_opening
                                    and view in HOLE_FACE_VIEWS[h.face] else None)
                label = with_deviations(h.callout) if spec.fit_deviations else h.callout
                if h.cbore and view == HOLE_FACE_VIEWS[h.face][-1]:
                    label = label.replace(" ⌴", "，背面沉孔 ").replace("↧", " 深 ")
                elif h.csink and view == HOLE_FACE_VIEWS[h.face][-1]:
                    label += "（背面）"
                diameter_meta = {}
                if h.slot:
                    # Long slot notes hang below the insertion point in SW.
                    # Keep the full text clear of the projected contour.
                    diameter_meta["outside_view"] = True
                    if geometry := _slot_note_geometry(h, p, view, grouped=grouped_slot):
                        diameter_meta.update(geometry)
                        label += _slot_direction(geometry["slot_angle_deg"])
                if shared_side_note:
                    label = f"两侧各 {label}"
                    diameter_meta["outside_view"] = True
                    if h.type == "simple":
                        diameter_meta["visible_hole_rim"] = h.drill
                if h.type == "tapped" and h.through and len(h.instances) > 1:
                    diameter_meta["outside_view"] = True
                if (p.base_type == "extrude" and h.type == "tapped" and h.through
                        and h.face == view and view in ("top", "bottom") and not h.csink
                        and h.thread_depth is not None and abs(h.thread_depth - h.depth) <= 1e-6):
                    # A full-depth tap is drawn on the minor-diameter opening,
                    # not the nominal thread circle or the coaxial exit.
                    diameter_meta["through_tap"] = True
                    diameter_meta["reverse_rims"] = [
                        dict(instance=i.index, center_mm=list(i.xyz), axis=list(i.normal), diameter_mm=h.drill)
                        for i in h.instances]
                if through_diameter is not None:
                    diameter_meta["through_diameter"] = {"mm": through_diameter, "count": len(h.instances),
                                                         "circular": bool(h.circular)}
                    diameter_meta["visible_hole_rim"] = through_diameter
                if h.cbore and view in HOLE_FACE_VIEWS[h.face]:
                    diameter_meta["visible_hole_rim"] = h.cbore[0] if view == HOLE_FACE_VIEW[h.face] else h.drill
                    if view != h.face:
                        diameter_meta["reverse_rims"] = reverse_rims(p, h, view)
                if (h.type == "tapped" and not h.through and h.face in ("left", "right", "front", "back")
                        and view == h.face and h.drill_point_depth
                        and (shared_side_note or h.pilot_depth_tolerance or h.thread_depth_tolerance
                             or paired_support_taps(p, h))):
                    diameter_meta["pilot_depth_note"] = True
                    diameter_meta["reverse_rims"] = [
                        dict(instance=i.index, center_mm=list(i.xyz), axis=list(i.normal), diameter_mm=h.drill)
                        for i in h.instances]
                    diameter_meta["visible_hole_rim"] = h.drill
                if h.type == "simple" and not h.through and view == HOLE_FACE_VIEW[h.face]:
                    diameter_meta["visible_hole_rim"] = h.drill
                if h.diameter_tolerance is not None and not h.csink and (
                    view == HOLE_FACE_VIEW[h.face] or h.through and view in HOLE_FACE_VIEWS[h.face]
                ):
                    diameter_meta["toleranced_diameter"] = {
                        "mm": h.drill, "count": len(h.instances), "deviations": h.diameter_tolerance,
                        "suffix": split_deviation(label)[-1],
                        "centers": [(vc(instance.xyz, ha), vc(instance.xyz, va)) for instance in h.instances],
                    }
                dims.append(Dim(view, "callout", None, None, label, h.name,
                                (vc(first.xyz, ha), vc(first.xyz, va)), diameter_meta or None))
        polygon_corners = {}
        virtual_ordinates = {}
        # 多边形外形（L 形、凸字形等）：顶点坐标进坐标尺寸，壁厚/台阶才有尺寸（总长、总宽另有总体尺寸）
        if p.base_type == "extrude" and p.profile is not None and p.profile.shape == "polygon" and "top" in vtypes:
            ha, va = VIEW_AXES["top"]
            origin = {ha: vrange(b, ha)[0], va: vrange(b, va)[0]}
            top_ = {ha: vrange(b, ha)[1], va: vrange(b, va)[1]}
            points = p.profile.data["points"]
            polygon_corners = _polygon_corner_finishes(p)
            for u, v_ in points:
                pt = {ha: vc((u, v_, b.zmax), ha), va: vc((u, v_, b.zmax), va)}
                _, tangencies = polygon_corners.get((u, v_), (None, ()))
                for index, ax in enumerate((ha, va)):
                    if abs(pt[ax] - top_[ax]) < 1e-6:
                        continue  # 最大值 = 总体尺寸
                    val = round(pt[ax] - origin[ax], 3)
                    witness = (pt[ha], pt[va])
                    if tangencies:
                        witness = next((q for q in tangencies if math.isclose(q[index], pt[ax], abs_tol=1e-7)), None)
                        if witness is None:
                            # The original intersection no longer exists. Retain its
                            # design ordinate as text on the finish, never as a pick.
                            virtual_ordinates.setdefault((u, v_), []).append((ax, val))
                            continue
                    ordinates.setdefault(("top", ax, val), Dim("top", "ordinate", ax, val, f"{val:g}",
                                                               f"ord:top.{ax}={val:g}", witness))
        root_arcs, wall_picks = _top_pocket_rounds(p)
        open_rect_cuts = {
            pk["name"] for pk in p.pockets
            if pk["face"] in ("top", "bottom") and pk["profile"].shape == "rect"
            and (pk["profile"].bbox2d[0] < b.xmin - 1e-6 or pk["profile"].bbox2d[1] > b.xmax + 1e-6
                 or pk["profile"].bbox2d[2] < b.ymin - 1e-6 or pk["profile"].bbox2d[3] > b.ymax + 1e-6)
        }
        # Blind circular seats have coincident top and floor projections.
        # Bind both center ordinates and callouts to the opening on the top plane.
        seat_rims = {}
        if (p.base_type == "extrude" and p.profile and p.profile.shape == "rect"
                and not (p.holes or p.bosses or p.finishes) and "top" in vtypes):
            for pk in p.pockets:
                pr = pk["profile"]
                if (pk["face"] == "top" and pr.shape == "circle" and not pk["through"]
                        and pk.get("at") is None and not pk.get("entry_flare")
                        and b.xmin < pr.bbox2d[0] < pr.bbox2d[1] < b.xmax
                        and b.ymin < pr.bbox2d[2] < pr.bbox2d[3] < b.ymax):
                    seat_rims[pk["name"]] = dict(center_mm=[*pr.data["center"], b.zmax],
                                                 axis=[0, 0, 1], diameter_mm=pr.data["diameter"])
        # 普通长圆通槽（整条在轮廓内、零件上没有沉槽或开口槽配套）：两端圆心进坐标尺寸。
        # 沉槽、开口槽另有专用标注，不在这里重复。
        slots = [pk for pk in p.pockets if pk["profile"].shape == "slot"]
        plain_slots = {pk["name"] for pk in slots} if all(
            pk["through"] and b.xmin < pk["profile"].bbox2d[0] and pk["profile"].bbox2d[1] < b.xmax
            and b.ymin < pk["profile"].bbox2d[2] and pk["profile"].bbox2d[3] < b.ymax for pk in slots) else set()
        # 型腔定位：矩形型腔左下角、圆形型腔圆心进坐标尺寸（大小在型腔标注里，不重复标）
        if "top" in vtypes and p.base_type in ("extrude", "cast"):
            ha, va = VIEW_AXES["top"]
            origin = {ha: vrange(b, ha)[0], va: vrange(b, va)[0]}
            for pk in p.pockets + p.bosses:  # 凸台同样定位
                if pk["name"] in open_rect_cuts:
                    continue
                if pk["face"] not in ("top", "bottom") or not (
                        pk["profile"].shape in ("rect", "circle") or pk["name"] in plain_slots):
                    continue
                pr = pk["profile"]
                if pr.shape == "slot":  # 长圆槽：两端圆心定位（斜槽只定中心，角度和长度写在槽标注里）
                    corners = _slot_locators(pr)
                else:
                    corners = [pr.data["center"] if pr.shape == "circle" else (pr.bbox2d[0], pr.bbox2d[2])]
                for (u, v_), ax in itertools.product(corners, (ha, va)):
                    pt = {ha: vc((u, v_, b.zmax), ha), va: vc((u, v_, b.zmax), va)}
                    val = round(pt[ax] - origin[ax], 3)
                    picks = wall_picks.get(pk["name"])
                    witness = picks[int(ax == va)] if picks else (pt[ha], pt[va])
                    rim = seat_rims.get(pk["name"])
                    extra = {"opening_rim": rim} if rim else None
                    if (pk["face"] == "top" and pr.shape == "rect" and val > 0
                            and any(q.get("entry_flare") and q["face"] == "top" for q in p.pockets)):
                        if wall := _flared_layout_witness(p, ax, pt[ax]):
                            witness, half_span = wall
                            extra = {"wall_half_span_mm": half_span}
                    ordinates.setdefault(("top", ax, val), Dim("top", "ordinate", ax, val, f"{val:g}",
                                                               f"ord:top.{ax}={val:g}", witness, extra))
        if ordinates:
            # A full-length groove has no end to locate. A lone zero in that
            # direction can be printed across the overall extension line.
            open_axes = {open_rect_pocket_axis(p.profile, pk) for pk in p.pockets
                         if pk["face"] == "top" and "width_tolerance" in pk}
            for view in {k[0] for k in ordinates}:
                ha, va = VIEW_AXES.get(view, ("x", "y"))
                lo = (vrange(b, ha)[0], vrange(b, va)[0])
                for ax in (ha, va):
                    if view == "top" and ax in open_axes and not any(
                            v == view and a == ax and val != 0 for v, a, val in ordinates):
                        ordinates.pop((view, ax, 0.0), None)
                        continue
                    ordinates.setdefault((view, ax, 0.0), Dim(view, "ordinate", ax, 0.0, "0", f"ord:{view}.{ax}=0", lo))
            dims += sorted(ordinates.values(), key=lambda d: (d.view, d.axis, d.value))
        shapes = shape_pockets(p)
        for pk in p.pockets:
            if "width_tolerance" in pk and "floor_thickness_tolerance" in pk:
                continue
            pr = pk["profile"]
            model_contour = pr.shape == "polygon" or pk["name"] in open_rect_cuts
            txt = ("槽" if pk.get("end_groove_axis") else f"轮廓{shapes[pk['name']][0]}" if pk["name"] in shapes
                   else "轮廓按模型" if model_contour
                   else f"Φ{pr.data['diameter']:g}" if pr.shape == "circle"
                   else _slot_size(pr) if pk["name"] in plain_slots
                   else blind if (blind := _blind_slot_text(p, pk))
                   else f"{pr.bbox2d[1] - pr.bbox2d[0]:g}×{pr.bbox2d[3] - pr.bbox2d[2]:g}")
            if "width_tolerance" in pk and open_rect_pocket_axis(p.profile, pk):
                txt = "通槽"
            if not pk["through"]:
                txt += f" 深{pk['depth']:g}"
            if pr.shape == "rect" and not model_contour and pr.data.get("corner_radius"):
                txt += f" 4×R{pr.data['corner_radius']:g}"
            if flare := pk.get("entry_flare"):
                txt += f" 入口深{flare['depth']:g} 单边外扩{flare['offset']:g}"
            pv = hole_view(pk["face"], vtypes) or views[0].type
            at_ = None
            annotations = {"outside_view": True} if model_contour else None
            groove_axis = open_rect_pocket_axis(p.profile, pk) if model_contour and not pk["through"] else None
            step_anchor = _open_step_side_anchor(pk, b, vtypes) if model_contour and pv != pk["face"] else None
            end_view = None
            if groove_axis and pv != pk["face"]:
                roles = ("right", "left") if groove_axis == "x" else ("front", "back")
                end_view = next((role for role in roles if role in vtypes), None)
            slot = _side_open_slot(pr, b, pv) if pv == pk["face"] else None
            if slot:
                txt, at_ = slot
                if not pk["through"]:
                    txt += f" 深{pk['depth']:g}"
                annotations = {"outside_view": True}
                if pv == "top":
                    annotations["shoulder_edge"] = True  # keep the root, not a rounded-away lip
            elif p.profile is not None and p.profile.shape == "rect" and (bevel := _side_bevel_callout(pk, b, pv)):
                txt, at_ = bevel
                annotations = {"outside_view": True, "shoulder_edge": True}
            elif pv == "front" and (ramp := _front_ramp_anchor(pk, b)):
                at_ = ramp
                annotations["shoulder_edge"] = True
            elif step_anchor:
                pv, at_ = step_anchor
                txt = f"台阶 深{pk['depth']:g}"
            elif end_view:
                pv = end_view
                pha, _ = VIEW_AXES[pv]
                x0, x1, y0, y1 = pr.bbox2d
                z = b.zmin + pk["depth"] / 2 if pk["face"] == "bottom" else b.zmax - pk["depth"] / 2
                at_, other = [(vc(point, pha), z) for point in ((x0, y0, z), (x1, y1, z))]
                annotations = {"outside_view": True, "alternate_anchors": [other]}
            elif pv in VIEW_AXES and pk["face"] in ("top", "bottom"):
                pha, pva = VIEW_AXES[pv]
                z_ = b.zmax if pk["face"] == "top" else b.zmin
                outline = pr.drawn()
                if pk["name"] in open_rect_cuts:
                    outline = [(min(max(x, b.xmin), b.xmax), min(max(y, b.ymin), b.ymax)) for x, y in outline]
                pts_ = [(vc((x, y, z_), pha), vc((x, y, z_), pva)) for x, y in outline]
                at_ = max(pts_, key=lambda q: q[0] + q[1])  # 型腔轮廓右上角（有圆角时在弧中点）
                if pk.get("entry_flare"):
                    annotations = {"outside_view": True}
                elif pv == "top" and (walls := _channel_walls(p, pk)):
                    at_ = walls[0]
                    annotations = {"shoulder_edge": True, "outside_view": True, "alternate_anchors": walls[1:]}
                elif pv == "top" and pk["name"] in wall_picks:
                    at_ = (wall_picks[pk["name"]][1][0], pr.bbox2d[3])
                    annotations = {"shoulder_edge": True, "alternate_anchors": [wall_picks[pk["name"]][1]]}
                elif pv == "top" and (notch := _corner_notch(p, pk)):
                    u, v, ox, oy = notch
                    # Only two of the four sketch sides remain in the part.
                    at_ = ((u + ox) / 2, v)
                    annotations = {"shoulder_edge": True, "alternate_anchors": [(u, (v + oy) / 2)]}
                elif (pv == pk["face"] == "top" and pk["through"] and pr.shape == "rect"
                      and not pr.data["corner_radius"] and b.xmin < pr.bbox2d[0] < pr.bbox2d[1] < b.xmax
                      and (pr.bbox2d[2] == b.ymin) != (pr.bbox2d[3] == b.ymax)
                      and b.ymin <= pr.bbox2d[2] < pr.bbox2d[3] <= b.ymax):
                    # The open side of a through notch has no edge in plan view.
                    at_ = (pr.data["center"][0], pr.bbox2d[3 if pr.bbox2d[2] == b.ymin else 2])
                    annotations = {"shoulder_edge": True, "outside_view": True}
                elif pv == "top" and pr.shape == "rect" and pr.bbox2d[2] == b.ymin and any(
                        math.isclose(x, pr.bbox2d[0], abs_tol=1e-7) and y == pr.bbox2d[3] for x, y, z in root_arcs):
                    at_ = (pr.bbox2d[0], pr.data["center"][1])
                    annotations = {"shoulder_edge": True, "outside_view": True}
                if pv == "top" and pr.shape == "polygon" and at_ in polygon_corners:
                    shoulder = _polygon_step_anchor(p.profile.outline, outline) if not pk["through"] else None
                    at_ = shoulder or polygon_corners[at_][0]
                    if shoulder:
                        annotations["shoulder_edge"] = True
            if pv == "top" and (step_label := end_step_leader(p, pk)):
                txt, at_ = step_label
                annotations = {"outside_view": True, "shoulder_edge": True}
            if pv == "top" and pk["name"] in seat_rims:
                annotations = {**(annotations or {}), "opening_rim": seat_rims[pk["name"]]}
            dims.append(Dim(pv, "callout", None, None, txt, pk["name"], at_, annotations))
        # One leader per visually distinct diameter. Identical circles at
        # different heights need individual labels. Retain all ordinates.
        families = {}
        if (len(p.bosses) > 1 and not p.pockets
                and all(b["face"] == "top" and b["profile"].shape == "circle" for b in p.bosses)
                and all(h.through for h in p.holes)):
            for boss in p.bosses:
                diameter = boss["profile"].data["diameter"]
                families.setdefault(diameter, []).append(boss)
        counts, skip = {}, set()
        for diameter, group in families.items():
            if (len(group) < 2 or any(h.drill == diameter for h in p.holes)
                    or len({(b["height"], b["z0"]) for b in group}) != 1):
                continue
            lead = max(group, key=lambda b: b["profile"].bbox2d[3]) if p.holes else group[0]
            counts[lead["name"]] = len(group)
            skip.update(b["name"] for b in group if b is not lead)
        for bs in p.bosses:
            if bs["name"] in skip:
                continue
            repeat_boss = counts.get(bs["name"])
            pr = bs["profile"]
            txt = (f"Φ{pr.data['diameter']:g}" if pr.shape == "circle" else
                   f"{pr.bbox2d[1] - pr.bbox2d[0]:g}×{pr.bbox2d[3] - pr.bbox2d[2]:g}") + f" 高{bs['height']:g}"
            if pr.shape == "rect" and pr.data.get("corner_radius"):
                txt += f" 4×R{pr.data['corner_radius']:g}"
            if repeat_boss:
                txt = f"{repeat_boss}×{txt}"
            pv = hole_view(bs["face"], vtypes) or views[0].type
            at_ = None
            if pv in VIEW_AXES:
                pha, pva = VIEW_AXES[pv]
                pts_ = [(vc((x, y, b.zmax), pha), vc((x, y, b.zmax), pva)) for x, y in pr.drawn()]
                at_ = (max(pts_, key=lambda q: q[1]) if repeat_boss and p.holes
                       else max(pts_, key=lambda q: q[0] + q[1]))
            # A single pin beside a group of feet needs the same silhouette
            # clearance, but must keep its own diameter and height.
            extra = None
            if repeat_boss or (counts and p.holes):
                extra = {"boss_count": repeat_boss or 1, "outside_view": bool(p.holes)}
                if not repeat_boss and pv == "top":
                    extra["pin_center"] = pr.data["center"]
                    if extra["pin_center"][0] > 0:
                        at_ = max(pts_, key=lambda q: q[1]-q[0])
            elif (pv == "top" and pr.shape == "circle" and p.profile and p.profile.shape == "rect"
                  and any(h.face == "top" and h.drill == pr.data["diameter"] for h in p.holes)):
                # A hole with the same drill diameter prevents grouping. Allow
                # room for the descending note on each individual support.
                extra = {"individual_boss": {"center": pr.data["center"], "diameter": pr.data["diameter"]}}
            dims.append(Dim(pv, "callout", None, None, txt, bs["name"], at_, extra))
        for f in p.finishes:
            if f["edges"] == "sheet_metal_free_corners":
                continue  # 适用于折弯两侧，自由角统一由技术要求说明。
            txt = f"C{f['size']:g}" if f["type"] == "chamfer" else f"R{f['size']:g}"
            fv = "front" if "front" in vtypes else views[0].type
            at_ = None
            annotations = None
            if (f["edges"] == "outer_vertical" and p.base_type == "extrude" and p.profile
                    and p.profile.shape == "rect" and not p.profile.data["corner_radius"] and "top" in vtypes):
                fv = "top"
                txt = f"4×{txt}"
                u0_, u1_, v0_, v1_ = p.profile.bbox2d
                offset = f["size"] / (2 if f["type"] == "chamfer" else 2 + math.sqrt(2))
                at_ = (u1_ - offset, v1_ - offset)
                annotations = {"outside_view": True, "alternate_anchors": [(u0_ + offset, v0_ + offset),
                                                                          (u1_ - offset, v0_ + offset),
                                                                          (u0_ + offset, v1_ - offset)]}
                if f["type"] == "chamfer":
                    annotations["corner_chamfer"] = dict(bounds_mm=p.profile.bbox2d, thickness_mm=p.thickness,
                                                         leg_mm=f["size"])
            elif (leader := plate_feature_leader(p, f, vtypes, VIEW_AXES)) is not None:
                fv, txt, at_, annotations = leader
            elif (leader := rect_chamfer_leader(p, f, vtypes, VIEW_AXES)) is not None:
                fv, txt, at_, annotations = leader
            elif (f["type"] == "chamfer" and f["edges"] == "points" and "front" in vtypes
                  and p.profile and p.profile.shape == "polygon" and not p.bosses
                  and all(x == b.xmin and z == b.zmax and any(
                      a == c == x and min(lo, hi) < y < max(lo, hi)
                      for (a, lo), (c, hi) in zip(p.profile.outline, p.profile.outline[1:] + p.profile.outline[:1]))
                          for x, y, z in f["edge_points"])):
                # The top view superimposes the upper bevel on lower edge rounds.
                # In front projection the diagonal has a distinct midpoint.
                fv = "front"
                at_ = (b.xmin + f["size"] / 2, b.zmax - f["size"] / 2)
                annotations = {"outside_view": True}
            elif f["edges"] == "points" and "top" in vtypes:
                fv = "top"
                anchors = [tuple(point[:2]) for point in f["edge_points"]]
                if p.profile and p.profile.shape == "rect" and not p.profile.data["corner_radius"]:
                    u0, u1, w0, w1 = p.profile.bbox2d
                    offset = f["size"] / (2 if f["type"] == "chamfer" else 2 + math.sqrt(2))
                    if len(anchors) > 1 and all(u in (u0, u1) and w in (w0, w1) for u, w in anchors):
                        txt = f"{len(anchors)}×{txt}"
                    anchors = [(u + (offset if u == u0 else -offset), w + (offset if w == w0 else -offset))
                               if u in (u0, u1) and w in (w0, w1) else (u, w) for u, w in anchors]
                elif polygon_corners and all(0 < z < p.thickness and (x, y) in polygon_corners
                                             for x, y, z in f["edge_points"]):
                    if len(anchors) > 1:
                        txt = f"{len(anchors)}×{txt}"
                    for axis in ("x", "y"):
                        values = sorted({val for point in anchors for ax, val in virtual_ordinates.get(point, ())
                                         if ax == axis and ("top", ax, val) not in ordinates})
                        if values:
                            txt += f" 理论交点{axis.upper()}=" + "、".join(f"{val:g}" for val in values)
                    anchors = [polygon_corners[point][0] for point in anchors]
                if f["type"] == "fillet" and p.profile:
                    rounded = [root_arcs.get(tuple(point)) or (polygon_corners.get(tuple(point[:2])) or (None,))[0]
                               or _pocket_round_anchor(p, point, f["size"])
                               or _open_seat_round(p, tuple(point[:2]), f["size"]) for point in f["edge_points"]]
                    if rounded and all(rounded):
                        anchors = rounded
                        if len(anchors) > 1 and not txt.startswith(f"{len(anchors)}×"):
                            txt = f"{len(anchors)}×{txt}"
                if (f.get("arc_count") == 2 and len(anchors) == 2 and anchors[0] == anchors[1]
                        and p.profile and p.profile.shape == "circle" and f["type"] == "chamfer"
                        and {q[2] for q in f["edge_points"]} == {b.zmin, b.zmax}):
                    center = p.profile.data["center"]
                    radius = p.profile.data["diameter"] / 2
                    if math.isclose(math.dist(center, anchors[0]), radius, abs_tol=1e-6):
                        txt = f"2×{txt}"
                        anchors = [(center[0] + radius * math.cos(math.radians(t)),
                                    center[1] + radius * math.sin(math.radians(t))) for t in range(15, 360, 30)]
                at_, *alternates = anchors
                annotations = {"alternate_anchors": alternates, "outside_view": True}
                if (polygon_corners and f["type"] == "chamfer" and len(f["edge_points"]) == 4
                        and not (p.pockets or p.bosses) and not f.get("arc_count")):
                    from ..view_dimensions import corner_edges

                    pts = [(x, y) for x, y, z in f["edge_points"] if 0 < z < p.thickness]
                    levels = sorted({y for x, y in pts})
                    if len(levels) == 2 and set(pts) == {(x, y) for x in (b.xmin, b.xmax) for y in levels}:
                        spec_ = dict(bounds_mm=(b.xmin, b.xmax, *levels), thickness_mm=p.thickness, leg_mm=f["size"])
                        expected = corner_edges(**spec_)
                        if all(any(math.dist(mid, [(a+c)/2 for a, c in zip(*edge)][:2]) < 1e-7
                                   for mid in [at_, *alternates]) for edge in expected):
                            annotations["corner_chamfer"] = spec_
            elif fv in VIEW_AXES:
                fha, fva = VIEW_AXES[fv]
                at_ = (vrange(b, fha)[1], vrange(b, fva)[1])  # 视图右上角棱边
                if p.profile is not None and p.thickness:  # 拉伸底座：指到底座本身的棱边（顶面有凸台时总高不是底座顶面）
                    u0_, u1_, v0_, v1_ = p.profile.bbox2d
                    z_ = {"top_outer": p.thickness, "bottom_outer": 0.0}.get(f["edges"], p.thickness / 2)
                    q3 = (u1_, (v0_ + v1_) / 2, z_)
                    at_ = (vc(q3, fha) if fha[-1] != "y" else vrange(b, fha)[1],
                           vc(q3, fva) if fva[-1] != "y" else vrange(b, fva)[1])
            dims.append(Dim(fv, "callout", None, None, txt, f["name"], at_, annotations))

    if spec.dimensions == "none":
        missing_views = set()
    else:
        dims += _precision_dims(p, views, vtypes, False)
        if p.tray:
            dims += _tray_hole_dimensions(p, vtypes, spec.hole_callouts)
        if "flat_pattern" in vtypes and p.flat_box:
            fu0, fu1, fv0, fv1 = p.flat_box
            dims.append(Dim("flat_pattern", "linear", "u", fu1 - fu0, f"{round(fu1 - fu0, 1):g}", "flat_w"))
            dims.append(Dim("flat_pattern", "linear", "v", fv1 - fv0, f"{round(fv1 - fv0, 1):g}", "flat_h"))
            for i, bd in enumerate(p.bends):  # 折弯线定位：自展开外轮廓起的基线尺寸（下料划线/折弯机挡料用）
                lo = fv0 if bd["flat_axis"] == "v" else fu0
                L = bd["flat_pos"] - lo
                dims.append(Dim("flat_pattern", "linear", "u" if bd["flat_axis"] != "v" else "v", L,
                                f"{round(L, 1):g}", f"flat_bend{i}", extra={"bend": i}))
            for i, bd in enumerate(p.bends):
                word = "上折" if bd["direction"] == "up" else "下折"
                # 写在折弯线中部：横、竖折弯线的说明分处各自中部，不在四角相撞
                at = ((fu0 + fu1) / 2, bd["flat_pos"]) if bd["flat_axis"] == "v" \
                    else (bd["flat_pos"], (fv0 + fv1) / 2)
                dims.append(Dim("flat_pattern", "callout", None, bd["angle"],
                                f"{word} {bd['angle']:g}° R{bd['radius']:g}", f"bend{i}", at))
    ht_rows, ht_view = ([], "") if spec.dimensions == "none" else _hole_table(
        dims, p, views, spec, table_view, slot_ordinates)
    if ht_rows:
        _group_disc_pocket_depths(dims, p)
    _group_recessed_slot_notes(dims, p)
    tray_pitch_dimension = bool(p.tray and spec.dimensions != "none"
                                and ("left" in vtypes or "flat_pattern" in vtypes)
                                and _tray_has_single_hole_pitch(p.tray))
    notes, tb = _notes_and_title(spec, p, sheet, scale, today, tray_pitch_dimension=tray_pitch_dimension)
    plan = DrawingPlan(p.name, "part", sheet, sheet_dimensions(sheet, spec.orientation), scale, spec.projection, views, dims, notes, tb,
                       parameterized_notes=any("[[=" in line for line in spec.notes),
                       flat_pattern=p.flat_pattern, frame_left_mm=frame_left_mm,
                       slot_grid=slot_grid,
                       required_slot_notes={d.ref: (d.view, d.text) for d in dims if "slot_angle_deg" in (d.extra or {})},
                       prefer_notes_left=bool((p.tray or slot_grid) and sheet == "A4"
                                              and spec.orientation == "landscape"))
    plan.hole_table, plan.hole_table_view = ht_rows, ht_view
    if not ht_rows and not (sheet == "A4" and spec.orientation == "landscape" and spec.scale != "auto"):
        center_views(plan.views, plan.sheet_size, right_column_bottom(plan) + 4, frame_left_mm)
        _balance_views(plan)
    if ht_rows:
        plan.hole_table_box = _place_table(plan, HOLE_TABLE_W, 5 * (len(ht_rows) + 1) + 8, preserve_views=preserve_views)
    plan.missing_views = sorted(missing_views)
    plan.extra_findings += view_infos
    plan.revisions = list(spec.revisions)
    if spec.datum_style != "template":
        for dim in plan.dims:
            if dim.kind == "datum":
                dim.extra = {**(dim.extra or {}), "datum_style": spec.datum_style}
    _plan_sections(plan, spec, p)
    if (not _cut_reserve and (lane := _cut_lane(plan, "top"))
            and any(d.view == "top" and d.axis == VIEW_AXES["top"][1] and (d.extra or {}).get("pitch")
                    for d in plan.dims)):
        top = next(v for v in plan.views if v.type == "top")
        if top.origin_on_sheet[0] - top.size_mm[0] / 2 < frame_left_mm + 28 + lane - 1e-6:
            return plan_part_drawing(spec, p, today, preserve_views=preserve_views, frame_left_mm=frame_left_mm,
                                     _notes_extra=_notes_extra, _ra_room=_ra_room, _cut_reserve=lane)
    _sample_channel_section(plan, p)
    _channel_print_targets(plan, spec, p)
    _pocket_ra_to_section(plan, p)
    if plan.sections:
        from ..section import cuts_off_stock_height

        clipped = {sec.view for sec in plan.sections if cuts_off_stock_height(sec)}
        sectioned = {sec.view for sec in plan.sections if sec.kind != "local"}
        # A width extension below the grooved face crosses the ordinate zero.
        # Use the intact end projection above it when a side cut leaves it free.
        if (spec.dimensions != "none" and groove_face == "top" and "front" in vtypes and "front" not in sectioned
                and p.profile and p.profile.shape == "rect" and not p.bosses
                and any(s.parent == "front" and s.view in {"left", "right"} for s in plan.sections)
                and any(d.view == "top" and d.kind == "ordinate" and d.axis == "x" for d in plan.dims)):
            for dim in plan.dims:
                if dim.view == "top" and dim.ref == "overall_x":
                    dim.view = "front"
        projections = [(v.type, axis) for v in plan.views if v.type not in sectioned for axis in VIEW_AXES.get(v.type, ())]
        for dim in plan.dims:
            if dim.view not in sectioned or dim.ref not in {"overall_x", "overall_y", "overall_z"}:
                continue
            # Avoid drawing a length extension through the top-view zero when
            # the full front section still has both complete stock ends.
            if (dim.view == "front" and dim.ref == "overall_x" and dim.view not in clipped
                    and _polygon_side_span(p, dim.view, dim.axis) and not (p.bosses or p.pockets)
                    and any(d.view == "top" and d.kind == "ordinate" and d.axis == "x" for d in plan.dims)
                    and any(sec.view == "front" and sec.kind == "full" and len(sec.path) == 1
                            and math.isclose(sec.path[0][0], b.xmin, abs_tol=1e-7)
                            and math.isclose(sec.path[0][1], b.xmax, abs_tol=1e-7) for sec in plan.sections)):
                dim.extra = {"verify_nominal": True}
                continue
            # The cut may expose no original vertices at the polygon's
            # extremes. Pick them in the uncut projection instead.
            if dim.view in clipped or _polygon_side_span(p, dim.view, dim.axis):
                replacement = next(((view, axis) for view, axis in projections if axis[-1] == dim.axis[-1]), None)
                if replacement is not None:
                    dim.view, dim.axis = replacement
                    dim.extra = {**(dim.extra or {}), "part_extent": True}
    _hole_ra_to_section(plan, p)
    if spec.dimensions != "none":
        if p.tray:
            _tray_formed_dimensions(plan, p)
        _open_groove_dims(plan, p)
        _edge_distances(plan, spec, p)
        _hole_midplane_offset(plan, spec, p)
        _layout_slot_grid(plan, p)
        _disc_keyway_sheet(plan, p, spec)
        _disc_center_dims(plan, p)  # 键槽尺寸先定：孔位尺寸列排在其尺寸线外侧
        pitch_dim_sheet(plan, p)
        ordinate_dim_sheet(plan, p)  # 坐标值位置先定，引出标注避开它们
        flat_dim_sheet(plan, p)  # 展开图尺寸/折弯说明先定，引出标注避开它们
        place_labels(plan, p.bbox, part=p)
        precision_sheet(plan, p)
        overall_dim_sheet(plan, p)
        _face_ra_slide(plan, p)
        _hole_ra_retry(plan, p)
        _hole_ra_section_leader(plan, p)
        _hole_datum_retry(plan, p)
        callout_retry(plan, p)
        _hub_w_retry(plan, p)
        _hub_t2_retry(plan, p)
        _plate_gtol_dx_retry(plan, p)
        if any(d.extra and d.extra.get("frame_dx") for d in plan.dims if d.kind == "gtol"):
            _face_ra_slide(plan, p)  # 框格左移后可能压到先排好的面 Ra：再让一次
        _ordinate_nudge_retry(plan, p)
    plan.ra_left_ok = False
    plan = _general_ra_retry(plan, p)
    if not preserve_views and not _ra_room and (spec.scale == "auto" or spec.sheet == "auto") and not _general_ra_free(plan):
        # "其余"粗糙度在标题栏附近（右侧栏）放不下：让出它的高度重排（缩小视图、视图让开右侧栏或换大一号图幅），
        # 不挪到图纸左侧（用户定）；重排后放得下且出图检查不更差才用
        p2 = plan_part_drawing(spec, p, today, frame_left_mm=frame_left_mm, _notes_extra=_notes_extra, _ra_room=_general_ra_room(plan))
        if _general_ra_free(p2) and _render_bad(p2, p) <= _render_bad(plan, p):
            plan = p2
    nxt = {"A4": "A3", "A3": "A2"}
    if p.base_type == "sheet_metal" and spec.sheet in (None, "auto") and plan.sheet in nxt and not preserve_views:
        # 钣金：展开图比同行视图高很多（或被轴测图挤到边列）时，上方尺寸行/折弯说明会出图框：出图检查不干净就换大一号
        b0 = _render_bad(plan, p)
        if b0:
            p2 = plan_part_drawing(spec.model_copy(update={"sheet": nxt[plan.sheet]}), p, today, frame_left_mm=frame_left_mm)
            if _render_bad(p2, p) < b0:
                return p2
    if not preserve_views and not _notes_extra and spec.sheet in (None, "auto") and plan.layout == "standard" \
            and plan.notes and plan.sheet_size[0] < plan.sheet_size[1] and p.base_type not in ("sheet_metal", "weldment_body"):
        # 竖放图幅：技术要求只能写在全宽标题栏上方，视图（含尺寸带）仍压到它：多让出 20/40 mm 重排（常换成横放 A3，
        # 技术要求移到标题栏左方），严格变好才用
        from ..render_svg import render
        try:
            _, out = render(plan, p)
            hit = any(n_ in str(out["crossings"]) + str(out["collisions"]) for n_ in plan.notes)
        except Exception:  # noqa: BLE001
            hit = False
        if hit:
            b0 = _render_bad(plan, p)
            for ex_ in (20.0, 40.0):
                p2 = plan_part_drawing(spec, p, today, frame_left_mm=frame_left_mm, _notes_extra=ex_)
                b2 = _render_bad(p2, p)
                if b2 < b0:
                    plan, b0 = p2, b2
                    if b0 == 0:
                        break
    if spec.face_notes and not plan.face_notes:
        _plan_face_notes(plan, spec, p)
    plan = _overall_limits(plan, spec)
    _retry_plate_tags(plan, p)
    return plan


def plan_weldment_drawing(spec: DrawingSpec, p: ResolvedPart, today: date | None = None) -> DrawingPlan:
    """焊接件图：通用视图 + 孔标注（复用零件规划），加杆件位置尺寸、焊缝符号、切割清单与序号。"""
    plan = plan_part_drawing(spec, _as_body(p), today)
    plan.layout = "weldment"
    plan.cut_list = [dict(r) for r in p.cut_list]
    # 相同规格的板上孔（如 4 块地脚板各 1 孔）合并为一处标注 "4×Φ14 通"
    holes = {h.name: h for h in p.holes}
    groups: dict[tuple[str, str], list[Dim]] = {}
    for d in plan.dims:
        if d.kind == "callout" and d.ref in holes:
            h = holes[d.ref]
            base = re.sub(r"^\d+×", "", with_deviations(h.callout) if spec.fit_deviations else h.callout)
            groups.setdefault((d.view, base), []).append(d)
    drop = set()
    for (_, base), ds in groups.items():
        if len(ds) > 1:
            n = sum(len(holes[d.ref].instances) for d in ds)
            ds[0].text = f"{n}×{base}"
            ds[0].ref = "+".join(d.ref for d in ds)
            drop.update(id(d) for d in ds[1:])
    plan.dims = [d for d in plan.dims if id(d) not in drop]
    views = [v for v in plan.views if v.type in VIEW_AXES]
    if spec.dimensions == "none" or not views:
        return plan
    main = views[0]
    ha, va = VIEW_AXES[main.type]
    b = p.bbox
    have = {d.ref for d in plan.dims}
    # 杆件位置：主视图上水平杆件的顶面高度、竖直杆件的外侧位置（坐标尺寸，基准为视图左下角）
    lo = {ha: vrange(b, ha)[0], va: vrange(b, va)[0]}
    for body in p.weld_bodies:
        if body["kind"] != "member":
            continue
        bb = Box(*body["box"])
        for ax in (ha, va):
            if body["axis"] == ax[-1]:
                continue  # 杆件沿该轴：长度由切割清单给出
            u0, u1 = vrange(bb, ax)
            val = round(u1 - lo[ax], 3) if ax == va else round(u0 - lo[ax], 3)
            ref = f"ord:{main.type}.{ax}={val:g}"
            if ref in have or val <= 0:
                continue
            at_u = (vrange(bb, ha)[0] + vrange(bb, ha)[1]) / 2 if ax == va else u0
            at_w = u1 if ax == va else (vrange(bb, va)[0] + vrange(bb, va)[1]) / 2
            plan.dims.append(Dim(main.type, "ordinate", ax, val, f"{val:g}", ref, (at_u, at_w)))
            have.add(ref)
    for ax in (ha, va):
        ref = f"ord:{main.type}.{ax}=0"
        if ref not in have:
            plan.dims.append(Dim(main.type, "ordinate", ax, 0.0, "0", ref, (lo[ha], lo[va])))
    ordinate_dim_sheet(plan, p)
    # 焊缝符号：每种（焊脚, 形式）在主视图上标一处代表焊缝，注明处数；其余见技术要求
    groups: dict[tuple[float, str], list[dict[str, Any]]] = {}
    for w in p.welds:
        groups.setdefault((w["size"], w["type"]), []).append(w)
    used: list[tuple[float, float]] = []
    span = max(_extent(b, ha), _extent(b, va))
    for (k, kind), ws in sorted(groups.items()):
        def score(x):  # 离已标的焊缝符号尽量远，其次靠上、靠左
            c = (vc(x["center"], ha), vc(x["center"], va))
            far = min((math.dist(c, u) for u in used), default=span)
            return (round(far / span * 4), c[1], -c[0])
        w = max(ws, key=score)
        used.append((vc(w["center"], ha), vc(w["center"], va)))
        sx, sy = _project(main, p, tuple(w["center"]))
        plan.dims.append(Dim(main.type, "weld", None, k, f"K{k:g}", f"weld:K{k:g}:{kind}",
                             (vc(w["center"], ha), vc(w["center"], va)),
                             {"symbol": "fillet", "size": k, "all_around": kind == "all_around",
                              "both_sides": kind == "two_sides", "count": len(ws),
                              "process": p.weld_options.get("process", "135"),
                              "welds": [x["id"] for x in ws],
                              "sheet_at": (round(sx, 2), round(sy, 2)),
                              "sheet_pos": (round(sx + 10, 2), round(sy + 12, 2))}))
    # 切割清单序号：与装配图相同的排布规则（主视图四周、顺时针编号），切割清单序号随之重排
    from types import SimpleNamespace as NS
    shim = NS(bbox=p.bbox, instances=[NS(id=x["name"], world_bbox=Box(*x["box"])) for x in p.weld_bodies])
    rows = [{"item": r["item"], "part_no": r["spec"], "instances": list(r["bodies"]), "_r": r} for r in plan.cut_list]
    # 序号避开主视图总体尺寸数字（左侧竖直尺寸在 vx0−10，下方水平尺寸在 vy0−10 或坐标尺寸带外 vy0−22）
    mcx, mcy = main.origin_on_sheet
    mw, mh = main.size_mm
    vx0, vy0 = mcx - mw / 2, mcy - mh / 2
    tw_h, tw_v = text_width(f"{_extent(b, ha):g}", 3.5), text_width(f"{_extent(b, va):g}", 3.5)
    avoid = [(vx0 - 15, mcy - tw_v / 2 - 1, vx0 - 9, mcy + tw_v / 2 + 1)]
    avoid += [(mcx - tw_h / 2 - 1, vy0 - yy - 1, mcx + tw_h / 2 + 1, vy0 - yy + 5) for yy in (10, 22)]
    rows, plan.balloons = layout_balloons(rows, shim, main, plan.sheet_size, avoid=avoid, avoid_part_crossings=False,
                                         frame_left_mm=plan.frame_left_mm)
    for r in rows:
        r["_r"]["item"] = r["item"]
    plan.cut_list.sort(key=lambda r: r["item"])
    _place_weld_symbols(plan, main)
    # 孔标注合并、切割清单与焊缝符号加入后重新排布引出标注，避开序号和焊缝符号
    reserved = [(b_["pos"][0] - 6, b_["pos"][1] - 6, b_["pos"][0] + 6, b_["pos"][1] + 6) for b_ in plan.balloons if "pos" in b_]
    reserved += [weld_symbol_box(d.extra["sheet_at"], d.extra["sheet_pos"]) for d in plan.dims if d.kind == "weld"]
    place_labels(plan, p.bbox, reserved, part=p)
    precision_sheet(plan, p)
    return plan


WELD_SYM_W = 36.0  # 焊缝符号基准线 26 + 尾部方法代号


def weld_symbol_box(at, pos) -> tuple[float, float, float, float]:
    """焊缝符号（基准线 + 文字 + 尾部）的图纸占位，与 render_svg._weld_symbol 一致。"""
    return (pos[0] - 2, pos[1] - 4.8, pos[0] + WELD_SYM_W, pos[1] + 4.6)


def _place_weld_symbols(plan: "DrawingPlan", main: "ViewPlan") -> None:
    """焊缝符号定位：在焊缝点四周的候选位置中选一个——不压序号圆、序号引线、别的焊缝符号；
    其次避开主视图及其尺寸带（左/下 30 mm、右 16 mm），再其次离焊缝点近。"""
    cx, cy = main.origin_on_sheet
    vw, vh = main.size_mm
    W, H = plan.sheet_size
    view_box = (cx - vw / 2 - 30, cy - vh / 2 - 30, cx + vw / 2 + 16, cy + vh / 2 + 2)
    others = []  # 各视图本体（含主视图；压上即硬冲突）
    for v in plan.views:
        ox, oy = v.origin_on_sheet
        ow, oh = v.size_mm
        others.append((ox - ow / 2 - 1, oy - oh / 2 - 1, ox + ow / 2 + 1, oy + oh / 2 + 1))
    balls = [(b["pos"][0] - 6, b["pos"][1] - 6, b["pos"][0] + 6, b["pos"][1] + 6) for b in plan.balloons if "pos" in b]
    leads = [(b["anchor"], b["pos"]) for b in plan.balloons if "pos" in b and "anchor" in b]
    taken: list = []
    wleads: list = []
    for d in plan.dims:
        if d.kind != "weld" or "sheet_at" not in (d.extra or {}):
            continue
        ax, ay = d.extra["sheet_at"]
        best = None
        cands = [(ax + dx, ay + dy) for dx in (10, 16, 24, 34, 46, -10 - WELD_SYM_W, -16 - WELD_SYM_W, -26 - WELD_SYM_W)
                 for dy in (12, 18, 26, 34, 42, 52, 62, -12, -18, -26, -34, -42, -52)]
        # 大视图里焊缝点四周都是构件：引到主视图外（上/下/左/右，逐行外推）
        t_, b_, l_, r_ = cy + vh / 2, cy - vh / 2, cx - vw / 2, cx + vw / 2
        for k in range(8):
            for dx in (10, -10 - WELD_SYM_W, 24, -24 - WELD_SYM_W, 46, -46 - WELD_SYM_W):
                cands += [(ax + dx, t_ + 8 + 9 * k), (ax + dx, b_ - 34 - 9 * k)]
            for dy in (8, -8, 18, -18, 30, -30):
                cands += [(r_ + 22 + 12 * k, ay + dy), (l_ - 34 - WELD_SYM_W - 12 * k, ay + dy)]
        for v in plan.views:  # 主视图四周都挤：放到别的视图外沿（右侧、上方）
            ox, oy = v.origin_on_sheet
            ow, oh = v.size_mm
            cands += [(ox + ow / 2 + 6, ay + dy) for dy in (0, 10, -10, 20, -20, 35, -35)]
            cands += [(ax + dx, oy + oh / 2 + 8) for dx in (10, 40, 80, -46, -90)]
        for pos in cands:
                dx, dy = pos[0] - ax, pos[1] - ay
                bx = weld_symbol_box((ax, ay), pos)
                if bx[0] < MARGIN + 2 or bx[2] > W - MARGIN - 2 or bx[1] < MARGIN + 2 or bx[3] > H - MARGIN - 2:
                    continue
                hard = sum(_box_hit(bx, o) > 0 for o in balls + taken + others)
                hard += sum(_seg_box(p1, p2, bx) for p1, p2 in leads)
                hard += sum(_seg_box((ax, ay), pos, o) for o in balls + taken)
                hard += sum(_seg_box(p1, p2, bx) for p1, p2 in wleads)  # 已放焊缝符号的引线不穿本符号
                L_ = math.hypot(dx, dy) or 1.0  # 引线不穿本符号左端上下的焊脚文字（K3）
                q_ = (pos[0] - dx / L_ * 1.2, pos[1] - dy / L_ * 1.2)
                hard += sum(_seg_box((ax, ay), q_, tb) for tb in ((pos[0] + 0.3, pos[1] + 0.6, pos[0] + 6, pos[1] + 4.4),
                                                                (pos[0] + 0.3, pos[1] - 4.4, pos[0] + 6, pos[1] - 0.6)))
                soft = _box_hit(bx, view_box) > 0
                key = (hard, soft, abs(dx) + abs(dy))
                if best is None or key < best[0]:
                    best = (key, pos, bx)
        if best is not None:
            d.extra["sheet_pos"] = (round(best[1][0], 2), round(best[1][1], 2))
            taken.append(best[2])
            wleads.append(((ax, ay), best[1]))
