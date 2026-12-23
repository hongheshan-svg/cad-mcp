"""Opposed male vacuum fittings in a common tapped passage. Geometry only."""
from decimal import Decimal
import math
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .errors import CadError
from .ir.common import Strict
from .learn.tripod import Distance
from .pickup_load import PickupCapacity
from .standards import tapped_size

Loss = Annotated[float, Field(strict=True, ge=0, le=100, allow_inf_nan=False)]


class PortEnd(Strict):
    maker: Label
    part_number: Label
    source: Label
    male_thread: Label
    projection_mm: Distance = Field(description="就位后从板面至最内端的名义伸入量，另计密封和尺寸变化")
    projection_error_mm: Loss
    lost_thread_mm: Loss = Field(description="最不利入口、倒角、退刀及端部不完整牙总损失")
    min_engagement_mm: Distance
    wrench_flats_mm: Distance
    tool_radius_mm: Distance = Field(description="包括工具与接头的最大平面保留半径")

    @model_validator(mode="after")
    def verify(self):
        try:
            diameter, _, _ = tapped_size(self.male_thread)
        except CadError as exc:
            raise ValueError("unsupported metric tap") from exc
        if self.projection_error_mm >= self.projection_mm:
            raise ValueError("projection uncertainty must be smaller than insertion")
        if self.tool_radius_mm < max(diameter/2, self.wrench_flats_mm/math.sqrt(3)):
            raise ValueError("tool radius excludes the threaded end or hex corners")
        return self


class OpposedPorts(Strict):
    basis: Label
    front: PortEnd
    rear: PortEnd
    thickness_loss_mm: Loss
    min_end_gap_mm: Distance
    radial_error_mm: Loss = Field(description="单件装配径向偏差，不含板的孔位与工件位置误差")

    @model_validator(mode="after")
    def same_thread(self):
        if tapped_size(self.front.male_thread) != tapped_size(self.rear.male_thread):
            raise ValueError("opposing fittings must use the same thread and pitch")
        return self

    @property
    def radius(self):
        return max(self.front.tool_radius_mm, self.rear.tool_radius_mm)


class JointRating(PickupCapacity):
    maker: Label
    part_number: Label
    report_sha256: Digest = Field(description="同一型号联合能力报告的摘要，由调用方记录，需独立查验原文")


class ThreadedCup(Strict):
    """A published theoretical force cannot stand in for a joint rating."""
    name: Label
    ports: OpposedPorts
    nominal_lip_mm: Distance
    max_lip_mm: Distance
    theoretical_normal_N: Distance
    reference_vacuum_kpa: float = Field(strict=True, gt=0, le=101.325, allow_inf_nan=False)
    reference_surface: Label
    capacity: JointRating | None = None

    @model_validator(mode="after")
    def match(self):
        if self.nominal_lip_mm > self.max_lip_mm:
            raise ValueError("maximum contact diameter cannot be smaller than nominal")
        cup, cap = self.ports.front, self.capacity
        if cap and (cap.maker, cap.part_number) != (cup.maker, cup.part_number):
            raise ValueError("joint rating must match the front fitting")
        if cap and cap.vacuum_required_kpa == self.reference_vacuum_kpa and cap.normal_N > self.theoretical_normal_N:
            raise ValueError("rating exceeds the theoretical reference at the same vacuum")
        return self

    @property
    def tool_radius_mm(self):
        return self.ports.radius

    @property
    def bore_mm(self):
        return tapped_size(self.ports.front.male_thread)[0]

    @property
    def bore_deviation_mm(self):
        return 0.


def catalog_review(option, duty, trials):
    """Quantify the request to the supplier without rating the theoretical force."""
    rows = []
    for trial in trials:
        if trial["option"] != option.name or "load" not in trial:
            continue
        load = trial["load"]
        cases = [case for orientation in load.get("orientations", {"direct": load}).values()
                 for case in orientation["cases"].values()]
        cups = [cup for c in cases for cup in c["cups"]]
        row = dict(pattern=trial["pattern"], contact_margin_mm=trial["minimum_margin_mm"],
                   installation_margin_mm=trial["installation_margin_mm"])
        if any(len(c["cups"]) != 2 for c in cases):
            row.update(issue="outside_translation_model")
        elif any(c["normal_lower_at_max_mass_N"] <= 0 for c in cups):
            row.update(issue="unloaded")
        else:
            row.update(single_cup_maxima={key: max(c[key] for c in cups)
                                        for key in ("normal_upper_N", "shear_upper_N", "roll_upper_Nmm")})
        rows.append(row)
    front = option.ports.front
    return dict(maker=front.maker, part_number=front.part_number, max_lip_mm=option.max_lip_mm,
                reference_vacuum_kpa=option.reference_vacuum_kpa, duty_vacuum_kpa=duty.vacuum_min_kpa,
                reference_pressure_reached=duty.vacuum_min_kpa >= option.reference_vacuum_kpa,
                theoretical_force_used_as_rating=False, joint_rating_supplied=option.capacity is not None,
                purchase_authorized=False, lifting_verified=False, requests=rows)


def port_check(ports, thickness):
    return dict(port_stack(ports.front, ports.rear, thickness, ports.min_end_gap_mm,
                           ports.thickness_loss_mm), thread=ports.front.male_thread)


def port_stack(front, rear, thickness, min_gap, thickness_loss):
    def num(x):
        return Decimal(str(x))

    issues, ends = [], {}
    required = num(min_gap)+num(thickness_loss)
    for side, part in (("front", front), ("rear", rear)):
        high = num(part.projection_mm)+num(part.projection_error_mm)
        full = num(part.projection_mm)-num(part.projection_error_mm)-num(part.lost_thread_mm)
        reserve = full-num(part.min_engagement_mm)
        ends[side] = dict(maker=part.maker, part_number=part.part_number, projection_max_mm=float(high),
                          full_engagement_min_mm=float(full), engagement_margin_mm=float(reserve))
        if reserve < 0:
            issues.append(side+"_engagement")
        required += high
    reserve = num(thickness)-required
    if reserve < 0:
        issues.append("end_gap")
    return dict(thickness_mm=thickness, minimum_thickness_mm=float(required),
                minimum_gap_mm=float(reserve+num(min_gap)), gap_margin_mm=float(reserve),
                ends=ends, issues=issues, sealing_verified=False, strength_verified=False)
