"""Screw and driver trials on a counterbored joint with a solid stop behind the tap."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .port_order import FixedPart
from .ring_plate import RingFile, _Score
from .selection_order import Priorities, shortlist
from .slot_layout import Allowance, Length, Position, _d
from .socket_access import SocketAccess, SocketInputs
from .thread_fit import ThreadEnd, ThreadFit, screen_thread_fit


class BackedScrew(Strict):
    source: RingFile
    external: ThreadEnd
    length_mm: Length = Field(description="头下名义长度，须与候选实体一致")
    length_error_mm: Allowance
    basis: Label
    safety: Literal["pass", "unknown", "fail"] = "unknown"
    residual_risk: _Score | None = None
    total_cost_minor: _Score | None = Field(None, description="同币种、整组含工装和安装的总成本，最小货币单位")
    manufacturing_difficulty: _Score | None = None
    installation_difficulty: _Score | None = None


class BackedTools(SocketInputs):
    follow_mm: Length = Field(description="螺钉和工具同步轴向抽出的行程，随后工具再单独退出")


class BackedJoint(Strict):
    basis: Label
    clamped: FixedPart
    tapped: FixedPart
    backing: FixedPart
    neighbors: dict[Label, FixedPart] = Field(max_length=32, description="列明的其他装配实体，空表只试算局部")
    axes_mm: list[tuple[Position, Position]] = Field(min_length=1, max_length=16)
    internal: ThreadEnd
    pilot_mm: Length
    required_overlap_mm: Length
    grip_error_mm: Allowance
    thickness_loss_mm: Allowance
    stop_reserve_mm: Length
    radial_loss_mm: Allowance = Field(description="单边总损失，含孔、杆、头部、头下圆角及位置误差")
    face_error_mm: Allowance = Field(description="头顶相对沉孔口的轴向误差上界，含头高及沉台误差")
    face_reserve_mm: Allowance
    bearing_min_mm: Length
    tools: BackedTools
    options: list[BackedScrew] = Field(min_length=1, max_length=16)
    currency: str = Field(pattern="^[A-Z]{3}$")
    evidence: Literal["trial", "registered"] = "trial"
    unresolved: list[Label] = Field(max_length=40, description="尚未解决的原图冲突、假设或缺失证据")
    export_code: Label | None = Field(None, description="只导出指定候选的名义试装 STEP，非采购或生产授权")

    @model_validator(mode="after")
    def unique(self):
        codes = [s.external.part_no for s in self.options]
        if len(set(c.casefold() for c in codes)) != len(codes) or (self.export_code and self.export_code not in codes):
            raise ValueError("duplicate candidate or unknown export code")
        if len(set(self.axes_mm)) != len(self.axes_mm) or self.pilot_mm >= self.internal.diameter_mm:
            raise ValueError("distinct axes and a pilot smaller than the nominal thread required")
        if len(self.axes_mm)*len(self.options)*sum(1+len(d.tail) for d in self.tools.drivers) > 1024:
            raise ValueError("split the trial into fewer tool sweeps")
        return self


def fit_at_site(q, candidate, measured, site):
    """Worst-case insertion is independent of the guaranteed full-form thread intervals."""
    length, err = _d(candidate.length_mm), _d(candidate.length_error_mm)
    grip, tolerance = _d(site["grip_mm"]), _d(q.grip_error_mm)
    depth = _d(site["tapped_thickness_mm"])-_d(q.thickness_loss_mm)
    if err >= length or grip <= tolerance or depth <= 0:
        raise ValueError("nonpositive minimum length, grip or stock")
    lo, hi = length-err-grip-tolerance, length+err-grip+tolerance
    loss = _d(q.radial_loss_mm)
    shoulder, head = _d(site["head_bore_mm"]), _d(measured["head_diameter_mm"])
    hole, shaft = _d(site["clearance_bore_mm"]), _d(measured["shank_mm"])
    face = _d(site["recess_mm"])-_d(measured["head_height_mm"])
    margins = dict(head_radial=(shoulder-head)/2-loss, shank_radial=(hole-shaft)/2-loss,
                   bearing=(head-hole)/2-loss-_d(q.bearing_min_mm),
                   head_face=face-_d(q.face_error_mm)-_d(q.face_reserve_mm),
                   stop=depth-hi-_d(q.stop_reserve_mm))
    issues = [k for k, v in margins.items() if v < 0 or k.endswith("radial") and v == 0]
    thread = None
    pending = []
    if candidate.external.full_form_mm and hi > _d(candidate.external.full_form_mm[1]):
        # A large overlap can coexist with the unthreaded shoulder entering
        # the tapped member. The model cannot certify a relieved entry.
        pending.append("external_runout_inside_pilot")
    if lo <= 0:
        issues.append("no_guaranteed_insertion")
    elif q.internal.full_form_mm and _d(q.internal.full_form_mm[1]) > depth:
        issues.append("internal_form_past_backing")
    else:
        thread = screen_thread_fit(ThreadFit(external=candidate.external, internal=q.internal,
            placement_basis=q.basis, insertion_mm=[float(lo), float(hi)], stop_depth_mm=float(depth),
            stop_reserve_mm=q.stop_reserve_mm, required_overlap_mm=q.required_overlap_mm))
        issues.extend(thread["issues"])
    return dict(axis_mm=site["axis_mm"], insertion_mm=[float(lo), float(hi)], limits_mm={k: float(v) for k, v in margins.items()},
                nominal_gap_mm=float(_d(site["tapped_thickness_mm"])-length+grip),
                worst_gap_mm=float(depth-hi), thread=thread, issues=issues,
                pending=pending+(thread["pending"] if thread else ["thread_fit"]))


def tool_request(q, screw, measured, site):
    t = q.tools
    height = _d(measured["head_height_mm"])
    span = _d(site["recess_mm"])-height+_d(q.face_error_mm)
    if span <= 0 or height <= _d(q.face_error_mm):
        raise ValueError("tool sweep requires a recessed head with a positive bounded face position")
    overall = _d(screw.length_mm)+_d(screw.length_error_mm)+height+_d(q.face_error_mm)
    return SocketAccess(**t.model_dump(exclude={"follow_mm"}), preassembly_excludes=[],
        removal=dict(seat_layer=0, overall_max_mm=float(overall), head_diameter_max_mm=measured["head_diameter_mm"],
                     follow_mm=t.follow_mm),
        layers=[dict(owner="seat", span_mm=[0., float(span)], bore_min_mm=site["head_bore_mm"],
                     offset_max_mm=q.radial_loss_mm+t.centering_mm)])


def compare(q, rows):
    scores = {}
    for option, row in zip(q.options, rows, strict=True):
        if (row["issues"] or row["pending"] or option.safety != "pass" or option.residual_risk is None
                or q.evidence != "registered" or q.unresolved):
            continue
        scores[option.external.part_no] = Priorities(option.residual_risk, option.total_cost_minor,
                                                    option.manufacturing_difficulty, option.installation_difficulty)
    return shortlist(scores, cost_field="total_cost_minor")
