"""出图规划（与 CAD 无关）：把"工程师出图时的决定"程序化。

输入 DrawingSpec + 解析后的零件/装配，输出 DrawingPlan：图幅、比例、视图布局、
尺寸方案（总体尺寸 + 孔坐标尺寸 + 孔标注）、技术要求、标题栏、明细表。
适配器只负责把 DrawingPlan 渲染成原生工程图（SW .SLDDRW / Creo .drw），
并在渲染后由 check_drawing 校验"该标的都标了"。

按职责分模块；这里转出全部顶层名字，外部仍用 `cadmcp.detailing.X`。
要替换（monkeypatch）某个函数，须打在调用方所在的子模块上，改包上的同名属性对内部调用不起作用。"""
# ruff: noqa: F401
from __future__ import annotations

import math
import re
import dataclasses
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from unicodedata import normalize
from ..errors import SPEC_INVALID, CadError
from ..chamfer_leader import end_step_leader, plate_feature_leader, rect_chamfer_leader
from ..expr import evaluate
from .. import general_tolerances
from ..ir.assembly_resolve import ResolvedAssembly
from ..ir.counterbore_channels import counterbore_channels, side_channel_exit
from ..ir.drawing import DrawingSpec, SectionSpec, SHEETS, sheet_dimensions, view_paper_bounds, view_paper_overflow
from ..drill_walls import paired_support_taps
from ..ir.resolve import (
    Box, ResolvedPart, face_point, open_rect_edge_step, open_rect_pocket_axis, polygon_fillet_geometry,
    sheet_metal_open_section,)
from .base import (
    _as_body, bom_above_h, bom_above_rows, BOM_ROW_H, check_revision_table, check_through_hole_callouts, Dim,
    drawing_mass_label, DrawingPlan, DrawingRevisionPlan, equally_spaced_on_circle, _extent, HOLE_FACE_VIEW,
    HOLE_FACE_VIEWS, hole_view, ISO_FACTOR, MARGIN, MIN_FEATURE_ON_PAPER, MIN_FILL, parse_through_hole_callout,
    pilot_note_plan, PRIMARY_SCALES, _project, REV_COLUMNS, REV_MAX_ROWS, rev_stacked, REV_W, reverse_callout_rim,
    reverse_rims, revision_rows, revision_table_origin, scale_label, SCALES, _slot_direction, _slot_note_geometry,
    slot_note_plan, _tbh, _THROUGH_HOLE_NOTE, TITLE_BLOCK_H, title_h, vc, VIEW_AXES, _view_box, ViewPlan, vrange,)
from .geometry import (
    _box_hit, DEV_GAP, DEV_RATIO, _DEV_RE, dim_line_overlaps, FACE_AXIS, _flip_hole_roughness, LABEL_H,
    _leader_enters_box, leader_segments, _leaders_cross, ordinate_layout, _plain_w, _ra_box, ra_reach, _seg_box,
    _seg_cross, _seg_point_dist, _seg_through, split_deviation, spread_1d, text_width, _tw, _uv_sheet, view_overlaps,)
from .views import (
    _assign_cells, CELLS, _choose, _fill, _fits, GAP, _grid, _grid_spans, _layout, NOTES_H, _open_step_side_anchor,
    PaperMM, prune_default_views, RIGHT_COL_W, _view_size,)
from .notes import (
    _channel_print_targets, _dedupe_notes, _FIT_RE, _notes_and_title, _paired_mouth_notes, _paired_mouths,
    parameter_notes, tol_text, with_deviations,)
from .shaft_common import (
    bore_radius_at, bore_steps, BREAK_GAP, circlip_crowded, cross_hole_zone, _cross_pen, detail_geom, DETAIL_SCALES,
    detail_sheet, DIA_AXIS_GAP, _dia_text, dia_text_center, draw_elbow_fcf, _flank_ra_w, GTOL_ROW, GTOL_ROW_GAP,
    hub_keyway_symmetry_extra, _label_row_spans, _lay_x0, _leader_outside_shaft, _part_memo, RA_ON_DIM_GAP,
    ra_on_dim_len, ROMAN, _segs_cross, shaft_breaks, _shaft_dia_label, shaft_open_step, shaft_step_up_z, shaft_sx,
    shaft_text_room, shaft_view_width, split_std_ref, _step_bounds, TRACK_DY, unbreak_z,)
from .shaft_placement import (
    _bore_anchor, bore_dia_leader, bore_dia_overflow, bore_dia_place, _bore_spline_callout,
    continuous_shaft_axis_layout, _cut_z_clear, _flank_ext_cands, flank_inside_reserve, _flank_zone,
    _gear_flank_ext_sheet, gear_flank_ra_z, gear_flank_ra_zone, _LAYOUT_CACHE, plan_shaft_drawing, shaft_axis_gaps,
    shaft_axis_segments, shaft_bottom_obstacles, shaft_cut_z, shaft_datum_frac, _shaft_dia_axis_break,
    shaft_dia_axis_break, shaft_dia_blocked, _shaft_dia_choice, _shaft_dia_choice_, _shaft_dia_overflow,
    shaft_dia_overflow, shaft_dia_place, shaft_dia_text_box, shaft_dia_text_ym, shaft_dia_z, shaft_gtol_crowded,
    shaft_gtol_frac, shaft_gtol_fracs, _shaft_gtol_layout, shaft_gtol_layout, _shaft_has_table,
    shaft_short_seat_crowded, shaft_top_obstacles, shoulder_gtol_geom, _Z,)
