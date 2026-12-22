"""Envelope screening for a direct-seated, friction-grip bolted connection.

Loads are supplied per critical fastener, including load factors and redistribution.
The two extreme transfers of opening load bound separate failure modes. This is
not an estimate of simultaneous bolt and clamp forces or of a tightening torque.
"""
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .counterbore_joint import CounterboreJoint, plan_counterbore_joint
from .ir.common import Strict
from .selection_order import screening_only

Source = Annotated[str, Field(min_length=1, max_length=1024, pattern=r"\S")]
Positive = Annotated[float, Field(strict=True, ge=1e-9, le=1e12)]
Nonnegative = Annotated[float, Field(strict=True, ge=0, le=1e12)]


class JointLoad(Strict):
    case: Source
    opening_N: Nonnegative = Field(description="最不利单钉设计拉开力，已含偏载、撬力及载荷系数")
    transverse_N: Nonnegative = Field(description="同一工况最不利单钉设计横向力，已含力矩分配和系数")

    @model_validator(mode="after")
    def loaded(self):
        if not (self.opening_N or self.transverse_N):
            raise ValueError("a zero load is not a design case")
        return self


class PreloadLimits(Strict):
    name: Source
    basis: Source = Field(description="紧固件、被连接材料、安装工艺、许用值和使用环境的来源")
    retention_basis: Source | None = Field(None, description="同一构型的防松方案和验证记录，缺失时留空")
    retention_status: Literal["unknown", "failed", "supported"] = "unknown"
    installed_min_N: Positive
    installed_max_N: Positive
    loss_max_N: Nonnegative = Field(description="松弛、嵌入、温差等引起的最大预紧损失")
    gain_max_N: Nonnegative = Field(description="温差等引起的最大预紧增加")
    friction_min: float = Field(strict=True, ge=1e-6, le=10, description="单一接合面传递横向力的最小摩擦系数")
    screw_allowable_N: Positive = Field(description="该螺钉及安装状态的许用拉力")
    thread_allowable_N: Positive = Field(description="指定内外牙材料和有效啮合条件下的许用拉脱力")
    required_overlap_mm: Positive = Field(description="螺纹许用值要求的完整牙段最小交集")
    seat_allowable_N: Positive = Field(description="含头下承压、边距和薄壁影响的支承许用力")

    @model_validator(mode="after")
    def ordered(self):
        if self.installed_max_N < self.installed_min_N:
            raise ValueError("installed preload interval is reversed")
        if self.retention_status == "supported" and not self.retention_basis:
            raise ValueError("a supported locking method requires its basis")
        return self


class PreloadProcess(PreloadLimits):
    screw_code: Source = Field(description="对应 joint.options 的唯一 code")
    process_cost: Nonnegative | None = Field(None, description="每处装配及防松成本，与螺钉同币种，未知留空")


class PreloadInputs(Strict):
    basis: Source = Field(description="本连接的工作状态、单钉载荷分配及系数依据")
    evidence: Literal["trial", "documented"] = Field(description="任一输入为假设必须使用 trial")
    residual_min_N: Positive | None = Field(None, description="要求保留的单钉夹紧力，未知留空")
    loads: list[JointLoad] = Field(default_factory=list, max_length=64)
    processes: list[PreloadProcess] = Field(default_factory=list, max_length=48)


class JointPreload(PreloadInputs):
    joint: CounterboreJoint

    @model_validator(mode="after")
    def coherent(self):
        if len({(s.plate, s.tap) for s in self.joint.sites}) != 1:
            raise ValueError("screen one plate and tapped part instance pair at a time")
        valid = {o.code for o in self.joint.options}
        if any(p.screw_code not in valid for p in self.processes):
            raise ValueError("unknown screw option")
        for names in ([p.name for p in self.processes], [c.case for c in self.loads]):
            if len({n.strip().casefold() for n in names}) != len(names):
                raise ValueError("process names and load case names must be unique")
        return self


def _d(x):
    return Decimal(str(x))


