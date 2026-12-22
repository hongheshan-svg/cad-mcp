"""Size the rear edge of an open cylinder seat without moving the active interfaces."""
from decimal import Decimal, ROUND_CEILING

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guided_axis import _Input
from .inline_mount import InlineMount, plan_inline_mount
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.part import CylinderSeat
from .ir.resolve import resolve_part
from .rules import check_part, hole_edge_screen_mm, summarize
from .slot_layout import Allowance, Length


class SeatBlank(_Input):
    basis: Label
    material: Label
    density_kg_m3: Length
    treatment: Label
    length_mm: Length
    width_mm: Length
    thickness_mm: Length
    row_inset_mm: Length
    row_bore_mm: Length
    pilot_mm: Length
    pilot_inset_mm: Length
    pocket_length_mm: Length
    pocket_width_mm: Length
    other_pocket_widths_mm: list[Length] = Field(max_length=16)
    floor_mm: Length
    root_mm: Length
    front_chamfer_mm: Length
    rear_chamfer_mm: Length
    mouth_chamfer_mm: Length
    fit: CylinderSeat

    @model_validator(mode="after")
    def usable(self):
        if self.fit.channel != "Channel" or self.fit.bore != "Pilot":
            raise ValueError("fit must refer to Channel and Pilot")
        if (self.floor_mm >= self.thickness_mm or self.root_mm*2 >= self.pocket_width_mm
                or self.root_mm >= self.pocket_length_mm
                or self.pocket_width_mm/2+self.mouth_chamfer_mm+self.front_chamfer_mm >= self.width_mm/2
                or self.rear_chamfer_mm+self.front_chamfer_mm >= self.length_mm
                or self.rear_chamfer_mm >= self.width_mm/2
                or self.row_inset_mm+self.row_bore_mm/2 >= self.length_mm-self.pocket_length_mm
                or self.row_inset_mm <= self.row_bore_mm/2):
            raise ValueError("inconsistent pocket, corner or row geometry")
        return self


class FootOption(_Input):
    code: Label
    width_mm: Length
    end_mm: Length
    bevel_mm: Length


class SeatExtension(_Input):
    mount: InlineMount
    seat: SeatBlank
    trial_no: str = Field(pattern=r"^TEST-[A-Za-z0-9_-]+$")
    options: list[FootOption] = Field(min_length=1, max_length=32)
    step_mm: Length = Field(ge=.001)
    edge_reserve_mm: Allowance
    limits_mm: dict[Label, Allowance] = Field(description="逐站给定可向后延长的上限，0 表示原座不可变")

    @model_validator(mode="after")
    def registered(self):
        m, s = self.mount, self.seat
        if not m.strip or not m.anchor or s.row_bore_mm != m.anchor.seat_bore_mm:
            raise ValueError("strip, anchor and matching seat bore required")
        if len({self.trial_no, self.trial_no+"-ASM", m.plate_no, m.spacer_no}) != 4:
            raise ValueError("distinct part numbers required")
        if len({v.code for v in self.options}) != len(self.options):
            raise ValueError("duplicate option")
        if self.limits_mm.keys() != {v.occurrence for v in m.sites}:
            raise ValueError("need one limit per occurrence")
        reach = s.length_mm-max(s.pocket_length_mm, s.front_chamfer_mm)-s.row_inset_mm
        if reach <= 0:
            raise ValueError("front corners may cut into the mounting row")
        baseline = 2*min(s.row_inset_mm, reach)
        for v in m.sites:
            if v.existing_grip_mm != s.thickness_mm or v.anchor_x_mm != m.sites[0].anchor_x_mm:
                raise ValueError("register the seat thickness and common hole row first")
            if abs(v.bearing_limit_mm-baseline) > 1e-6 or abs(m.strip.flat_width_mm-baseline) > 1e-6:
                raise ValueError("original support width not explained by this blank")
            if abs(m.strip.flat_end_mm-(s.width_mm-v.anchor_x_mm[-1])/2) > 1e-6:
                raise ValueError("verify row centering and end distances")
        return self


def _d(n):
    return Decimal(str(n))


