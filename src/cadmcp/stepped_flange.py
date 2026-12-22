"""Parametric trial for opposing counterbores on a circular flange."""
import base64
import gzip
from hashlib import sha256
import math
from typing import Literal

from .captive_fit import FitBudget, size_openings
from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .ring_plate import RingFile
from .rules import check_part, summarize
from .slot_layout import Allowance, Length, Position


Axis = Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]


class CaptiveJoint(Strict):
    plate: RingFile
    plate_inward: Axis
    insert: RingFile
    head_to_stem: Axis
    axial_demand_mm: Allowance
    radial_demand_mm: Allowance
    fit: FitBudget | None = None


class FlangeLimits(Strict):
    basis: Label
    project: Label
    part_no: Label
    material: Label
    minimum_rim_mm: Length
    minimum_between_mm: Length
    radial_loss_mm: Allowance
    outer_limit_mm: Length
    outer_increment_mm: Length
    export_step: bool = False
    built: RingFile | None = None


class SteppedFlange(FlangeLimits):
    source: RingFile
    joint: CaptiveJoint | None = None


class DesignJoint(CaptiveJoint):
    fit: FitBudget


class FlangeDesign(FlangeLimits):
    joint: DesignJoint
    center_mm: tuple[Position, Position]
    chamfer_mm: Length
    mounting_depth_pm_mm: Allowance
    minimum_mount_web_mm: Length
    thickness_step_mm: Length
    thickness_limit_mm: Length
    minimum_projection_mm: Length
    insert_length_pm_mm: Allowance
    outer_pm_mm: Allowance
    mounting_thread: Label | None = None


def _revision(request, revised):
    if isinstance(request, FlangeDesign):
        return "D1"
    if not revised:
        return "REF"
    return "T2" if request.joint and request.joint.fit else "T1"


def part_for(request, params, revised=False):
    revision = _revision(request, revised)
    return PartSpec(
        name={"REF": "FlangeReference", "T1": "FlangeTrial", "T2": "FlangeFit", "D1": "FlangeDesign"}[revision],
        title="双向沉孔法兰", part_no=request.part_no+"-"+revision, material=request.material,
        properties={"Designer": "AI", "CADMCP_REVIEW": "hold"},
        parameters=params, base=dict(type="extrude", profile=dict(shape="circle", diameter="Outer"),
                                     thickness="Height"),
        features=[
            dict(feature="hole", name="CenterSeat", type="counterbore", size="Bore",
                 face="top", depth="through", counterbore=dict(diameter="Socket", depth="SocketDepth"),
                 positions=[[0, 0]]),
            dict(feature="hole", name="Mounts", type="counterbore", size="Pilot", face="bottom",
                 depth="through", counterbore=dict(diameter="Head", depth="HeadDepth"),
                 pattern=dict(kind="grid", origin=["-PitchX/2", "-PitchY/2"], nx=2, ny=2,
                              dx="PitchX", dy="PitchY")),
            dict(feature="chamfer", name="Rims", size="EdgeC", edges="points",
                 # 3:4:5 points avoid split vertices on either principal axis.
                 arc_points=[[f"{d}*0.3", f"{d}*0.4", z] for d, z in (
                     ("Outer", 0), ("Outer", "Height"), ("Bore", 0),
                     ("Bore", "Height-SocketDepth"), ("Socket", "Height"))])])


def _job(request, params, revised):
    part = part_for(request, params, revised)
    model = resolve_part(part)
    sheet = DrawingSpec(model=part.name, sheet="A3", general_tolerance="",
                        general_geometric_tolerance=None, surface_finish=None,
                        title_block=dict(designer="AI", revision=_revision(request, revised),
                                         Project=request.project),
                        notes=["仅供几何评审，禁止加工。材料、配合及公差待核。",
                               "中心沉孔与四个安装沉孔从相反端面加工。",
                               "两端外缘、中心孔两端与小孔台阶凸缘均倒角 C%g。" % params["EdgeC"]]).for_ai()
    return model, dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload(),
                       checks=summarize(check_part(model)))


def _land_limits(q, p):
    radius = math.hypot(p["PitchX"], p["PitchY"])/2
    loss = q.radial_loss_mm
    mouth = p["Socket"]+2*p["EdgeC"]
    edge_start = p["Height"]-p["EdgeC"]
    if q.joint and q.joint.fit:
        edge_start -= q.joint.fit.plate_thickness_pm_mm + q.joint.fit.chamfer_pm_mm
    if isinstance(q, FlangeDesign):
        edge_start -= q.mounting_depth_pm_mm
    wall = mouth if p["HeadDepth"] >= edge_start else p["Socket"]
    inner = radius-max(p["Head"]+wall, p["Pilot"]+mouth)/2-loss
    adjacent = min(p["PitchX"], p["PitchY"])-p["Head"]-loss
    outer = radius+p["Head"]/2+p["EdgeC"]+loss
    return inner, adjacent, outer


