"""扳手摆角、接头间距、钻孔限值和多品种支承位置。"""
from __future__ import annotations

import math

from pydantic import Field, model_validator

from .common import Coord, NonNeg, Pos, Strict, Text, noted, unique


class Disc(Strict):
    name: Text
    center_mm: tuple[Coord, Coord] = Field(description="扳手平面内相对螺钉轴线")
    radius_mm: Pos = Field(description="障碍物外接圆半径")


class WrenchSwing(Strict):
    basis: Text
    handle_length_mm: Pos = Field(description="轴线到手柄末端")
    handle_width_mm: Pos = Field(description="手柄最大宽度")
    head_radius_mm: Pos = Field(description="扳手头或套筒外半径")
    clearance_mm: NonNeg
    step_deg: float = Field(strict=True, gt=0, le=180, description="重新套入一次须转过的最小角度")
    step_basis: Text = Field(description="如 12 角梅花 30°、内六角 60°")
    obstacles: list[Disc] = Field(max_length=256)


def _blocked(disc: Disc, q: WrenchSwing):
    """手柄（线段 0..L 加半宽）与障碍圆相碰的角度区间 (中心, 半角)，全向挡住返回 180。"""
    d = math.hypot(*disc.center_mm)
    reach = disc.radius_mm + q.handle_width_mm / 2 + q.clearance_mm
    if d - disc.radius_mm <= q.head_radius_mm + q.clearance_mm or d <= reach:
        return 0.0, 180.0
    length = q.handle_length_mm
    if d * d - reach * reach <= length * length:
        half = math.asin(reach / d)
    elif d - length <= reach:
        half = math.acos(max(-1.0, min(1.0, (d * d + length * length - reach * reach) / (2 * d * length))))
    else:
        return None
    return math.degrees(math.atan2(disc.center_mm[1], disc.center_mm[0])), math.degrees(half)


def wrench_swing(q: WrenchSwing) -> dict:
    spans, blockers = [], []
    for disc in q.obstacles:
        hit = _blocked(disc, q)
        if hit is None:
            continue
        blockers.append(disc.name)
        lo, width = (hit[0] - hit[1]) % 360, min(360.0, 2 * hit[1])
        spans.append((lo, min(360.0, lo + width)))
        if lo + width > 360:
            spans.append((0.0, lo + width - 360))
    merged = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    if not merged:
        free = [[0.0, 360.0]]
    else:
        ends = merged[1:] + [[merged[0][0] + 360, 0]]
        free = [[a[1], b[0]] for a, b in zip(merged, ends) if b[0] - a[1] > 1e-9]
    largest = max((b - a for a, b in free), default=0.0)
    status = ("clear" if largest >= 2 * q.step_deg or largest >= 360 else
              "orientation_dependent" if largest >= q.step_deg else "blocked")
    return noted(dict(status=status, max_free_deg=largest, free_arcs_deg=free, blockers=blockers,
                      guaranteed_free_deg=min(360.0, 2 * q.step_deg)),
                 ["障碍按外接圆（偏保守）", "六角初始朝向随机时需 2 个步距的自由角才保证可用"],
                 ["沿轴向套入与退出（用 method/tool-access）", "手和手指的操作空间", "扳手力矩大小与打滑",
                  "L 形扳手的插入臂长、拔出行程和握持端受力"])


class Fitting(Strict):
    name: Text
    at_mm: tuple[Coord, Coord]
    across_flats_mm: Pos | None = None
    envelope_diameter_mm: Pos | None = Field(None, description="装好后的最大回转直径，缺省按六角对角")
    tool_outer_diameter_mm: Pos = Field(description="装拆工具（套筒）外径")
    position_error_mm: NonNeg

    @model_validator(mode="after")
    def size(self):
        if self.across_flats_mm is None and self.envelope_diameter_mm is None:
            raise ValueError("须给 across_flats_mm 或 envelope_diameter_mm")
        return self

    def envelope(self) -> float:
        return max(self.envelope_diameter_mm or 0, (self.across_flats_mm or 0) * 2 / math.sqrt(3))


class Wall(Strict):
    name: Text
    point_mm: tuple[Coord, Coord]
    free_side: tuple[Coord, Coord] = Field(description="指向可用一侧的法向")


