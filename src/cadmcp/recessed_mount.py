"""Limits for the two layers of recessed adjustment slots over fixed screws."""
from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .port_order import FixedPart
from .ring_plate import RingFile
from .slot_layout import Allowance, Length, Position
from .slot_pattern_motion import PatternSlot, SlotPatternMotion, plan_slot_pattern_motion

XY = tuple[Position, Position]


class RecessSite(Strict):
    slot_mm: XY
    screw_axis_mm: XY


class RecessMount(Strict):
    plate: FixedPart
    receiver: FixedPart | None = Field(None, description="配套攻牙板，缺失时仅试算假定螺钉轴线")
    screw: RingFile
    basis: Label
    thread: Label
    sites: list[RecessSite] = Field(min_length=1, max_length=32)
    direction_xy: XY
    target_mm: tuple[Position, Position]
    rod_max_mm: Length
    head_max_mm: Length
    head_height_max_mm: Length
    width_loss_mm: Allowance
    pitch_loss_mm: Allowance
    depth_loss_mm: Allowance
    position_error_mm: tuple[Allowance, Allowance]
    radial_clearance_mm: Allowance
    face_reserve_mm: Allowance
    plate_depth_notes_mm: dict[Label, Length] = Field(default_factory=dict, max_length=32,
        description="本板图纸沿厚度方向标注的孔深、牙深或槽深，超过板厚单独登记冲突")

    @model_validator(mode="after")
    def check(self):
        if (len({s.slot_mm for s in self.sites}) != len(self.sites)
                or len({s.screw_axis_mm for s in self.sites}) != len(self.sites)):
            raise ValueError("slot and fixed screw sites must be unique")
        if not any(self.direction_xy) or not self.target_mm[0] <= 0 <= self.target_mm[1]:
            raise ValueError("expected a travel direction and a target containing the datum")
        return self


def layered_motion(q, pairs):
    slots = []
    for i, (site, slot) in enumerate(pairs, 1):
        offset = tuple(a-b for a, b in zip(site.screw_axis_mm, slot["center_mm"], strict=True))
        for name, diameter in (("slot", q.rod_max_mm), ("head", q.head_max_mm)):
            width = slot[name+"_width_mm"]-q.width_loss_mm
            pitch = slot["pitch_mm"]-q.pitch_loss_mm
            if min(width, pitch) <= 0:
                raise ValueError("invalid worst-case slot dimensions")
            slots.append(PatternSlot(name=f"{name}{i}", angle_deg=slot["angle_deg"], width_min_mm=width,
                                     pitch_min_mm=pitch, rod_max_mm=diameter, rod_minus_slot_mm=offset,
                                     position_error_mm=q.position_error_mm, clearance_mm=q.radial_clearance_mm))
    pattern = SlotPatternMotion(basis=q.basis, slots=slots, directions=[q.direction_xy])
    result = plan_slot_pattern_motion(pattern)["directions"][0]
    interval = result["interval_mm"]
    result["covers_target"] = bool(interval and interval[0] <= q.target_mm[0] and interval[1] >= q.target_mm[1])
    return result
