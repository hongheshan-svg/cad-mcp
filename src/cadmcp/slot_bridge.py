"""Trial bridge plate for two parallel slots sliding across fixed threaded seats."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Pose
from .port_order import FixedPart
from .slot_layout import Allowance, Length, Position
from .stepped_joint import _rigid_matrix


class SlotBridge(Strict):
    basis: Label
    slider: FixedPart
    receiver: FixedPart
    neighbors: dict[Label, FixedPart] = Field(default_factory=dict, max_length=12,
        description="其余会影响本次改型的单实体，按给定位姿复核与主件的静态交叠及压板进入")
    carried: list[Label] = Field(default_factory=list, max_length=12,
        description="随槽板平移的邻件名。其他邻件固定。单独的调节螺纹、转动及邻件之间关系另核")
    pose: Pose = Field(description="压板坐标到装配。底面 Z=0，+Z 朝头部，孔心在 X=±半孔距，调节沿 Y")
    pitch_mm: Length
    travel_mm: tuple[Position, Position] = Field(description="长槽件相对两杆沿局部 Y 的有符号位移，必须包含零位")
    rod_min_mm: Length
    rod_max_mm: Length
    head_mm: Length = Field(description="头部最大外径")
    hole_mm: Length
    thickness_mm: Length
    step_mm: Length = Field(ge=.01, description="矩形外形向上取整步距")
    strip_width_mm: Length = Field(description="每个槽口左右各一条保证支承带，沿 X 的宽度")
    strip_span_mm: Length = Field(description="每条支承带沿 Y 的长度")
    edge_mm: Length = Field(description="螺钉头外缘至压板边缘最小保留量")
    error_mm: Allowance = Field(description="各平面配合的单边合计位置及尺寸误差上界，另算垫板浮动")
    lengths_mm: list[Length] = Field(min_length=1, max_length=32)
    axial_loss_mm: Allowance
    minimum_projection_mm: Length
    tip_gap_mm: Allowance = Field(description="两端螺钉间或距背面的最小保留量")
    opposed: bool = Field(strict=True, description="按对面同长度同握持厚度试算顶碰，需对面单独复验")
    part_no: Label
    revision: Label
    material: Label
    surface_treatment: Label

    @model_validator(mode="after")
    def validate_frame(self):
        _rigid_matrix(self.pose)
        if len(set(self.carried)) != len(self.carried) or set(self.carried)-self.neighbors.keys():
            raise ValueError("identify each moving neighbor exactly once")
        if not self.rod_min_mm <= self.rod_max_mm < self.hole_mm < self.head_mm < self.pitch_mm:
            raise ValueError("require rod range < bore < head < pitch")
        a, b = self.travel_mm
        if not a <= 0 <= b or len(set(self.lengths_mm)) != len(self.lengths_mm):
            raise ValueError("include zero travel and distinct lengths")
        return self


def envelope(q, slot_width):
    # With two holes engaged, displacement at either axis is bounded by play.
    # The change in the unit vector along the bolt line cannot exceed 2*play/pitch.
    pitch = q.pitch_mm
    e = q.error_mm
    play = (q.hole_mm-q.rod_min_mm)/2+e
    inner = max(slot_width/2+e, q.hole_mm/2+play+e)
    outer = inner+q.strip_width_mm
    span = q.strip_span_mm/2
    if 2*outer >= pitch or 2*play >= pitch:
        raise ValueError("insufficient pitch for distinct bearing strips")
    # Bound inverse displacement at each required point, including rotations
    # about either bolt. This checks coverage; it does not constrain free edges.
    drift = play*(1+2*math.hypot(outer, span)/pitch)
    head = q.head_mm/2+play+q.edge_mm+e

    def stock(v):
        return math.ceil(v/q.step_mm)*q.step_mm

    length = stock(pitch+2*max(head, outer+drift+e))
    width = stock(2*max(head, span+drift+e))
    radius = math.hypot(max(pitch, length-pitch)/2, width/2)
    return dict(length_mm=length, width_mm=width, inner_mm=inner, outer_mm=outer,
                axis_play_mm=play, strip_drift_mm=drift, outer_drift_mm=play*(1+2*radius/pitch),
                strip_area_each_mm2=q.strip_width_mm*q.strip_span_mm)


def lengths(q, ears, depth):
    shortest = min(ears)+q.thickness_mm
    longest = max(ears)+q.thickness_mm
    rows = []
    for length in sorted(q.lengths_mm):
        lo, hi = length-longest-q.axial_loss_mm, length-shortest+q.axial_loss_mm
        free = depth-(2 if q.opposed else 1)*hi
        rows.append(dict(length_mm=length, projection_mm=[lo, hi], remaining_mm=free,
                         eligible=lo >= q.minimum_projection_mm and free > 1e-6 and free >= q.tip_gap_mm))
    return rows


def job(q, dims):
    from .detailing import check_drawing, plan_part_drawing
    from .ir import DrawingSpec, PartSpec
    from .ir.resolve import resolve_part
    from .rules import check_part

    part = PartSpec(name="SlotBridge", title="双槽压板", part_no=q.part_no, material=q.material,
                    surface_treatment=q.surface_treatment,
                    parameters=dict(Length=dims["length_mm"], Width=dims["width_mm"],
                                    Thick=q.thickness_mm, Pitch=q.pitch_mm, Bore=q.hole_mm),
                    base=dict(type="extrude", thickness="Thick",
                              profile=dict(shape="rect", width="Length", height="Width")),
                    features=[dict(feature="hole", name="Clearance", type="simple", face="top", size="Bore",
                                   positions=[("-Pitch/2", 0.), ("Pitch/2", 0.)])])
    resolved = resolve_part(part)
    findings = check_part(resolved)
    scale = next((s for s in (5, 2, 1) if dims["length_mm"]*s <= 160
                  and (dims["width_mm"]+q.thickness_mm)*s <= 105), "auto")
    drawing = DrawingSpec(model=part.name, sheet="A3", orientation="landscape", scale=scale,
                          sections="none", hole_table=False, part_left_reserve_mm=25,
                          title_block=dict(Project="SlotBridge", revision=q.revision, designer="AI"),
                          notes=["双孔跨两槽，确认两侧均贴合。", "试算件，未核承载和预紧，禁止投产。"]).for_ai()
    findings.extend(check_drawing(plan_part_drawing(drawing, resolved, frame_left_mm=25)))
    if any(r["severity"] == "error" for r in findings):
        raise ValueError(f"bridge trial checks failed {findings}")
    return dict(part=part.model_dump(mode="json"), drawing=drawing.model_dump(mode="json"),
                volume_mm3=resolved.volume_mm3, findings=findings)