class FittingSpacing(Strict):
    basis: Text
    fittings: list[Fitting] = Field(min_length=1, max_length=128)
    walls: list[Wall] = Field(max_length=64)
    min_gap_mm: NonNeg

    @model_validator(mode="after")
    def names(self):
        unique([f.name for f in self.fittings], "接头")
        if len(self.fittings) < 2 and not self.walls:
            raise ValueError("至少给两个接头或一面挡壁")
        if any(not any(w.free_side) for w in self.walls):
            raise ValueError("free_side 不能为零向量")
        return self


def fitting_spacing(q: FittingSpacing) -> dict:
    rows = []
    for i, a in enumerate(q.fittings):
        for b in q.fittings[i + 1:]:
            ea, eb = a.envelope(), b.envelope()
            need = max(a.tool_outer_diameter_mm + eb, b.tool_outer_diameter_mm + ea, ea + eb) / 2 + q.min_gap_mm
            have = math.dist(a.at_mm, b.at_mm) - a.position_error_mm - b.position_error_mm
            rows.append(dict(pair=[a.name, b.name], required_mm=need, available_mm=have, margin_mm=have - need))
        for wall in q.walls:
            n = math.hypot(*wall.free_side)
            have = sum((a.at_mm[k] - wall.point_mm[k]) * wall.free_side[k] / n for k in (0, 1)) - a.position_error_mm
            need = max(a.tool_outer_diameter_mm, a.envelope()) / 2 + q.min_gap_mm
            rows.append(dict(pair=[a.name, wall.name], required_mm=need, available_mm=have, margin_mm=have - need))
    failed = [r for r in rows if r["margin_mm"] < -1e-9]
    return noted(dict(fits=not failed, checks=rows, failed=failed),
                 ["接头轴线平行且在同一安装面", "装任一接头时其余接头均已装好"],
                 ["工具手柄摆角（用 method/wrench-swing）", "软管弯曲半径与快插拔管空间", "不在同一高度的接头",
                  "按装配顺序放宽间距（本方法要求任一件后装都装得上）", "非圆接头旋入时的整周外廓"])


class DrillLimits(Strict):
    """限值全部由调用方按本单位工艺能力给出。"""
    basis: Text = Field(description="限值依据（刀具样本、本单位工艺规范）")
    diameter_mm: Pos
    diameter_upper_mm: NonNeg = Field(description="孔径上偏差")
    depth_mm: Pos | None = Field(None, description="盲孔圆柱段深度；通孔不填")
    through: bool = Field(strict=True)
    point_angle_deg: float = Field(strict=True, gt=60, lt=180)
    material_mm: Pos = Field(description="沿孔轴线的材料厚度")
    depth_upper_mm: NonNeg | None = Field(None, description="钻深上偏差，盲孔必填")
    material_lower_mm: float | None = Field(None, strict=True, le=0, ge=-1e6,
                                            description="料厚下偏差（≤0），盲孔必填")
    edge_distance_mm: Pos = Field(description="孔轴线到最近侧壁/邻孔壁")
    position_error_mm: NonNeg
    entry_incline_deg: float = Field(strict=True, ge=0, lt=90, description="入口面法向与孔轴夹角")
    thread_depth_max_mm: Pos | None = Field(None, description="盲螺纹孔的完整螺纹深度上限")
    tap_reserve_mm: NonNeg | None = Field(None, description="丝锥导锥与容屑余量下限，须与 thread_depth_max_mm 同给")
    max_depth_ratio: Pos
    min_side_wall_mm: NonNeg
    min_bottom_wall_mm: NonNeg
    max_entry_incline_deg: NonNeg

    @model_validator(mode="after")
    def depth(self):
        if self.through == (self.depth_mm is not None):
            raise ValueError("通孔不填 depth_mm，盲孔必须填")
        if (self.thread_depth_max_mm is None) != (self.tap_reserve_mm is None):
            raise ValueError("thread_depth_max_mm 与 tap_reserve_mm 必须同时给出")
        if self.through and self.thread_depth_max_mm is not None:
            raise ValueError("丝锥余量只用于盲孔")
        tolerances = (self.depth_upper_mm, self.material_lower_mm)
        if not self.through and None in tolerances:
            raise ValueError("盲孔须给 depth_upper_mm 和 material_lower_mm")
        if self.through and self.depth_upper_mm is not None:
            raise ValueError("通孔不填 depth_upper_mm")
        return self