def plan_flange(q, source, built=None, *, plate=None, insert=None):
    from .learn.step_pair import _read, _volume
    from .learn.stepped_flange import compare, extract, replay

    aligned, frame, p = extract(_read(source))
    model, reference = _job(q, p, False)
    original = replay(model)
    audit = compare(aligned, original)
    if not audit["matched"]:
        raise ValueError("reconstructed flange differs from STEP")
    fit = None
    if q.joint and q.joint.fit:
        from .learn.captive_joint import insert_envelope

        measured = insert_envelope(insert, q.joint.head_to_stem, p)
        fit = size_openings(q.joint, p, measured, q.radial_loss_mm)
        p = dict(p, **fit["after"]["dimensions_mm"])
    inner, adjacent, outer = _land_limits(q, p)
    lower = 2*(outer+q.minimum_rim_mm)
    od = max(p["Outer"], math.ceil(lower/q.outer_increment_mm)*q.outer_increment_mm)
    issues = list(fit["after"]["issues"]) if fit else []
    if min(inner, adjacent) < q.minimum_between_mm:
        issues.append("fixed_pattern_land")
    if od > q.outer_limit_mm:
        issues.append("outer_envelope")
    out = dict(status="hold", production_release=False, purchase_authorized=False,
               strength_verified=False, basis=q.basis, source_sha256=sha256(source).hexdigest(),
               source_to_model_mm=frame, reference=reference, comparison=audit,
               original_rim_mm=p["Outer"]/2-outer, inner_projected_land_mm=inner,
               adjacent_land_mm=adjacent, minimum_outer_mm=lower, candidate_outer_mm=od,
               issues=issues, trial=None)
    if fit:
        out["fit"] = fit
    if issues:
        if built is not None:
            raise ValueError("cannot verify an export without a feasible trial")
        return out
    trial_model, trial = _job(q, dict(p, Outer=od), True)
    if not trial["checks"]["passed"]:
        raise ValueError("trial failed part checks")
    if fit:
        from .learn.captive_joint import opening_sweep

        b = q.joint.fit
        for key in ("before", "after"):
            dims = fit[key]["dimensions_mm"]
            tight = dict(p, Outer=od, Socket=dims["Socket"]-b.opening_diameter_pm_mm,
                         Bore=dims["Bore"]-b.opening_diameter_pm_mm,
                         SocketDepth=dims["SocketDepth"]-b.seat_depth_pm_mm)
            gauge_model = resolve_part(part_for(q, tight, True))
            fit[key]["sweep"] = opening_sweep(q.joint, fit["insert"], gauge_model)
        if not fit["after"]["sweep"]["clear"]:
            issues.append("tight_opening_interference")
            return out
    body = replay(trial_model)
    added = _volume(body)-_volume(original)
    trial.update(rim_mm=od/2-outer, added_volume_mm3=added,
                 added_volume_percent=100*added/_volume(original))
    return _finish_trial(q, out, trial_model, trial, body, built, plate, insert)


def _finish_trial(q, out, trial_model, trial, body, built, plate, insert):
    from .learn.bench_export import _roundtrip
    from .learn.step_pair import _read
    from .learn.stepped_flange import compare

    issues = out["issues"]
    if q.export_step:
        shapes, raw = _roundtrip({trial_model.name: body})
        readback = compare(body, shapes[trial_model.name])
        if not readback["matched"]:
            raise ValueError("flange trial changed on STEP readback")
        trial["diagnostic"] = dict(sha256=sha256(raw).hexdigest(), readback=readback,
                                   step_gzip_base64=base64.b64encode(gzip.compress(raw, mtime=0)).decode())
    if built is not None:
        native = _read(built)
        out["export_check"] = compare(body, native)
        if not out["export_check"]["matched"]:
            issues.append("built_mismatch")
        else:
            body = native
    if q.joint and not issues:
        from .learn.captive_joint import check_joint

        center = q.center_mm if isinstance(q, FlangeDesign) else None
        out["joint"] = check_joint(q.joint, plate, insert, body, trial_model.parameters, q.export_step,
                                   center_mm=center)
        issues.extend(out["joint"]["issues"])
    out["trial"] = trial
    return out
