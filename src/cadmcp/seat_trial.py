"""Isolated inspection assembly and static diagnostics for a measured row of holes."""
import math

from pydantic import Field, model_validator

from .counterbore_joint import CounterboreJoint, plan_counterbore_joint
from .drawing_delivery import Label
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly_resolve import euler_xyz
from .ir.common import Strict
from .joint_loads import PointForce, Vector, _cross, _scale, _sub, _sum, _unit_vector
from .stepped_joint import _dot


class RowCase(Strict):
    case: Label
    forces: list[PointForce] = Field(default_factory=list, max_length=128)
    couple_Nmm: Vector = (0., 0., 0.)

    @model_validator(mode="after")
    def applied(self):
        if not any(self.couple_Nmm) and not any(any(f.force_N) for f in self.forces):
            raise ValueError("provide a force or a couple")
        return self


class SeatTrial(Strict):
    model: Label = Field(description="只试装这一项，不自动改选其他长度")
    basis: Label = Field(description="试装目的、载荷依据及假设")
    row_cases: list[RowCase] = Field(default_factory=list, max_length=64,
                                     description="单排孔等刚度静力诊断，原装配坐标，N、mm、N·mm")
    contact: bool = Field(False, strict=True, description="用两件实测构型的 STEP 检查孔口平面接触范围和偏载所需压缩合力下界")

    @model_validator(mode="after")
    def unique(self):
        if self.contact and not self.row_cases:
            raise ValueError("contact requires row load cases")
        if len({c.case.casefold() for c in self.row_cases}) != len(self.row_cases):
            raise ValueError("duplicate row load case")
        return self


def row_response(sites, cases):
    """Resolve only the wrench components supportable by collinear points."""
    points = [s.entry_mm for s in sites]
    result = dict(status="unsupported_pattern", cases=[], preload_screened=False, production_release=False)
    if len(points) < 2 or any(math.dist(s.inward, sites[0].inward) > 1e-9 for s in sites):
        return result
    center = _scale(_sum(points), 1/len(points))
    arms = [_sub(p, center) for p in points]
    line = _unit_vector(max(arms, key=lambda r: math.hypot(*r)))
    # Stable sign even if SW reverses the face enumeration.
    if line[max(range(3), key=lambda i: abs(line[i]))] < 0:
        line = _scale(line, -1)
    if abs(_dot(line, sites[0].inward)) > 1e-9 or any(math.hypot(*_cross(r, line)) > 1e-7 for r in arms):
        return result
    polar = math.fsum(_dot(r, r) for r in arms)
    outward = _scale(sites[0].inward, -1)
    result.update(status="trial_only", center_mm=center, row_axis=line, outward=outward,
                  pending=["actual_load_path", "surface_contact", "stiffness", "preload", "strength"])
    for case in cases:
        force = _sum([f.force_N for f in case.forces])
        moment = _sum([case.couple_Nmm] + [_cross(_sub(f.at_mm, center), f.force_N) for f in case.forces])
        # For r parallel to the row, r x (M x r) cannot carry a moment along the row.
        missing = _scale(line, _dot(line, moment))
        supported = _sub(moment, missing)
        rows = []
        for pt, arm in zip(points, arms, strict=True):
            f = _sum([_scale(force, 1/len(points)), _scale(_cross(supported, arm), 1/polar)])
            rows.append(dict(entry_mm=pt, projected_force_N=f, signed_normal_N=_dot(f, outward),
                             shear_N=math.hypot(*_cross(outward, f))))
        f_err = math.dist(_sum([row["projected_force_N"] for row in rows]), force)
        moments = [_cross(r, row["projected_force_N"]) for r, row in zip(arms, rows, strict=True)]
        m_err = math.dist(_sum(moments), supported)
        if f_err > 1e-7*max(1., math.hypot(*force)) or m_err > 1e-7*max(1., math.hypot(*supported)):
            raise ValueError("projected equilibrium residual too large")
        unresolved = math.hypot(*missing) > 1e-7
        if unresolved:
            result["status"] = "unresolved_moment"
        result["cases"].append(dict(case=case.case, force_N=force, moment_Nmm=moment,
                                    unresolved_moment_Nmm=missing, additional_support_required=unresolved,
                                    projected_moment_residual_Nmm=m_err, force_residual_N=f_err, sites=rows))
    return result


