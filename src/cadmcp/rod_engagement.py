"""Bound two threaded interfaces sharing one piston rod. All dimensions are axial mm."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import DrawingSpec
from .ir.common import Strict
from .learn.guide_travel import GuideReadback
from .learn.step_pair import _bounds, _common, _volume
from .locknut_access import LocknutAccess
from .rod_probe import _nose_profile
from .standards import ext_thread
from .traverse_trial import EPS, _walls

Positive = Annotated[float, Field(gt=0, le=1e4, allow_inf_nan=False)]
Loss = Annotated[float, Field(ge=0, le=1e4, allow_inf_nan=False)]


class EngagementCase(Strict):
    basis: Label
    projection_error_mm: Loss
    tip_loss_mm: Loss
    root_loss_mm: Loss
    plate_entry_loss_mm: Loss
    plate_bottom_loss_mm: Loss
    nut_front_loss_mm: Loss
    nut_back_loss_mm: Loss
    minimum_plate_mm: Positive
    minimum_nut_mm: Positive


class SettingEnd(Strict):
    cylinder: RouteExport
    readback: GuideReadback | None = None


class RodSetting(Strict):
    basis: Label
    assembly_no: Label
    low: SettingEnd | None = None
    high: SettingEnd | None = None
    locknut_access: LocknutAccess | None = None


class RodEngagement(Strict):
    basis: Label
    rod_thread: Label
    nut_thread: Label
    external_length_mm: Positive
    nut_height_mm: Positive
    cases: dict[Label, EngagementCase] = Field(min_length=1, max_length=24)
    drawing_scale: float = Field(gt=0, le=10)
    iso_scale: float = Field(gt=0, le=10)
    balloon_view: Label = "front"
    setting: RodSetting | None = None

    @model_validator(mode="after")
    def validate_threads(self):
        import re

        for size in (self.rod_thread, self.nut_thread):
            if not re.fullmatch(r"M[1-9]\d?(?:\.\d+)?[x×X]\d+(?:\.\d+)?", size):
                raise ValueError("give explicit metric rod and nut pitches")
            d, pitch, *_ = ext_thread(size)
            if not 0 < pitch < d/2:
                raise ValueError("invalid rod or nut pitch")
        if self.balloon_view not in ("auto", "front", "top", "left", "iso"):
            raise ValueError("choose a displayed view")
        return self


def _full_diameter_limit(rod, entry, projection, diameter, tip_loss, length):
    """First deficit relative to an ideal cylindrical shank, measured back from its tip."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer

    from .learn.step_access import _cylinder

    x, y, z = entry
    tip = x+projection
    if length <= tip_loss:
        raise ValueError("external length does not reach the full diameter")
    cylinder = _cylinder((tip, y, z), (-1, 0, 0), diameter/2, tip_loss, length)
    cut = BRepAlgoAPI_Cut(cylinder, rod)
    if not cut.IsDone() or cut.Shape().IsNull() or not BRepCheck_Analyzer(cut.Shape()).IsValid():
        raise ValueError("cannot determine rod material loss")
    missing = _volume(cut.Shape())
    if abs(_volume(cylinder)-missing-_common(cylinder, rod)) > EPS:
        raise ValueError("inconsistent rod material partition")
    boundary = length if missing <= EPS else tip-_bounds(cut.Shape())[1][0]
    if not tip_loss < boundary <= length+EPS:
        raise ValueError("cannot locate a full rod segment")
    return min(boundary, length)


def _evaluate(case, g):
    # In the nut face frame the external interval is [p-root, p-tip]. Plate is positive X.
    p, err = g["projection_mm"], case.projection_error_mm
    tip = max(g["tip_loss_mm"], case.tip_loss_mm)
    root = min(g["full_diameter_limit_mm"], g["external_length_mm"]-case.root_loss_mm)
    plate = (case.plate_entry_loss_mm, g["tap_mm"]-case.plate_bottom_loss_mm)
    nut = (max(-g["nut_height_mm"]+case.nut_back_loss_mm, g["nut_wall_mm"][0]),
           min(-case.nut_front_loss_mm, g["nut_wall_mm"][1]))
    issues, rows = [], {}
    low, high = err, g["tap_mm"]-g["minimum_reserve_mm"]-err
    if root <= tip:
        issues.append("no_external_interval")
    for name, (start, end), need in (("plate", plate, case.minimum_plate_mm), ("nut", nut, case.minimum_nut_mm)):
        # Overlap is the positive part of a concave piecewise linear function.
        # Its minimum on a closed interval is attained at an endpoint.
        spans = [max(0., min(end, x-tip)-max(start, x-root)) for x in (p-err, p+err)]
        worst = min(spans)
        possible = min(end-start, root-tip) >= need-1e-9
        lo, hi = start+need+tip+err, end+root-need-err
        low, high = max(low, lo), min(high, hi)
        rows[name] = dict(interval_mm=[start, end], endpoint_lengths_mm=spans, lower_mm=worst,
                          pitch_lengths=worst/g["pitch_mm"], minimum_mm=need, margin_mm=worst-need,
                          projection_window_mm=[lo, hi] if possible and lo <= hi else None)
        if not possible:
            issues.append(name+"_span_too_short")
        if worst < need-1e-9:
            issues.append(name+"_engagement")
    if p+err > g["tap_mm"]-g["minimum_reserve_mm"]+1e-9:
        issues.append("tap_end_reserve")
    window = [low, high] if low <= high and all(r["projection_window_mm"] for r in rows.values()) else None
    if not window:
        issues.append("no_common_projection")
    return dict(basis=case.basis, projection_range_mm=[p-err, p+err], external_from_tip_mm=[tip, root],
                interfaces=rows, projection_window_mm=window, issues=issues,
                current_meets_case=not issues, status="hold")


