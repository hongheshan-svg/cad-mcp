"""Bench plate for individually adjusted axial switches facing one translating flat target."""
import math
from fractions import Fraction

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .rules import check_part, summarize
from .slot_layout import Allowance, Length, Position


class TargetState(Strict):
    name: Label
    travel_mm: tuple[Position, Position] = Field(description="靶面向开关靠近为正，含该状态所有定位及传递偏差")


class SwitchMount(Strict):
    body_max_mm: Length
    bore_mm: Length
    bore_error_mm: Allowance
    bearing_diameter_mm: Length = Field(description="压紧件有效外径下界，另核内孔与承压")
    tool_diameter_mm: Length = Field(description="两侧紧固件与装拆工具的同轴包络直径上界")


class SwitchPlate(Strict):
    basis: Label
    part_no: Label
    revision: Label
    material: Label
    treatment: Label
    states: list[TargetState] = Field(min_length=2, max_length=7)
    peak_travel_mm: Position = Field(description="全行程含越位时靶面最靠近开关的位置")
    guaranteed_on_mm: Length = Field(description="针对当前靶材和面积保证接通的最大间隙，含回差与环境影响")
    guaranteed_off_mm: Length = Field(description="保证断开的最小间隙，含回差与环境影响")
    min_gap_mm: Length
    setting_error_mm: Allowance = Field(description="开关面实际轴向定位与设定值的偏差上界，含支架、调节和锁紧偏差")
    setting_step_mm: Length = Field(ge=0.000001)
    plate_face_mm: Position = Field(description="靶面零位至板前面的轴向距离")
    projection_mm: tuple[Length, Length] = Field(description="扣除板厚、两端螺母、接线和误差后可用的前伸范围")
    switch: SwitchMount
    fixing: SwitchMount
    fixing_pitch_mm: Length
    axis_error_mm: Allowance = Field(description="单轴线径向总偏差，含加工、配合浮动、装配、靶面偏心与倾斜折算")
    min_pitch_mm: Length = Field(description="开关间防互扰中心距下界")
    target_mm: tuple[Length, Length] = Field(description="全程居中、平行且无缺口的靶面保证宽高")
    sensing_radius_mm: Length = Field(description="单个开关要求完整覆盖的最小靶面半径")
    thickness_mm: Length
    stock_limit_mm: tuple[Length, Length]
    radial_clearance_mm: Allowance
    tool_gap_mm: Allowance
    web_mm: Length
    layout_step_mm: Length = Field(ge=0.001)
    readback: RouteExport | None = None

    @model_validator(mode="after")
    def bounds(self):
        if self.guaranteed_off_mm <= self.guaranteed_on_mm or self.min_gap_mm > self.guaranteed_on_mm:
            raise ValueError("require clearance <= guaranteed on < guaranteed off")
        if self.projection_mm[0] > self.projection_mm[1]:
            raise ValueError("reversed projection range")
        if len({s.name.casefold() for s in self.states}) != len(self.states):
            raise ValueError("state names must be distinct")
        for s in self.states:
            if not s.travel_mm[0] <= s.travel_mm[1] <= self.peak_travel_mm:
                raise ValueError("invalid state interval or missing peak travel")
        return self


def _q(v):
    return Fraction(str(v))