def _seat(q, growth):
    s = q.seat
    row = q.mount.sites[0].anchor_x_mm
    params = dict(L0=s.length_mm, Back=s.row_inset_mm, Extra=growth, W=s.width_mm, T=s.thickness_mm,
                  Floor=s.floor_mm, Depth=s.pocket_length_mm, Gap=s.pocket_width_mm, PilotDia=s.pilot_mm,
                  Front=s.pilot_inset_mm, Drill=s.row_bore_mm, FrontC=s.front_chamfer_mm,
                  RearC=s.rear_chamfer_mm, Mouth=s.mouth_chamfer_mm, Root=s.root_mm)
    # Seat +X opens towards the actuator, +Y opposes the installed row.
    right = "(L0+Extra)/2"
    left = "-(L0+Extra)/2"
    holes = []
    for i, x in enumerate(row):
        params[f"Row{i}"] = row[-1]/2-x
        holes.append(["Back+Extra-(L0+Extra)/2", f"Row{i}"])

    def finish(name, kind, size, x, y, z):
        return dict(feature=kind, name=name, edges="points", size=size,
                    points=[[x, "-"+y, z], [x, y, z]])

    part = PartSpec(
        name="TrialChannelSeat", part_no=q.trial_no, title="开槽气缸座试算件",
        material=s.material, material_density_kg_m3=s.density_kg_m3,
        surface_treatment=s.treatment, parameters=params, cylinder_seat=s.fit,
        base=dict(type="extrude", profile=dict(shape="rect", width="L0+Extra", height="W"), thickness="T"),
        features=[
            dict(feature="pocket", name="Channel", face="top", depth="T-Floor",
                 profile=dict(shape="rect", width="Depth", height="Gap", center=["(L0+Extra-Depth)/2", 0.])),
            dict(feature="hole", name="Pilot", face="top", type="simple", size="PilotDia", at="Floor",
                 positions=[[right+"-Front", 0.]]),
            dict(feature="hole", name="Mounts", face="bottom", type="simple", size="Drill", positions=holes),
            finish("EndCorners", "chamfer", "FrontC", right, "W/2", "T/2"),
            finish("RearCorners", "chamfer", "RearC", left, "W/2", "T/2"),
            finish("RootRounds", "fillet", "Root", right+"-Depth", "Gap/2", "(T+Floor)/2"),
            finish("MouthBreak", "chamfer", "Mouth", right, "Gap/2", "(T+Floor)/2"),
        ])
    model = resolve_part(part)
    notes = ["后缘延长试算，按新毛坯制造。禁止投产，禁止修改原件。",
             "槽宽 [[=Gap]]，槽底厚 [[=Floor]]，槽根 2×R[[=Root]]，槽口两棱 C[[=Mouth]]。",
             "开口端外角 2×C[[=FrontC]]，后缘两外角 C[[=RearC]]。开口端与孔排基准不动。",
             "孔排距新后缘 [[=Back+Extra]]，导向孔中心距开口端 [[=Front]]。"]
    if any(w != s.pocket_width_mm for w in s.other_pocket_widths_mm):
        notes.append("槽宽存在版本冲突，按试算输入建模，须核定配合件及图纸版次。")
    drawing = DrawingSpec(model=part.name, sheet="A2", scale="auto", projection="first_angle",
                          views=[dict(type=k) for k in ("front", "top", "left", "iso")],
                          sections=[dict(kind="full", view="front", through=["Pilot"])],
                          title_block=dict(designer="AI", revision=q.mount.revision, Quantity=str(len(q.mount.sites))),
                          hole_table=True, notes=notes)
    return dict(part=part.model_dump(mode="json"), drawing=drawing.for_ai().planning_payload(),
                rules=summarize(check_part(model))), model


def _trial(q, option):
    s, m = q.seat, q.mount
    strip = m.strip
    half = _d(option.width_mm)/2-_d(option.bevel_mm)
    end = _d(option.end_mm)
    reserve, error = _d(q.edge_reserve_mm), _d(strip.placement_error_mm)
    rear = _d(s.row_inset_mm)
    forward = _d(s.length_mm)-_d(max(s.pocket_length_mm, s.front_chamfer_mm))-rear
    outer = (_d(s.width_mm)-_d(m.sites[0].anchor_x_mm[-1]))/2
    side = outer-end-error
    # Both in-plane placement components may take their worst values together.
    # The chamfer normal is at 45 degrees, so a normal reserve r costs sqrt(2)*r in x+y.
    root2 = Decimal(2).sqrt()
    radius = _d(s.row_bore_mm)/2+_d(hole_edge_screen_mm(s.row_bore_mm))+reserve
    need = dict(rear=half+error+reserve-rear,
                corner=half+error+_d(s.rear_chamfer_mm)+reserve*root2-side-rear,
                row_edge=radius-rear, row_corner=radius*root2+_d(s.rear_chamfer_mm)-outer-rear)
    step = _d(q.step_mm)
    delta = (max(Decimal(0), *need.values())/step).to_integral_value(rounding=ROUND_CEILING)*step
    margins = dict(rear=rear+delta-half-error, forward=forward-half-error, end=side,
                   corner=(rear+delta-half-error+side-_d(s.rear_chamfer_mm))/root2)
    issues = [k for k, v in margins.items() if v < reserve]
    support_wall = min(half, end)-_d(m.anchor_clearance_mm)/2
    if support_wall < _d(hole_edge_screen_mm(m.anchor_clearance_mm))+reserve:
        issues.append("support_edge")
    if outer < radius:
        issues.append("seat_end_wall")
    if forward < radius:
        issues.append("seat_forward_wall")
    remaining = {k: float(_d(v)-delta) for k, v in q.limits_mm.items()}
    issues.extend(k+":extension_limit" for k, v in remaining.items() if v < 0)
    report = dict(code=option.code, issues=issues, extension_mm=float(delta), support_wall_mm=float(support_wall),
                  minimum_extension_mm={k: float(v) for k, v in need.items()},
                  contact_margins_mm={k: float(v) for k, v in margins.items()}, extension_remaining_mm=remaining)
    if issues:
        return report, None
    # The new plane is specific to this blank. Do not carry its dimensions to the original assembly.
    request = m.model_dump(mode="json")
    width = float(2*min(rear+delta, forward))
    for site in request["sites"]:
        site["bearing_limit_mm"] = width
    request["strip"].update(option.model_dump(exclude={"code"}), basis=s.basis, flat_width_mm=width,
                            flat_end_mm=float(outer))
    mount = plan_inline_mount(request)
    issues.extend(mount["issues"])
    if issues:
        return report, None
    seat, model = _seat(q, float(delta))
    if seat["rules"]["errors"]:
        issues.append("seat_rules")
        report["seat_rules"] = seat["rules"]
        return report, None
    specs = dict(mount["specs"], seat=seat)
    report["strip_volume_mm3"] = resolve_part(PartSpec.model_validate(specs["spacer"]["part"])).volume_mm3
    report["seat_mass_kg"] = model.mass_kg
    return report, dict(specs=specs, mount={k: v for k, v in mount.items() if k != "specs"})


