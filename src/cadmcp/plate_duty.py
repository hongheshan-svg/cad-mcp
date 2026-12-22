"""Screen complete tooling and tightening plans for a registered trial plate."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .joint_loads import PointForce, Scalar, Vector, _cross, _sub, _sum
from .joint_preload import JointLoad, Positive, PreloadLimits, preload_window
from .ring_plate import _Score
from .selection_order import Priorities, shortlist


class RowAction(PointForce):
    application: Literal["plate", "station"] = Field(description="作用点随板平移或固定，力方向以板坐标轴表示")


class RowPressure(Strict):
    differential_MPa: Positive
    projected_area_mm2: Positive
    center_mm: tuple[Scalar, Scalar]
    outward: bool = Field(strict=True)
    application: Literal["plate", "station"]
    basis: Label = Field(description="该排实际承受的压差、投影面积、中心和传力路径，禁止直接代入气源压力")


class RowDuty(Strict):
    case: Label
    factor: float = Field(ge=1, le=1e4, strict=True)
    actions: list[RowAction] = Field(default_factory=list, max_length=48)
    pressure: RowPressure | None = None
    couple_Nmm: Vector = (0., 0., 0.)

    @model_validator(mode="after")
    def nonempty(self):
        if not self.pressure and not any(self.couple_Nmm) and not any(any(f.force_N) for f in self.actions):
            raise ValueError("provide a load on the pair")
        return self


class JointDuty(Strict):
    seat: Label
    basis: Label = Field(description="本组实际传力路径、工况与载荷系数依据")
    residual_min_N: Positive | None = None
    critical: list[JointLoad] = Field(default_factory=list, max_length=32,
                                     description="外部已计入偏心、撬力与分配的最不利单钉包络")
    row: list[RowDuty] = Field(default_factory=list, max_length=32,
                               description="仅两钉等刚度试算。坐标原点在板贴合面，不能分配绕排轴力偶")

    @model_validator(mode="after")
    def scope(self):
        if self.row and self.critical:
            raise ValueError("choose factored single-fastener loads or pair loads")
        names = [s.case.strip().casefold() for s in self.row or self.critical]
        if len(set(names)) != len(names):
            raise ValueError("duplicate load case")
        return self


class PlateProcess(PreloadLimits):
    screw_code: Label
    allowable_average_MPa: Positive = Field(description="保证接触面积上的许用平均面压，另核局部峰值")


class PlateProcessSet(Strict):
    code: Label
    basis: Label
    kit: Label
    processes: dict[Label, PlateProcess]
    safety: Literal["unknown", "pass", "fail"] = "unknown"
    residual_risk: _Score | None = None
    total_cost_minor: _Score | None = Field(None, description="本工位整套方案总成本，同币种最小单位")
    manufacturing_difficulty: _Score | None = None
    installation_difficulty: _Score | None = None


class PlateDuty(Strict):
    basis: Label
    plate_name: Label = Field(description="工况对应的实际试板件号，防止缩边后沿用原件结论")
    evidence: Literal["trial", "documented"]
    groups: dict[Label, JointDuty]
    plans: list[PlateProcessSet] = Field(default_factory=list, max_length=32)

    def bind(self, request, installation, access, fasteners):
        tracks = {t.group: t for t in request.tracks}
        if set(self.groups) != set(tracks):
            raise ValueError("declare the load path or unknowns for every group")
        if len({p.code for p in self.plans}) != len(self.plans):
            raise ValueError("duplicate process plan")
        kits = {kit.code for kit in access.kits}
        cases = set()
        for key, group in self.groups.items():
            if installation.guides[key].seat != group.seat:
                raise ValueError("load group and physical seat disagree")
            if group.row and (len(tracks[key].rod_centers_mm) != 2 or self.evidence != "trial"):
                raise ValueError("a nominal equal-stiffness row requires two axes and trial evidence")
            if group.row or group.critical:
                cases.add(frozenset(c.case for c in group.row or group.critical))
        if len(cases) > 1:
            raise ValueError("cover the same simultaneous load cases on every connection")
        for plan in self.plans:
            if plan.kit not in kits or set(plan.processes) != set(tracks):
                raise ValueError("a plan requires a known tool kit and all joint processes")
            for key, p in plan.processes.items():
                if p.screw_code not in {s.thread.part_no for s in fasteners.taps[key].screws}:
                    raise ValueError("unknown screw in process plan")


def _dot(a, b):
    return math.fsum(x*y for x, y in zip(a, b, strict=True))


def resolve_pair(load, points, normal_sign, vertices):
    """Nominal wrench at each hull vertex. Reactions are affine, shear norm is convex."""
    start, end = [(*p, 0.) for p in points]
    pitch = math.dist(start, end)
    if pitch < 1e-6:
        raise ValueError("coincident row axes")
    center = tuple((a+b)/2 for a, b in zip(start, end))
    u = tuple(x/pitch for x in _sub(end, start))
    n = (0., 0., normal_sign)
    v = _cross(n, u)
    actions = list(load.actions)
    pressure_N = None
    if p := load.pressure:
        pressure_N = p.projected_area_mm2*p.differential_MPa
        actions.append(RowAction(at_mm=(*p.center_mm, 0.), application=p.application,
                                 force_N=(0., 0., normal_sign*pressure_N*(1 if p.outward else -1))))
    total = _sum([a.force_N for a in actions])
    sites = [dict(opening_N=0., transverse_N=0., axis=index) for index in range(2)]
    roll = 0.
    for xy in [(0., 0.), *vertices]:
        moments = [load.couple_Nmm]
        for force in actions:
            arm = _sub(force.at_mm, center)
            if force.application == "plate":
                arm = _sum([arm, (*xy, 0.)])
            moments.append(_cross(arm, force.force_N))
        moment = _sum(moments)
        roll = max(roll, abs(_dot(moment, u))*load.factor)
        for sign, site in zip((-1, 1), sites):
            tensile = (_dot(total, n)/2-sign*_dot(moment, v)/pitch)*load.factor
            shear = math.hypot(_dot(total, u)/2, _dot(total, v)/2+sign*_dot(moment, n)/pitch)*load.factor
            for name, value in [("opening_N", tensile), ("transverse_N", shear)]:
                if value > site[name]:
                    site[name] = value
                    site[name+"_at_mm"] = xy
    return dict(case=load.case, sites=sites, unresolved_roll_Nmm=roll,
                applied_pressure_force_N=pressure_N,
                opening_N=max(s["opening_N"] for s in sites),
                transverse_N=max(s["transverse_N"] for s in sites))


def _resolve(group, track, sign, vertices):
    missing = []
    if group.residual_min_N is None:
        missing.append("residual_min_N")
    if not group.critical and not group.row:
        missing.append("load_cases")
    rows = [resolve_pair(c, track.rod_centers_mm, sign, vertices) for c in group.row]
    if any(r["unresolved_roll_Nmm"] > 1e-7 for r in rows):
        missing.append("unbalanced_row_moment")
    if any(not (r["opening_N"] or r["transverse_N"]) for r in rows):
        missing.append("no_supported_load_component")
    data = dict(basis=group.basis, seat=group.seat, missing=missing, row_cases=rows,
                critical=[v.model_dump(mode="json") for v in group.critical])
    if missing:
        return data, []
    return data, group.critical or [JointLoad(**{k: r[k] for k in ("case", "opening_N", "transverse_N")})
                                    for r in rows]


def _process(p, group, loads, option, evidence):
    holds = list(option["holds"])
    if p.retention_status != "supported":
        holds.append("retention_"+p.retention_status)
    if option["sample"]["shorter_trial"] and evidence != "trial":
        holds.append("derived_screw_requires_trial")
    area = option["total_area_lower_mm2"]
    result = dict(screw_code=p.screw_code, process=p.name, basis=p.basis, holds=holds,
                  guaranteed_head_area_mm2=area, preload=None)
    if not loads:
        holds.append("missing_service_data")
    if not loads or option["holds"]:
        return result
    overlap = option["axial"]["fit"]["minimum_axial_overlap_mm"]
    # Average over the guaranteed contact area, without inferring peak stress.
    window = preload_window(p, loads, group.residual_min_N, overlap,
                            extra_limits_N=dict(head_land=area*p.allowable_average_MPa))
    result["preload"] = window
    for case in window["cases"]:
        case["mean_head_pressure_upper_MPa"] = case["peak_N"]/area
    holds.extend(k for k in window["failures"] if k not in holds)
    holds.extend(sorted({key for case in window["cases"] for key in case["failures"]}))
    return result


def review_duty(duty, request, installation, report):
    """Evaluate whole plans, without combining independently priced parts."""
    checks = report["fasteners"]
    if duty.plate_name != report["name"]:
        raise ValueError("duty is for a different trial plate")
    sign = -1 if installation.face == "top" else 1
    groups, loads, missing = {}, {}, []
    for track in request.tracks:
        name = track.group
        groups[name], loads[name] = _resolve(duty.groups[name], track, sign, request.vertices_mm)
        missing.extend(dict(group=name, field=k) for k in groups[name]["missing"])
    if not duty.plans:
        missing.append(dict(field="process_plans"))
    plans, scores = {}, {}
    for plan in duty.plans:
        details, holds = {}, []
        if plan.safety != "pass":
            holds.append("safety_"+plan.safety)
        if plan.residual_risk is None:
            holds.append("missing_residual_risk")
        if plan.kit not in report["access"]["feasible_kits"]:
            holds.append("tool_access")
        for group, process in plan.processes.items():
            info = checks["groups"][group]
            screw = info["options"][process.screw_code]
            item = _process(process, duty.groups[group], loads[group], screw, duty.evidence)
            if info["requested"] and info["requested"] != process.screw_code:
                item["holds"].append("outside_requested_trial")
            details[group] = item
            if item["holds"]:
                holds.append(group)
        plans[plan.code] = dict(basis=plan.basis, kit=plan.kit, groups=details, holds=holds,
                                safety=plan.safety, residual_risk=plan.residual_risk,
                                total_cost_minor=plan.total_cost_minor,
                                manufacturing_difficulty=plan.manufacturing_difficulty,
                                installation_difficulty=plan.installation_difficulty)
        if not holds:
            scores[plan.code] = Priorities(plan.residual_risk, plan.total_cost_minor,
                                           plan.manufacturing_difficulty, plan.installation_difficulty)
    comparison = shortlist(scores, cost_field="total_cost_minor")
    selected = comparison["preferred"] if comparison["status"] == "preferred_for_review" else []
    trial_plan = selected[0] if selected and not missing else None
    if duty.evidence == "trial":
        comparison.update(preferred=[], status="trial_only" if trial_plan else comparison["status"])
    chosen = {}
    if trial_plan:
        chosen = {k: row["screw_code"] for k, row in plans[trial_plan]["groups"].items()}
    return dict(basis=duty.basis, evidence=duty.evidence, groups=groups, missing=missing, plans=plans,
                currency=request.currency, comparison=comparison, trial_plan=trial_plan, screws=chosen,
                status="incomplete" if missing else comparison["status"], production_release=False,
                motion_authorized=False, purchase_authorized=False,
                unresolved=["实际载荷路径、局部张开与疲劳", "头部峰值面压、安装工艺和防松实测",
                            "密封压缩、驱动接口、实际牙型及原生装配验证"])