def _channel(q, far, near):
    # Gap = switch face coordinate minus travel. Critical endpoints differ
    # for release, pickup and avoiding impact during overrun.
    error, step = _q(q.setting_error_mm), _q(q.setting_step_mm)
    face = _q(q.plate_face_mm)
    lo = max(_q(far.travel_mm[1])+_q(q.guaranteed_off_mm)+error,
             _q(q.peak_travel_mm)+_q(q.min_gap_mm)+error, face-_q(q.projection_mm[1]))
    hi = min(_q(near.travel_mm[0])+_q(q.guaranteed_on_mm)-error, face-_q(q.projection_mm[0]))
    first, last = math.ceil(lo/step), math.floor(hi/step)
    r = dict(off_through=far.name, on_from=near.name, low_mm=float(lo), high_mm=float(hi),
             width_mm=float(hi-lo), issues=[])
    if far.travel_mm[1] >= near.travel_mm[0]:
        r["issues"].append("state_overlap")
    if first > last:
        r["issues"].append("no_setting_window" if lo > hi else "no_grid_point")
        return r
    # Pick the grid point with maximum minimum slack to both limits.
    middle = (lo+hi)/2
    tick = min({(first+last)//2, (first+last+1)//2}, key=lambda n: (abs(n*step-middle), n))
    setting = tick*step
    return dict(r, setting_mm=float(setting), projection_mm=float(face-setting),
                margin_mm=float(min(setting-lo, hi-setting)),
                guaranteed_off_through_mm=float(setting-error-_q(q.guaranteed_off_mm)),
                guaranteed_on_from_mm=float(setting+error-_q(q.guaranteed_on_mm)),
                minimum_gap_mm=float(setting-error-_q(q.peak_travel_mm)),
                off_gap_lower_mm=float(setting-error-_q(far.travel_mm[1])),
                on_gap_upper_mm=float(setting+error-_q(near.travel_mm[0])))


def _layout(q, n, issues):
    error, web, gap = map(_q, (q.axis_error_mm, q.web_mm, q.tool_gap_mm))
    step = _q(q.layout_step_mm)

    def ceil(v):
        return step*math.ceil(v/step)

    def mount(m, label):
        bore, tol = _q(m.bore_mm), _q(m.bore_error_mm)
        tool, seat = _q(m.tool_diameter_mm), _q(m.bearing_diameter_mm)
        if bore-tol < _q(m.body_max_mm)+2*_q(q.radial_clearance_mm):
            issues.append(label+"_fit")
        if seat <= bore+tol+2*error or tool < seat:
            issues.append(label+"_bearing")
        return (bore+tol)/2, tool/2

    rs, ts = mount(q.switch, "switch")
    rb, tb = mount(q.fixing, "fixing")
    pitch = ceil(max(_q(q.min_pitch_mm), 2*rs+web, 2*ts+gap)+2*error)
    x = pitch*(n-1)/2
    b = _q(q.fixing_pitch_mm)/2
    if b-x < max(rs+rb+web, ts+tb+gap)+2*error:
        issues.append("fixing_pitch")
    radius = _q(q.sensing_radius_mm)+error
    if _q(q.target_mm[0])/2 < x+radius or _q(q.target_mm[1])/2 < radius:
        issues.append("target_coverage")
    # Reserve full tool circles on the plate so the local bearing surfaces
    # are not cut off at an edge. Nearby equipment still requires checking.
    side = max(rs+web, ts)+error
    end = max(rb+web, tb)+error
    length, width = ceil(2*max(x+side, b+end)), ceil(2*max(side, end))
    if length > _q(q.stock_limit_mm[0]) or width > _q(q.stock_limit_mm[1]):
        issues.append("stock_limit")
    return dict(length_mm=float(length), width_mm=float(width), pitch_mm=float(pitch) if n > 1 else None,
                switch_x_mm=[float(i*pitch-x) for i in range(n)], fixing_x_mm=[-float(b), float(b)],
                target_required_mm=[float(2*(x+radius)), float(2*radius)])


def _trial(q, layout):
    n = len(layout["switch_x_mm"])
    params = dict(L=layout["length_mm"], W=layout["width_mm"], T=q.thickness_mm,
                  SensorD=q.switch.bore_mm, BoltD=q.fixing.bore_mm, BoltPitch=q.fixing_pitch_mm)
    if n > 1:
        params["SensorPitch"] = layout["pitch_mm"]
    positions = [[f"SensorPitch*({2*i-n+1})/2" if n > 1 else 0, 0] for i in range(n)]
    part = PartSpec(name="AxialSwitchPlate", part_no=q.part_no, title="轴向检测开关试验板",
                    material=q.material, surface_treatment=q.treatment, parameters=params,
                    base=dict(type="extrude", profile=dict(shape="rect", width="L", height="W"), thickness="T"),
                    features=[dict(feature="hole", name="Sensors", type="simple", face="top",
                                   size="SensorD", depth="through", positions=positions),
                              dict(feature="hole", name="Mount", type="simple", face="top",
                                   size="BoltD", depth="through", positions=[["-BoltPitch/2", 0], ["BoltPitch/2", 0]])])
    rules = summarize(check_part(resolve_part(part)))
    sheet = DrawingSpec(model=part.name, sheet="A3", projection="first_angle", sections="none",
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                        title_block=dict(designer="AI", revision=q.revision, Quantity="1"),
                        notes=["仅供台架试装，禁止投产或带载。", "两端为安装孔，中间为检测孔。",
                               "按正视方位由左至右编号，逐只调节。", "锁紧后复测间隙与通断，另核防松。",
                               "开关、靶板和紧固件另配。"])
    return dict(part=part.model_dump(mode="json"), drawing=sheet.for_ai().planning_payload()), rules


def _reference(q, layout):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    from .learn.step_access import _cylinder

    a, b, t = layout["length_mm"], layout["width_mm"], q.thickness_mm
    solid = BRepPrimAPI_MakeBox(gp_Pnt(-a/2, -b/2, 0), a, b, t).Solid()
    for name, mount in (("switch_x_mm", q.switch), ("fixing_x_mm", q.fixing)):
        for x in layout[name]:
            cutter = _cylinder((x, 0, 0), (0, 0, 1), mount.bore_mm/2, -1, t+1)
            solid = BRepAlgoAPI_Cut(solid, cutter).Shape()
    return solid


def _state_checks(q, states, channels):
    rows = []
    for i, state in enumerate(states):
        code = "1"*i+"0"*(len(channels)-i)
        # A single stuck bit can mimic a neighbouring valid position.
        aliases = [dict(channel=max(i, j), stuck_at=int(j > i), appears_as=states[j].name)
                   for j in (i-1, i+1) if 0 <= j < len(states)]
        gaps = []
        for channel in channels:
            if "setting_mm" not in channel:
                gaps.append(None)
                continue
            setting = _q(channel["setting_mm"])
            error = _q(q.setting_error_mm)
            low = setting-error-_q(state.travel_mm[1])
            high = setting+error-_q(state.travel_mm[0])
            gaps.append([float(low), float(high)])
        rows.append(dict(name=state.name, target_code=code, gaps_mm=gaps, single_fault_aliases=aliases))
    return rows


def plan_switch_plate(request: SwitchPlate, exported=None):
    q = request
    if (q.readback is None) != (exported is None):
        raise ValueError("require matching plate export and readback")
    states = sorted(q.states, key=lambda s: s.travel_mm)
    channels = [_channel(q, a, b) for a, b in zip(states, states[1:])]
    issues = list(dict.fromkeys(i for c in channels for i in c["issues"]))
    layout = _layout(q, len(channels), issues)
    rows = _state_checks(q, states, channels)
    trial = rules = comparison = None
    if not issues:
        trial, rules = _trial(q, layout)
        if not rules["passed"]:
            issues.append("part_rules")
            trial = None
    if not issues and exported is not None:
        from .learn.step_pair import _read
        from .learn.step_sections import _compare_solid

        comparison = _compare_solid(_read(exported), _reference(q, layout))
        comparison["source"] = q.readback.model_dump(mode="json")
        if not comparison["matched"]:
            issues.append("plate_geometry")
            trial = None
    return dict(ok=True, status="hold" if issues else "bench_trial", issues=issues, channels=channels,
                states=rows, layout=layout, trial=trial, rules=rules, readback=comparison, scope="static_axial_planar_target",
                sensor_verified=False, fault_tolerant=False, installation_verified=False, motion_authorized=False,
                purchase_authorized=False, production_release=False)