def drill_limits(q: DrillLimits) -> dict:
    dia = q.diameter_mm + q.diameter_upper_mm
    tip = dia / 2 / math.tan(math.radians(q.point_angle_deg) / 2)
    depth = q.material_mm if q.through else q.depth_mm + q.depth_upper_mm
    side = q.edge_distance_mm - dia / 2 - q.position_error_mm
    out = dict(depth_ratio=depth / q.diameter_mm, side_wall_mm=side, point_length_mm=tip,
               bottom_wall_mm=None if q.through else q.material_mm + q.material_lower_mm - depth - tip)
    failures = []
    if out["depth_ratio"] > q.max_depth_ratio + 1e-12:
        failures.append("depth_ratio")
    if side < q.min_side_wall_mm - 1e-12:
        failures.append("side_wall")
    if not q.through and out["bottom_wall_mm"] < q.min_bottom_wall_mm - 1e-12:
        failures.append("bottom_wall")
    if q.entry_incline_deg > q.max_entry_incline_deg + 1e-12:
        failures.append("entry_incline")
    if q.thread_depth_max_mm is not None:
        out["tap_reserve_min_mm"] = q.depth_mm - q.thread_depth_max_mm
        if out["tap_reserve_min_mm"] < q.tap_reserve_mm - 1e-12:
            failures.append("tap_reserve")
    return noted(dict(out, failures=failures, passed=not failures),
                 ["单个直孔，钻尖锥角按所给值", "丝锥余量按实际钻深不小于名义值", "壁厚按孔径、钻深上限、料厚下限和位置误差取最不利"],
                 ["相交孔和断续切削", "钻头与夹头可达性", "出口面倾斜与毛刺", "对向盲孔之间的共用腹板",
                  "钻尖穿出背面时的出口直径与进刀点设定", "侧向攻丝孔与已有孔的避让"])


class VariantSupport(Strict):
    code: Text
    zones_mm: dict[Text, tuple[Coord, Coord, Coord, Coord]] = Field(
        min_length=1, description="支承点名到该品种允许接触区 [xmin,xmax,ymin,ymax]（同一夹具坐标）")


class VariantSupports(Strict):
    basis: Text
    variants: list[VariantSupport] = Field(min_length=2, max_length=128)
    pad_size_mm: tuple[Pos, Pos] = Field(description="支承垫 X、Y 尺寸")
    location_error_mm: NonNeg = Field(description="工件定位与支承垫位置误差合计（单边）")

    @model_validator(mode="after")
    def same_roles(self):
        unique([v.code for v in self.variants], "品种")
        roles = set(self.variants[0].zones_mm)
        if any(set(v.zones_mm) != roles for v in self.variants):
            raise ValueError("各品种须给出同一组支承点")
        return self


def variant_supports(q: VariantSupports) -> dict:
    rows = {}
    for role in q.variants[0].zones_mm:
        axes, too_small = [], []
        for axis in (0, 1):
            half = q.pad_size_mm[axis] / 2 + q.location_error_mm
            spans = []
            for v in q.variants:
                zone = v.zones_mm[role]
                lo, hi = zone[2 * axis] + half, zone[2 * axis + 1] - half
                if hi < lo - 1e-9:
                    too_small.append(v.code)
                spans.append((lo, hi))
            lo, hi = max(s[0] for s in spans), min(s[1] for s in spans)
            if lo <= hi:
                axes.append(dict(fixed=True, range_mm=[lo, hi], travel_mm=0.0))
            else:
                axes.append(dict(fixed=False, range_mm=[hi, lo], travel_mm=lo - hi))
        if too_small:
            rows[role] = dict(mode="zone_too_small", variants=sorted(set(too_small)))
        else:
            moving = sum(not a["fixed"] for a in axes)
            rows[role] = dict(mode=("fixed", "one_axis", "two_axis")[moving], x=axes[0], y=axes[1])
    return noted(dict(supports=rows, all_fixed=all(r["mode"] == "fixed" for r in rows.values())),
                 ["允许接触区为矩形且由产品几何确认", "行程取能覆盖全部品种的最小直线行程"],
                 ["各品种重心是否落在支承多边形内（用 method/support-reactions）", "支承高度差",
                  "换型定位与锁紧结构", "导向柱布置与防装反", "支承垫与曲面或带孔面的实际接触面积"])
