"""Removable plate hooks on a receiver. Nominal, one-direction screening only."""
from copy import deepcopy
from math import hypot
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir import PartSpec
from .ir.common import Strict
from .ir.resolve import Box, resolve_part
from .library import Library
from .landing_stand import LandingStand, _Size, plan_landing_stand
from .rules import check_part
from .selection_order import screening_only
from .slot_layout import Allowance, Length, Position


class HookGrip(Strict):
    basis: Label
    length_mm: _Size = Field(description="头下长度，假设全螺纹")
    extra_mm: Allowance = Field(description="垫圈等附加夹持厚度")
    loss_mm: Allowance = Field(description="入口倒角、不完整牙及公差损失总上界")
    minimum_mm: Length = Field(description="所需最小有效啮合长度，须有载荷和材料依据")
    outside_limit_mm: Length = Field(description="从立板外壁起允许的单侧凸出上限，须扣除对面附件及安装余量")


class HookFastener(Strict):
    code: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,80}$", description="全螺纹圆柱头库件编码，不含 lib: 前缀")
    tip_gaps_mm: list[Length] = Field(min_length=1, max_length=12, description="正面平推时，螺尖距挂片内侧的退让量")


class BeamHook(Strict):
    stand: LandingStand = Field(description="新试件名，只给一个候选顶板厚度")
    basis: Label
    beam_setback_mm: _Size = Field(description="接架后端到梁近面的水平距离")
    beam_width_mm: _Size
    underside_mm: Position = Field(description="承接面向下到梁底的有符号距离")
    back_flat_top_mm: Position = Field(description="梁背可接触平面的上缘深度")
    back_flat_bottom_mm: Position
    back_gap_mm: Length
    under_gap_mm: Length
    lip_top_mm: Position
    lip_width_mm: _Size
    bridge_depth_mm: _Size
    thickness_mm: _Size
    ear_length_mm: _Size
    ear_bottom_mm: _Size
    bolt_x_mm: tuple[Length, Length] = Field(description="从立板后缘向前量，按升序")
    bolt_down_mm: _Size
    screw: Literal["M4", "M5", "M6", "M8", "M10"]
    edge_web_mm: Length = Field(description="圆孔边界与轮廓之间的最小实料")
    install_drop_mm: Length
    install_clearance_mm: Allowance
    tool_radius_mm: Length = Field(description="横向工具沿立板平面的回转半径")
    tool_depth_mm: Length = Field(description="工具轴向占用。有 fastener 时从螺钉头顶量，否则从挂片内侧量")
    fastener: HookFastener | None = None
    grip: HookGrip | None = None
    web_trials_mm: list[_Size] = Field(default_factory=list, max_length=8, description="另试新制立板厚度，保持外宽不变")

    @model_validator(mode="after")
    def dimensions(self):
        if self.fastener and (not self.grip or self.grip.extra_mm):
            raise ValueError("screw trial requires a grip without additional layers")
        if len(self.stand.decks_mm) != 1:
            raise ValueError("select one deck for the hook trial")
        length, width = self.stand.size()
        top = self.underside_mm+self.under_gap_mm
        if not self.back_flat_top_mm <= self.lip_top_mm < self.back_flat_bottom_mm <= self.underside_mm:
            raise ValueError("hook lip must overlap the registered rear flat")
        if not top+self.bridge_depth_mm < self.bolt_down_mm < self.ear_bottom_mm:
            raise ValueError("put the bolt row in the full mounting ear below the bridge")
        if not self.bolt_x_mm[0] < self.bolt_x_mm[1] < self.ear_length_mm <= length:
            raise ValueError("bolt row outside mounting ear or plate")
        if 2*(self.stand.web_mm+self.thickness_mm) >= width:
            raise ValueError("opposite hooks overlap")
        if len(set([self.stand.web_mm, *self.web_trials_mm])) != 1+len(self.web_trials_mm):
            raise ValueError("duplicate web thickness")
        if any(2*(t+self.thickness_mm) >= width for t in self.web_trials_mm):
            raise ValueError("opposite trial hooks overlap")
        return self


