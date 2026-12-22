"""Match fixed rods to a stepped plate and test shared, continuous X travel."""
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .ir.stepped_plate import stepped_geometry
from .port_order import FixedPart
from .ring_plate import RingFile
from .slot_insets import screen_insets
from .slot_layout import Allowance, Length, Position
from .slot_pattern_motion import PatternBoundary, PatternSlot, SlotPatternMotion, plan_slot_pattern_motion
from .trial_project import TrialUse

XY = tuple[Position, Position]


class InsetRod(Strict):
    opening_mm: XY = Field(description="原试件坐标中对应通槽或圆孔中心，不能填杆心")
    hardware: FixedPart
    diameter_max_mm: Length
    width_min_mm: Length
    pitch_min_mm: Allowance
    position_error_mm: tuple[Allowance, Allowance]
    clearance_mm: Allowance


class SlotInsetTrial(Strict):
    project: Label
    part_no: Label
    basis: Label
    baseline: TrialUse
    original: RingFile
    rods: list[InsetRod] = Field(min_length=1, max_length=32)
    other_openings_mm: list[XY] = Field(max_length=128, description="不留固定杆的其余孔位，逐个登记")
    target_mm: tuple[Position, Position] = Field(description="相对零位整板沿 +X 的连续有符号行程，须覆盖零位")
    boundaries: dict[str, PatternBoundary] = Field(max_length=128)
    web_loss_mm: Allowance = Field(description="孔边及孔间余壁最坏损失总量，含位置和尺寸公差")
    criterion: Literal["min_reserve", "web"] = Field(
        "min_reserve", description="默认比较余壁和两端行程中最小的毫米余量，web 只最大化扣偏差后的余壁")

    @model_validator(mode="after")
    def explicit(self):
        if self.baseline.issues or self.baseline.part.name != self.baseline.drawing.model:
            raise ValueError("unresolved or unpaired baseline")
        if self.part_no.casefold() == self.baseline.part.part_no.casefold():
            raise ValueError("a separate trial drawing number is required")
        if not self.target_mm[0] <= 0 <= self.target_mm[1] or self.target_mm == (0., 0.):
            raise ValueError("nonzero travel including datum required")
        points = [r.opening_mm for r in self.rods]+self.other_openings_mm
        if len(set(points)) != len(points):
            raise ValueError("duplicate registration")
        return self


def match_positions(q, part):
    layout = stepped_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes)
    if not layout:
        raise ValueError("expected a stepped polygon plate")
    registry = {r.opening_mm: r for r in q.rods}
    unused = set(q.other_openings_mm)
    matches = []
    for h in part.holes:
        for i in h.instances:
            x, y = i.uv
            rod = registry.pop((x, y), None)
            if rod is None:
                if h.slot or (x, y) not in unused:
                    raise ValueError("unregistered opening or missing slot rod")
                unused.remove((x, y))
                continue
            if h.type == "tapped" or (h.slot and (h.slot["angle"] % 180 or y+h.drill/2 >= layout["split"])):
                raise ValueError("expected a plain bore or horizontal slot on a milled foot")
            pitch = h.slot["length"] if h.slot else 0.
            if rod.width_min_mm > h.drill or rod.pitch_min_mm > pitch:
                raise ValueError("minimum opening exceeds nominal geometry")
            start = layout["lower"] if y < layout["split"] else 0.
            matches.append(dict(rod=rod, name=f"{h.name}[{i.index}]", slot=bool(h.slot), width=h.drill,
                                pitch=pitch, start=start, stop=part.thickness))
    if registry or unused or not any(row["slot"] for row in matches):
        raise ValueError("unexpected registration or no moving slots")
    return matches


def shifted(center, amount):
    x, y = center
    return float(Decimal(str(x))+Decimal(str(-amount if x > 0 else amount))), y


def positions(matches, amount):
    return [dict(before_mm=m["rod"].opening_mm, after_mm=shifted(m["rod"].opening_mm, amount),
                 width_mm=m["width"], center_distance_mm=m["pitch"], span_mm=[m["start"], m["stop"]])
            for m in matches if m["slot"]]


def motion(q, matches, measured, amount):
    slots = []
    for m in matches:
        rod = m["rod"]
        center = shifted(rod.opening_mm, amount) if m["slot"] else rod.opening_mm
        axis = measured[m["name"]]["axis_mm"]
        offset = tuple(float(Decimal(str(a))-Decimal(str(c))) for a, c in zip(axis, center, strict=True))
        slots.append(PatternSlot(name=m["name"], angle_deg=0., width_min_mm=rod.width_min_mm,
                                 pitch_min_mm=rod.pitch_min_mm, rod_max_mm=rod.diameter_max_mm,
                                 rod_minus_slot_mm=offset, position_error_mm=rod.position_error_mm,
                                 clearance_mm=rod.clearance_mm))
    request = SlotPatternMotion(slots=slots, basis=q.basis, boundaries=q.boundaries, directions=[(1., 0.)])
    return plan_slot_pattern_motion(request)["directions"][0]


def candidates(q, part, matches, measured):
    study = screen_insets(part, include_samples=True)
    if not study or not study["pattern_tested"]:
        raise ValueError("expected paired horizontal slots symmetric about X=0")
    samples = study.pop("samples")
    accepted = []
    for row in samples:
        d = row["inset_mm"]
        result = motion(q, matches, measured, d)
        interval = result["interval_mm"]
        reach = interval is not None and interval[0] <= q.target_mm[0] and interval[1] >= q.target_mm[1]
        wall = row["min_margin_mm"]-q.web_loss_mm
        travel = min(q.target_mm[0]-interval[0], interval[1]-q.target_mm[1]) if interval else None
        wall = 0. if abs(wall) < 1e-9 else wall
        row.update(interval_mm=interval, covers_target=reach, web_reserve_mm=wall,
                   travel_reserve_mm=travel, min_reserve_mm=min(wall, travel) if interval else None)
        if wall >= -1e-9 and reach:
            accepted.append(row)
    # Retain a working baseline. For otherwise equivalent samples keep the
    # smaller change. Millimetre margins are not a load or cost appraisal.
    field = "min_reserve_mm" if q.criterion == "min_reserve" else "web_reserve_mm"
    chosen = (accepted[0] if accepted and accepted[0]["inset_mm"] == 0 else
              max(accepted, key=lambda row: round(row[field], 9), default=None))
    return dict(study=study, criterion=q.criterion, samples=samples, accepted_mm=[r["inset_mm"] for r in accepted],
                chosen=chosen, original_motion=motion(q, matches, measured, 0.))


def modified_use(q, amount):
    use = q.baseline.model_copy(deep=True)
    spec = use.part
    if "SlotInset" in spec.parameters:
        raise ValueError("reserved parameter SlotInset already in use")
    spec.parameters["SlotInset"] = amount
    for group in spec.features:
        if group.feature != "hole" or group.type != "slot":
            continue
        if group.pattern or group.position_overrides or any(isinstance(x, str) for x, _ in group.positions):
            raise ValueError("slot editing requires explicit numeric X positions")
        group.positions = [(f"{x}{'-' if x > 0 else '+'}SlotInset", y) for x, y in group.positions]
    spec.part_no = use.source = q.part_no
    use.drawing.title_block.update(Project=q.project, designer="AI", revision="TRIAL")
    use.drawing.notes.insert(0, "两侧腰孔各向内移 [[=SlotInset]] mm，配套和行程待核。")
    return use