from .precision import _face_anchor, _face_gaps, FACE_N3, OPPOSITE, _precision_dims, _SLOT
from .labels import _best_label, place_labels, _pocket_ra_position, precision_sheet
from .sheet_space import (
    _annot_boxes, _balance_moves, _balance_views, dim_text_pos, _fit_iso_beside_column, _gear_table_place,
    _general_ra_free, _general_ra_retry, _general_ra_room, general_roughness_at, GR_H, GR_SYMBOL_X, GR_W,
    gtol_frame_pos, HOLE_TABLE_MIN, HOLE_TABLE_ORD, HOLE_TABLE_W, notes_box, notes_col_h, notes_low, notes_origin,
    _notes_place, notes_x, _place_table, right_column_bottom,)
from .bom import (
    _bom_base_y, bom_capacity_above, bom_capacity_left, BOM_COLS, bom_display, bom_left_box, _bom_left_y0, BOM_PAGE,
    BOM_PAGE_ROWS, bom_pages, bom_segments, bom_sheet_count, BOM_W, choose_bom_layout, sheet_label,)
from .balloons import (
    _assign_balloon_slots, balloon_edge_anchor, BALLOON_GAP, BALLOON_OFF, BALLOON_R, BALLOON_RING,
    _balloon_separation, balloon_view_type, _balloons_bad, choose_balloon_view, _clear_dim_lines, DIM_LINE_COST,
    layout_balloons, _repair_grazes, _slot_clear, _solve_balloon_slots,)
from .plate_features import (
    _centered_slot_grid, _channel_walls, _corner_notch, _edge_distances, _flared_layout_witness, _front_ramp_anchor,
    _group_disc_pocket_depths, _group_recessed_slot_notes, _hole_midplane_offset, _layout_slot_grid, _notch_tap_entry,
    _open_seat_pick, _open_seat_round, _opposite_table_view, _paired_blind_taps, _plan_face_notes,
    _pocket_round_anchor, _polygon_corner_finishes, _polygon_side_span, _polygon_step_anchor, _sample_channel_section,
    _side_bevel_callout, _side_open_slot, _top_pocket_rounds, _tray_end_hole_section, _tray_formed_dimensions,
    _tray_has_single_hole_pitch, _tray_hole_dimensions, _window_corner_arcs,)
from .holes import (
    _cut_lane, _CUT_LANE_MM, _hole_ra_section_leader, _hole_ra_to_section, _hole_table, pitch_dim_sheet,
    _plan_sections, _pocket_ra_to_section, _regular_row, retain_hole_table_tags, _space_disc_tags,)
from .hubs import (
    _disc_center_dims, disc_hub_keyway, _disc_keyway_sheet, _flange_hole_dims, flange_hole_sheet, hub_keyway_dims,
    _hub_t2_retry, _hub_w_retry, _ord_shared, _plate_gtol_dx_retry,)
from .shaft_leaders import dia_leader_cands, _gear_flank_leader, _shaft_dia_leader
from .shaft_dodge import (
    _section_t_left, _shaft_dia_lift, _shaft_gear_lines, _shaft_gtol_leader_dodge, _shaft_label_rows,
    _shaft_leader_dodge_nums, _shaft_num_dodge, _shaft_num_dodge_datum, _shaft_num_dodge_leaders,
    _shaft_num_dodge_vlines, _shaft_ra_on_dim, _shaft_section_dim_sheet, _shaft_short_num_frame,
    _shaft_short_text_side, _shaft_top_num_clear, _xh_callout_flip,)
from .shaft_sheet import shaft_dim_coords, shaft_dim_sheet, _shaft_finish_dims
from .shaft_retries import (
    _detail_label_retry, _num_leader_joint, _num_pair_push, _shaft_bore_ra_retry, _shaft_cut_retry,
    _shaft_label_retry, _shaft_num_collision_retry, _shaft_step_ra_leader,)
from .shaft_frame_retries import (
    _cut_off_leaders, _detail_plan, _detail_shift_retry, _detail_title_retry, _frame_leader_move,
    _shaft_elbow_frame_retry, _shaft_frame_clear_leader, _shaft_frame_leader_retry, _shaft_frame_retry,
    _shaft_gtol_frame_dx,)
from .shaft_plan import _plan_shaft, _plan_shaft_drawing, _shaft_finish, _shaft_hits_notes
from .part_retries import (
    callout_retry, _face_ra_leader, _face_ra_slide, _hole_datum_retry, _hole_ra_retry, _overall_limits, _render_bad,
    _retry_plate_tags,)
from .dim_sheets import (
    baseline_dim_positions, _bend_note, flat_dim_sheet, local_section_sheet, _open_groove_dims, ordinate_dim_sheet,
    _ordinate_nudge_retry, overall_dim_sheet, _overall_horizontal_y, radial_dim_positions, _step_pick_height,)
from .assembly import (
    asm_axes, asm_notes, asm_section_regions, _assembly_rim_dims, _fit_dims, fit_dims, _fit_text_box,
    gear_pitch_lines, install_dims, _panel_outlines, plan_asm_section, _plan_assembly, plan_assembly_drawing,
    _push_overall_past_fits, _radial_in_plane, _rect_minus,)
from .part import _place_weld_symbols, plan_part_drawing, plan_weldment_drawing, WELD_SYM_W, weld_symbol_box
from .check import _bom_readback_issue, check_bom_association, check_drawing, check_weldment_drawing