def _trial(req, stand_trial, outline):
    stand = req.stand
    length, width = stand.size()
    deck, = stand.decks_mm
    steps = deepcopy(stand_trial["trial_steps"])
    parts = {s["spec"]["name"]: s for s in steps if s["spec"]["kind"] == "part"}
    asm = next(s for s in steps if s["spec"]["kind"] == "assembly")
    spec = asm["spec"]
    side = next(c for c in spec["components"] if c["id"] == "SideA")
    web = deepcopy(parts[side["source"][5:]]["spec"])
    name = spec["name"]
    web.update(name=name+"-Web", part_no=name+"-Web", title="挂接立板")
    height = stand.height_mm-stand.base_mm-deck
    web["features"] = [dict(feature="hole", name="MountTap", type="tapped", size=req.screw,
                            positions=[[x-length/2, req.bolt_down_mm-deck-height/2] for x in req.bolt_x_mm])]
    hook = dict(kind="part", name=name+"-Hook", title="可拆梁钩试片", part_no=name+"-Hook",
                material=stand.material, material_density_kg_m3=stand.density_kg_m3,
                parameters=dict(Thickness=req.thickness_mm),
                base=dict(type="extrude", thickness="Thickness", profile=dict(shape="polygon", points=outline)),
                features=[dict(feature="hole", name="MountFree", type="clearance", size=req.screw,
                               positions=[[x, req.bolt_down_mm] for x in req.bolt_x_mm])])
    for c in spec["components"]:
        if c["id"] in ("SideA", "SideB"):
            c["source"] = "part:"+web["name"]
    inner = width/2-stand.web_mm
    for key, y in (("HookA", inner), ("HookB", -inner+req.thickness_mm)):
        spec["components"].append(dict(id=key, source="part:"+hook["name"],
                                       place=dict(offset=[-length/2, y, 0], rotate=[90, 0, 0])))
    # A plain web may previously have shared its blank with the deck or base.
    models = {c["source"][5:] for c in spec["components"]}
    rows = [row for k, row in parts.items() if k in models]
    for part in (web, hook):
        resolved = resolve_part(PartSpec.model_validate(part))
        rows.append(dict(spec=part, expect=dict(bbox_mm=list(resolved.bbox.size), bbox_tol_mm=.001,
                                               volume_mm3=resolved.volume_mm3, volume_tol_mm3=.01)))
    asm["expect"]["bbox_mm"][0] = length-outline[0][0]
    rows.append(asm)
    drawings = [dict(spec=dict(kind="drawing", model=row["spec"]["name"],
                               title_block=dict(designer="AI", revision="TRIAL")), expect=dict(pdf_pages=1))
                for row in rows]
    return rows+drawings, resolved.holes[0].drill


def _load(req, duty, reach):
    # Single hook accepts all +X load and the entire rear uplift demand.
    # No credit for self-weight, friction or bearing above ground.
    length, _ = req.stand.size()
    pull = duty.horizontal_N
    lift = pull*duty.force_height_mm/length
    a, b = req.bolt_x_mm
    t, h = req.thickness_mm, req.bridge_depth_mm
    throat = req.underside_mm+req.under_gap_mm
    arm = reach+req.lip_width_mm
    lip = 6*pull*(throat-req.lip_top_mm)/(t*req.lip_width_mm**2)
    root = pull*(throat+h/2-req.lip_top_mm)+lift*arm
    bridge = pull/(t*h)+6*root/(t*h**2)
    moment = pull*(req.bolt_down_mm-req.lip_top_mm)+lift*(arm+(a+b)/2)
    peak = hypot(pull/2, lift/2+moment/(b-a))
    return dict(pull_N=pull, rear_hold_down_N=lift, bolt_group_moment_bound_Nmm=moment,
                bolt_shear_bound_N=peak, lip_nominal_MPa=lip, bridge_nominal_MPa=bridge,
                nominal_bending_hold=max(lip, bridge) > req.stand.allowable_MPa)


def _grip(req, wall):
    g = req.grip
    if g is None:
        return None
    insertion = g.length_mm-req.thickness_mm-g.extra_mm
    effective = max(0., min(insertion, wall)-g.loss_mm)
    protrusion = max(0., insertion-wall)
    return dict(basis=g.basis, effective_mm=effective, protrusion_mm=protrusion,
                engagement_ok=effective >= g.minimum_mm, outside_ok=protrusion < g.outside_limit_mm-1e-7)