def preload_window(p: PreloadLimits, loads, residual_min_N, overlap_min_mm, *, extra_limits_N=None):
    """Screen a single installation process against factored per-fastener envelopes."""
    if not loads:
        raise ValueError("preload screening requires a load envelope")
    low, high = _d(p.installed_min_N), _d(p.installed_max_N)
    loss, gain = _d(p.loss_max_N), _d(p.gain_max_N)
    mu = _d(p.friction_min)
    limits = dict(screw=_d(p.screw_allowable_N), thread=_d(p.thread_allowable_N), seat=_d(p.seat_allowable_N))
    limits.update({k: _d(v) for k, v in (extra_limits_N or {}).items()})
    failures = []
    if p.retention_status == "failed":
        failures.append("retention_failed")
    if _d(overlap_min_mm) < _d(p.required_overlap_mm):
        failures.append("thread_rating_not_applicable")
    cases = []
    lower, upper = Decimal(0), min(limits.values()) - gain
    for load in loads:
        opening, shear = _d(load.opening_N), _d(load.transverse_N)
        remaining = low - loss - opening
        peak = high + gain + opening
        # Compare forces directly: a rounded inverse-friction division must
        # never turn an insufficient clamp force into a successful screen.
        margins = dict(clamp=remaining-_d(residual_min_N),
                       slip=mu*max(Decimal(0), remaining)-shear,
                       **{key: value-peak for key, value in limits.items()})
        lower = max(lower, loss+opening+max(_d(residual_min_N), shear/mu))
        upper = min(upper, min(limits.values())-gain-opening)
        cases.append(dict(case=load.case, remaining_N=float(remaining), peak_N=float(peak),
                          margins_N={k: float(x) for k, x in margins.items()},
                          failures=[k for k, x in margins.items() if x < 0]))
    if lower > upper:
        failures.append("empty_preload_window")
    return dict(name=p.name, failures=failures, cases=cases,
                required_min_N=float(lower), allowed_max_N=float(upper),
                reserve_N=float(min(low-lower, upper-high)),
                retention_status=p.retention_status, retention_basis=p.retention_basis,
                feasible=not failures and all(not c["failures"] for c in cases))


def _process(req, p, geometry, option):
    window = preload_window(p, req.loads, req.residual_min_N, geometry["overlap_min_mm"])
    window["failures"] = list(geometry["failures"]) + window["failures"]
    window["feasible"] = window["feasible"] and not window["failures"]
    price = None
    if option.unit_cost is not None and p.process_cost is not None:
        price = float((_d(option.unit_cost)+_d(p.process_cost))*len(req.joint.sites))
    return dict(window, screw_code=p.screw_code, total_cost=price)


@screening_only
def screen_joint_preload(request: JointPreload) -> dict:
    return screen_preload_options(request, plan_counterbore_joint(request.joint)["options"], inspection=True)


def screen_preload_options(request: JointPreload, geometry, *, inspection=False):
    """Require the same ordered geometry rows, including any tool-travel exclusions."""
    options = {o.code: (o, g) for o, g in zip(request.joint.options, geometry, strict=True)}
    if any(code != row["code"] for code, (_, row) in options.items()):
        raise ValueError("preload geometry order differs from joint options")
    missing = [k for k in ("loads", "processes", "residual_min_N") if not getattr(request, k)]
    result = dict(status="incomplete", production_release=False, evidence=request.evidence, basis=request.basis,
                  missing=missing, geometry=geometry, processes=[], selected=None, trial=None,
                  inspection=None,
                  cost_compared=False, pending=["load_distribution", "fatigue", "installation_and_retention",
                                               "actual_hardware", "native_recheck"])
    if missing:
        return result
    rows = result["processes"]
    for p in request.processes:
        option, g = options[p.screw_code]
        rows.append(_process(request, p, g, option))
    feasible = [i for i, r in enumerate(rows) if r["feasible"]]
    eligible = [i for i in feasible if rows[i]["retention_status"] == "supported"]
    if not feasible:
        result["status"] = "conflict"
        return result
    if not eligible:
        missing.append("retention_basis")
        return result
    priced = len(eligible) > 1 and all(rows[i]["total_cost"] is not None for i in eligible)
    winner = min(eligible, key=lambda i: (rows[i]["total_cost"] if priced else 0, -rows[i]["reserve_N"], i))
    # Regenerate the geometry for this specific process. The geometry-only
    # ranking may have picked another screw length or a cheaper rejected item.
    screw, _ = options[rows[winner]["screw_code"]]
    single = request.joint.model_copy(update={"options": [screw]})
    if inspection:
        result["inspection"] = plan_counterbore_joint(single)["trial"]
    if request.evidence == "trial":
        result.update(status="trial_only", trial=winner, cost_compared=priced)
    else:
        result.update(status="review_only", selected=winner, cost_compared=priced)
    return result