def _assembly(q, report, trial):
    """One station, with its origin on the first anchor at the seat/strip interface."""
    s, m = q.seat, q.mount
    center = m.sites[0].anchor_x_mm[-1]/2
    shift = s.length_mm/2-s.row_inset_mm-report["extension_mm"]/2
    height = trial["mount"]["spacer_height_mm"]
    parts = trial["specs"]

    def component(key, xyz, angle=0.):
        return dict(id=key, source="part:"+parts[key]["part"]["name"],
                    place=dict(offset=xyz, rotate=[0., 0., angle]))

    assembly = AssemblySpec(name="TrialValveMount", part_no=q.trial_no+"-ASM", title="阀安装支承组件试算",
                            components=[component("seat", [center, shift, -s.thickness_mm], 90.),
                                        component("spacer", [center, 0., 0.]),
                                        component("plate", [0., 0., height])])
    drawing = DrawingSpec(model=assembly.name, sheet="A2", scale="auto", sections="none",
                          views=[dict(type=k) for k in ("front", "top", "left", "iso")],
                          projection="first_angle", bom_table=True, balloons=True,
                          title_block=dict(designer="AI", revision=m.revision, Quantity=str(len(m.sites))),
                          notes=["仅供试算，禁止投产。明细表仅列单站三种自制件。",
                                 "支承条窄面贴座。逐孔复核同轴、接触及螺钉有效啮合。",
                                 "未含阀、紧固件及导轨，槽宽版次、支承与受力待核。"])
    return dict(assembly=assembly.model_dump(mode="json"), drawing=drawing.for_ai().planning_payload())


def trial_seat_extension(request):
    q = SeatExtension.model_validate(request)
    s, m = q.seat, q.mount
    results = [_trial(q, option) for option in q.options]
    feasible = [(r, item) for r, item in results if item]
    best = min(feasible, key=lambda pair: (pair[0]["extension_mm"], pair[0]["strip_volume_mm3"],
                                           pair[0]["code"]), default=None)
    if best:
        best[1]["station"] = _assembly(q, *best)
    screen = hole_edge_screen_mm(m.anchor_clearance_mm)
    half = min(s.row_inset_mm, s.length_mm-s.row_inset_mm-s.pocket_length_mm, m.strip.flat_width_mm/2,
               *(v.bearing_limit_mm/2 for v in m.sites))
    ceiling = half-m.strip.placement_error_mm-m.anchor_clearance_mm/2
    # Even with freely chosen stock, both half-width and end must enclose the minimum disk.
    reserve = _d(q.edge_reserve_mm)
    reach = _d(m.anchor_clearance_mm)/2+_d(screen)+reserve+_d(m.strip.placement_error_mm)
    outer = (_d(s.width_mm)-_d(m.sites[0].anchor_x_mm[-1]))/2
    minimum = max(Decimal(0), reach+reserve-_d(s.row_inset_mm),
                  2*reach+_d(s.rear_chamfer_mm)+reserve*Decimal(2).sqrt()-outer-_d(s.row_inset_mm))
    step = _d(q.step_mm)
    lower = (minimum/step).to_integral_value(rounding=ROUND_CEILING)*step
    pending = ["source_geometry_and_revision", "whole_assembly_and_tools", "preload_strength_and_vibration",
               "tolerance_stack", "cost_and_process", "guide_support"]
    if any(w != s.pocket_width_mm for w in s.other_pocket_widths_mm):
        pending.append("pocket_width_conflict")
    return dict(status="hold", pending=pending, production_release=False, purchase_authorized=False,
                motion_authorized=False, inputs=q.model_dump(mode="json"), original_wall_ceiling_mm=ceiling,
                edge_screen_mm=screen, support_extension_lower_bound_mm=float(lower),
                candidates=[r for r, _ in results],
                order=["extension_mm", "strip_volume_mm3", "code"],
                selected=best[0]["code"] if best else None, trial=best[1] if best else None)