def hook_catalog(req, library):
    code = req.fastener.code
    return socket_catalog(library, code, req.grip.length_mm, float(req.screw[1:]))


def socket_catalog(library, code, length=None, diameter=None):
    item = library.get(code)
    if len(item.threads) != 1 or item.parameters:
        raise ValueError("expected a dimensioned, non-parametric catalog screw")
    if length is None:
        length = -item.threads[0][0]
    if diameter is None:
        diameter = item.threads[0][2]
    ref = item.references.get("CS_Head")
    if (item.category != "standard" or not ref or any((*ref.origin, *ref.rotate))
            or len(item.revolve) != 2 or item.threads != [(-length, 0., diameter)]
            or item.revolve[1] != (-length, 0., diameter, 0.)):
        raise ValueError("expected a matching full-thread screw with a head seat at the origin")
    start, height, head, bore = item.revolve[0]
    socket = library.items[code].get("socket_mm")
    if (start or bore or height <= 0 or head <= diameter or not socket
            or item.bbox != Box(-head/2, head/2, -head/2, head/2, -length, height)):
        raise ValueError("expected a solid socket head with known dimensions")
    return item, socket


def _install(req, steps, clearance, library, issues):
    item, socket = hook_catalog(req, library)
    diameter = item.threads[0][2]
    _, height, head, _ = item.revolve[0]
    stand = req.stand
    length, width = stand.size()
    wall = stand.web_mm
    inner = width/2-wall
    seat = inner-req.thickness_mm
    reach = req.grip.length_mm
    z = req.bolt_down_mm
    a, b = req.bolt_x_mm
    tool = req.tool_radius_mm
    limit = req.install_clearance_mm+1e-7
    radial = (clearance-diameter)/2
    if radial <= limit or head <= clearance:
        issues.append("screw_clearance")
    if min(a, req.ear_length_mm-b, z-req.underside_mm-req.under_gap_mm,
           req.ear_bottom_mm-z) <= head/2+limit:
        issues.append("head_seat")
    if b-a <= head/2+max(tool, head/2)+limit:
        issues.append("adjacent_head")
    # Last screw inserted with the opposite row already occupied. Feed along -X,
    # drive outwards along Y. The driver is measured behind the head.
    options = []
    for gap in req.fastener.tip_gaps_mm:
        travel = reach+gap
        reserve = 2*seat-2*height-travel-req.tool_depth_mm
        orders = []
        if min(gap, reserve) > limit:
            orders.append([a, b])
            if gap-height > limit:
                orders.append([b, a])
        options.append(dict(tip_gap_mm=gap, drive_mm=travel, opposite_gap_mm=reserve,
                            reverse_head_margin_mm=gap-height, candidate_orders_mm=orders))
    if not any(opt["candidate_orders_mm"] for opt in options):
        issues.append("front_feed")
    asm = next(s for s in steps if s["spec"]["kind"] == "assembly")
    spec = asm["spec"]
    part = next(s["spec"] for s in steps if s["spec"].get("name") == spec["name"]+"-Web")
    pilot = resolve_part(PartSpec.model_validate(part)).holes[0].drill
    if not pilot < diameter:
        issues.append("thread_pilot")
    if min(wall, reach-req.thickness_mm-socket["tip_chamfer"]) < req.grip.minimum_mm:
        issues.append("thread_end")
    spec["mounting_sites"] = []
    for side, sign in (("A", 1), ("B", -1)):
        for n, u in enumerate((a, b), 1):
            x = u-length/2
            spec["components"].append(dict(id=f"Bolt{side}{n}", source="lib:"+item.code,
                                           place=dict(align="CS_Head", offset=[x, sign*seat, z],
                                                      rotate=[90*sign, 0, 0])))
            spec["mounting_sites"].append(dict(tap="Side"+side, plate="Hook"+side, hole_type="plain",
                                               entry_mm=[x, sign*inner, z], inward=[0, sign, 0],
                                               drill_diameter_mm=pilot, drill_depth_mm=wall,
                                               clearance_diameter_mm=clearance, web_mm=req.thickness_mm))
    asm["expect"]["bbox_mm"][1] = max(width, 2*(seat+reach))
    return dict(code=item.code, radial_gap_mm=radial, head_height_mm=height, head_diameter_mm=head,
                reference="front_minus_x_then_outward_y", options=options, thread_verified=False,
                native_file_verified=False, scope="nominal_access_only")


