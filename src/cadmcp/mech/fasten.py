"""盲孔螺钉长度与螺栓组载荷分配。"""
from __future__ import annotations

from pydantic import Field, model_validator

from ..blind_screw import blind_screw
from ..joint_loads import LoadState, distribute_loads
from .common import Coord, NonNeg, Pos, Strict, Text, noted, unique


class Limit(Strict):
    nominal_mm: Pos
    lower_mm: Coord = Field(description="下偏差，带符号")
    upper_mm: Coord = Field(description="上偏差，带符号")


class Screw(Strict):
    length: Limit


class ScrewLength(Strict):
    """沉头/沉孔座面到盲螺纹孔的轴向链。grip 含垫圈和间隙。"""
    basis: Text
    grip: Limit = Field(description="螺钉座面到螺纹件端面的厚度")
    thread_depth: Limit = Field(description="完整螺纹深度")
    pilot_depth: Limit = Field(description="底孔直段深度")
    min_engagement_mm: Pos = Field(description="旋入量下限")
    engagement_basis: Text
    min_thread_margin_mm: NonNeg = Field(description="钉尖到螺纹深度末端至少保留的量")
    candidates: list[Screw] = Field(min_length=1, max_length=64)


def screw_length(q: ScrewLength) -> dict:
    rows = []
    for screw in q.candidates:
        params = dict(min_projection_mm=q.min_engagement_mm, min_thread_margin_mm=q.min_thread_margin_mm)
        for key, item in (("length", screw.length), ("grip", q.grip), ("thread_depth", q.thread_depth),
                          ("pilot_depth", q.pilot_depth)):
            params.update({f"{key}_mm": item.nominal_mm, f"{key}_lower_mm": item.lower_mm,
                           f"{key}_upper_mm": item.upper_mm})
        result = blind_screw(params)
        rows.append(dict(length_mm=screw.length.nominal_mm,
                         **{k: result[k] for k in ("projection_min_mm", "projection_max_mm", "thread_margin_min_mm",
                                                   "straight_pilot_margin_min_mm", "failures", "length_window")}))
    passing = sorted(r["length_mm"] for r in rows if not r["failures"])
    return noted(dict(candidates=rows, selected_length_mm=passing[0] if passing else None,
                      feasible=bool(passing)),
                 ["各尺寸按极限偏差独立取最不利", "钉尖伸出量按全长计，未扣端部倒角不完整牙"],
                 ["强度、预紧与防松（用 method/joint-preload）", "通孔加螺母连接", "钉尖倒角造成的有效旋合损失",
                  "多处接头共用同一规格", "侧向或切向螺钉"])


class Carried(Strict):
    name: Text
    center_mm: tuple[Coord, Coord, Coord]
    mass_kg: Pos
    inertia_bound_kg_m2: NonNeg = Field(description="绕自身质心惯量上界（主惯量之和的一半），不转动填 0")


class BoltGroup(Strict):
    basis: Text
    points_mm: list[tuple[Coord, Coord, Coord]] = Field(min_length=3, max_length=128, description="结合面上的钉位")
    outward: tuple[Coord, Coord, Coord] = Field(description="被连接件离开基座的法向")
    states: list[LoadState] = Field(min_length=1, max_length=64,
                                    description="外力按执行元件最大出力；重力、加速度、偏载点位都要给")
    parts: list[Carried] = Field(max_length=64, description="经本结合面传惯性力的部件，纯外力填空列表")
    design_factor_basis: Text

    @model_validator(mode="after")
    def scope(self):
        unique([s.case for s in self.states], "工况")
        unique([p.name for p in self.parts], "部件")
        if not any(self.outward):
            raise ValueError("outward 不能为零向量")
        if not self.parts and any(s.rotation or any(s.gravity_m_s2 + s.base_acceleration_m_s2) for s in self.states):
            raise ValueError("给了重力、加速度或转动，必须给出部件质量")
        return self


def bolt_group(q: BoltGroup) -> dict:
    result, loads = distribute_loads([tuple(p) for p in q.points_mm], tuple(q.outward), q.states,
                                     [p.model_dump() for p in q.parts])
    worst = dict(opening_N=max((x["opening_N"] for x in loads), default=0.0),
                 transverse_N=max((x["transverse_N"] for x in loads), default=0.0))
    return noted(dict(result, per_bolt_envelope=loads, worst_per_bolt=worst),
                 ["法兰刚性、各钉等刚度，拉力按弹性线性分布", "剪力按直接剪切加扭转分配", "不计压合面分担（偏保守）"],
                 ["预紧力、防松和单钉许用（用 method/joint-preload 或 method/calc-bolt）", "撬力与法兰变形", "疲劳",
                  "单排共线钉列（如导轨安装钉）和滑动载荷位置"])