def _shared_window(cases):
    """Intersect nominal settings across all cases, without moving the nut or the pickup datums."""
    windows = [case["projection_window_mm"] for case in cases.values()]
    if not windows or any(w is None for w in windows):
        return None
    low, high = max(w[0] for w in windows), min(w[1] for w in windows)
    if low > high:
        return None
    return dict(range_mm=[low, high], width_mm=high-low, single_setting=high-low <= 1e-9,
                requires_new_layout_check=True)


def _sheet(q, row, g, revision, conflicts):
    cap = row["readback"]
    return DrawingSpec(
        model=row["assembly"]["name"], sheet="A2", scale=q.drawing_scale, projection="first_angle",
        views=[dict(type=t) for t in ("front", "top", "left")]+[dict(type="iso", scale=q.iso_scale)],
        sections="none", bom_table=True, balloons=True, balloon_view=q.balloon_view,
        title_block=dict(designer="AI", revision=revision),
        notes=["仅作端位试装，禁止加工、采购或运行。",
               f"工作位置 {row['offset_mm']:g} mm，螺母贴推板，杆端伸入 {g['projection_mm']:.3f} mm。",
               f"杆端与推板模型重叠 {cap['drive_bridge_mm3']:.4f} 立方毫米，保留待核。",
               "螺纹或装配证据冲突，暂停选型。" if conflicts else
               f"杆端按 {q.rod_thread} 试算，实物螺距和有效旋合另验。",
               "螺母两端倒角和杆端不完整牙均须扣除。",
               "紧固件及止挡未装，锁紧、偏载与工具空间另核。"]).model_dump(mode="json")


def check_engagement(q, bridge, plan, rod, nut, axis_yz):
    if not all(row["readback"] for row in plan["ends"].values()):
        raise ValueError("rod engagement requires original end captures")
    d, pitch, *_ = ext_thread(bridge.rod_thread)
    issues = []
    for name, designation in (("rod", q.rod_thread), ("nut", q.nut_thread)):
        if ext_thread(designation)[:2] != (d, pitch):
            issues.append(name+"_thread_mismatch")
    lo, hi = _bounds(nut)
    x = round(hi[0], 6)
    height = round(hi[0]-lo[0], 6)
    walls = _walls(nut, 0)
    if len(walls) != 1 or math.dist(walls[0][:2], axis_yz) > EPS:
        raise ValueError("require one concentric locknut bore")
    _, _, bore, start, end = walls[0]
    if not (0 < bore < d and lo[0]-EPS <= start < end <= x+EPS):
        raise ValueError("invalid locknut bore or axial extent")
    if abs(height-q.nut_height_mm) > EPS:
        issues.append("nut_height_mismatch")
    projection = plan["projection_mm"]
    point = (x, *axis_yz)
    pilot = plan["saved"]["pilot_diameter_mm"]
    nose = _nose_profile(rod, point, d/2, pilot/2, projection)
    if nose is None or abs(nose["expected_overlap_mm3"]-plan["rod_model_overlap_mm3"]) > EPS:
        raise ValueError("cannot confirm rod profile")
    for key, row in plan["ends"].items():
        cap = row["readback"]
        if not (cap["drive_bridge_box_consistent"] and cap["drive_bridge_volume_consistent"]
                and cap["guide_consistent"] and not cap["other_interferences"]):
            issues.append(key+"_interference_evidence")
    limit = _full_diameter_limit(rod, point, projection, d, nose["taper_mm"], q.external_length_mm)
    g = dict(projection_mm=projection, nut_height_mm=height, nut_wall_mm=[start-x, end-x],
             nut_bore_mm=bore, tip_loss_mm=nose["taper_mm"], full_diameter_limit_mm=limit,
             external_length_mm=q.external_length_mm, pitch_mm=pitch, tap_mm=bridge.rod_tap_mm,
             minimum_reserve_mm=bridge.rod_thread_margin_mm)
    cases = {} if issues else {key: _evaluate(case, g) for key, case in q.cases.items()}
    return dict(basis=q.basis, source=q.model_dump(mode="json"), geometry=g, conflicts=issues,
                cases=cases, shared_window=_shared_window(cases), scope="axial_geometry_only",
                drawings={key: _sheet(q, row, g, bridge.revision, issues) for key, row in plan["ends"].items()},
                status="hold", thread_verified=False, load_verified=False, motion_authorized=False,
                production_release=False, purchase_authorized=False)