@screening_only
def plan_beam_hook(req: BeamHook, library: Library | None = None):
    parent = plan_landing_stand(req.stand)["trials"][0]
    depth = req.underside_mm+req.under_gap_mm
    reach = req.beam_setback_mm+req.beam_width_mm+req.back_gap_mm
    back = -reach-req.lip_width_mm
    end, bottom = req.ear_length_mm, req.ear_bottom_mm
    heel = depth+req.bridge_depth_mm
    outline = [(back, req.lip_top_mm), (-reach, req.lip_top_mm), (-reach, depth),
               (end, depth), (end, bottom), (0., bottom), (0., heel), (back, heel)]
    stand = req.stand
    length, width = stand.size()
    a, b = req.bolt_x_mm
    z = req.bolt_down_mm
    floor = stand.height_mm-stand.base_mm
    low = req.underside_mm-req.lip_top_mm
    high = floor-bottom
    margins = dict(pass_under=req.install_drop_mm-low, above_base=high-req.install_drop_mm,
                   below_deck=depth-stand.decks_mm[0], behind_beam=req.back_gap_mm,
                   under_beam=req.under_gap_mm)
    issues = [k for k, v in margins.items() if v <= req.install_clearance_mm+1e-7]
    steps = []
    findings = []
    installation = None
    if depth >= stand.decks_mm[0] and bottom < floor:
        steps, drill = _trial(req, parent, outline)
        if req.fastener:
            library = library or Library.default()
            installation = _install(req, steps, drill, library, issues)
        for row in steps:
            if row["spec"]["kind"] == "part":
                part = resolve_part(PartSpec.model_validate(row["spec"]))
                findings.extend(dict(model=part.name, **r) for r in check_part(part))
        if any(r["severity"] == "error" for r in findings):
            issues.append("part_rules")
        web = min(a, end-b, z-depth, bottom-z, z-stand.decks_mm[0], floor-z)-drill/2
        if min(web, b-a-drill) < req.edge_web_mm:
            issues.append("hole_ligament")
        if min(z-stand.decks_mm[0], floor-z, b-a-drill/2) <= req.tool_radius_mm+req.install_clearance_mm:
            issues.append("tool_swing")
        if width-2*(req.thickness_mm+stand.web_mm) <= req.tool_depth_mm+req.install_clearance_mm:
            issues.append("tool_depth")
    else:
        issues.append("ear_interference")
    loads = {key: _load(req, duty, reach) for key, duty in stand.duties.items()}
    if any(r["nominal_bending_hold"] for r in loads.values()):
        issues.append("nominal_bending")
    grip = _grip(req, stand.web_mm)
    if grip and not (grip["engagement_ok"] and grip["outside_ok"]):
        issues.append("screw_grip")
    trials = []
    for i, wall in enumerate(req.web_trials_mm, 1):
        trial = stand.model_copy(update={"web_mm": wall, "name": f"{stand.name}-W{i}"})
        other = plan_beam_hook(req.model_copy(update={"stand": trial, "web_trials_mm": []}), library)
        trials.append(dict(web_mm=wall, profile_center_offset_mm=width/2-wall-req.thickness_mm/2,
                           grip=other["grip"], findings=other["findings"], holds=other["holds"]))
    return dict(basis=req.basis, outline_mm=outline, nominal_gaps_mm=margins,
                grip=grip, findings=findings, web_trials=trials, installation=installation,
                drop_limits_mm=[low+req.install_clearance_mm, high-req.install_clearance_mm],
                checks=loads, stand_before_hook=parent["duties"], holds=issues, trial_steps=[] if issues else steps,
                coverage="positive_local_x_pull_only", status="hold", motion_authorized=False,
                unresolved=["反向与沿梁移动、脱钩和间隙冲击", "机架承载、梁壁局部变形和紧固防松",
                            "板件缺口、撬力、螺纹啮合及工具通道", "地面共面、门净距、满箱载荷与重心"])