def _component(key, file, pose):
    return dict(id=key, source="file:" + file, place=dict(mode="fixed", rotate=euler_xyz(pose),
                                                          offset=[r[3] for r in pose[:3]]))


def trial_drawings(part, model, joint):
    """Projection sheets only. SW cannot yet exclude individual gauges from a full cut."""
    title = dict(designer="AI", revision="TRIAL")
    warning = "仅限几何试装，禁止采购或投产。"
    length = joint.options[0].length_mm
    notes = [warning, f"头下长{length:g}，夹持段直径{joint.major_mm:g}，伸入段直径{joint.sites[0].drill_diameter_mm:g}。",
             "量规不含螺纹及头下圆角。"]
    gauge = DrawingSpec(model=part.name, sections="none", title_block=title, notes=notes)
    assembly = DrawingSpec(model=model.name, sections="none", title_block=title,
                           views=[dict(type=k) for k in ("front", "top", "left", "iso")],
                           notes=[*notes, "复核偏载、接触面与预紧。"])
    return [drawing.planning_payload() for drawing in (gauge, assembly)]


def plan_seat_trial(trial, pair, source, screen, screw, check):
    result = dict(model=trial.model, basis=trial.basis, status="unverified_geometry",
                  inspection_only=True, production_release=False, purchase_authorized=False)
    seat = check.get("direct_seat", {})
    if not check["ok"] or not seat.get("pose_verified") or not seat.get("ok") or pair is None:
        return result
    tap = next(h for h in check["holes"] if h["expected"]["name"] == source.direct_seat.tap_feature)
    bore = round(tap["geometry"]["actual"]["bore_mm"], 7)
    sites = []
    for s, measured in zip(seat["sites"], seat["geometry"]["seats"], strict=True):
        entry = s["entry_in_assembly_mm"]
        inward = _unit_vector(_sub(entry, s["shoulder_in_assembly_mm"]))
        sites.append(dict(tap="Tap", plate="Plate", entry_mm=entry, inward=inward,
                          drill_diameter_mm=bore, drill_depth_mm=s["straight_depth_mm"],
                          web_mm=s["grip_mm"], seat_depth_mm=measured["recess_depth_mm"],
                          clearance_diameter_mm=round(measured["clearance_diameter_mm"], 7),
                          seat_diameter_mm=round(measured["recess_diameter_mm"], 7)))
    try:
        joint = CounterboreJoint(**screen.model_dump(exclude={"options"}), options=[screw], sites=sites,
                                 tap_type="blind", thread_depth_mm=tap["actual"]["thread_depth_mm"])
        envelope = plan_counterbore_joint(joint)["trial"]
        if envelope is None:
            return result
        part = PartSpec.model_validate(envelope["part"])
        model = AssemblySpec(name=screen.prefix+"Check", part_no="TEST-"+screen.prefix+"-ASM",
                             title="沉孔连接试装", mounting_sites=joint.sites,
                             components=[_component("Tap", source.file, pair.mate.pose),
                                         _component("Plate", source.direct_seat.file, pair.base.pose),
                                         *envelope["components"]])
    except ValueError as exc:
        return dict(result, status="incompatible_group", reason=str(exc))
    if trial.row_cases:
        result["row_response"] = row_response(joint.sites, trial.row_cases)
    return dict(result, status="inspection_specs", joint=joint.model_dump(mode="json"),
                threaded_zone=envelope["threaded_zone"], material_placeholder=True,
                drawings=trial_drawings(part, model, joint),
                part=part.model_dump(mode="json"), assembly=model.model_dump(mode="json"))
