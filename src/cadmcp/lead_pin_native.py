"""Offline SW trial for a pin with two rectangular grooves and straight entry cones."""
from collections import Counter
from inspect import signature
import math
from pathlib import Path
from types import SimpleNamespace

from .detailing import check_drawing, plan_part_drawing
from .ir import DrawingSpec, PartSpec
from .ir.resolve import resolve_part
from .rules import check_part, summarize


def _one(ops, code, **fields):
    found = [op.args for op in ops if op.op == code and all(op.args.get(k) == v for k, v in fields.items())]
    if len(found) != 1:
        raise ValueError(f"expected one lead pin operation {code} {fields}")
    return found[0]


def _trace(ops, part):
    """Capture the executor's model-space (Z, radius) polyline before sketch transforms."""
    from .adapters.solidworks.executor import SwExecutor

    _one(ops, "sketch_on_plane", sketch="SK_Shaft", plane="Right Plane")
    profile = _one(ops, "sketch_shaft_half_profile", sketch="SK_Shaft", axis="Z", chamfer=0.)
    _one(ops, "revolve", sketch="SK_Shaft", feature="Base", angle=360)
    _one(ops, "verify_shaft_end_tapers", steps=profile["steps"], tapers=profile["end_tapers"])
    lines, axes = [], []
    recorder = SimpleNamespace(CreateLine=lambda *args: lines.append(args),
                               CreateCenterLine=lambda *args: axes.append(args))

    def rz(point):
        x, y, z = point
        if x != 0.:
            raise ValueError("pin profile outside the axial plane")
        return z, y

    sink = SimpleNamespace(model=SimpleNamespace(SketchManager=recorder), _to_sketch=rz)
    SwExecutor.op_sketch_shaft_half_profile(sink, **profile)
    p = part.parameters
    length, span, width, lead = (p[k] for k in ("Length", "Span", "Groove", "Lead"))
    r, root, tip = (p[k]/2 for k in ("Diameter", "Root", "Tip"))
    a, b = (length-span)/2, (length+span)/2
    points = [(0., 0.), (0., tip), (lead, r), (a-width, r), (a-width, root), (a, root),
              (a, r), (b, r), (b, root), (b+width, root), (b+width, r), (length-lead, r),
              (length, tip), (length, 0.)]
    expected = [(*a, 0., *b, 0.) for a, b in zip(points, points[1:]+points[:1])]
    if (len(axes) != 1 or math.dist(axes[0], [-5, 0, 0, length+5, 0, 0]) > 1e-7
            or len(expected) != len(lines) or any(math.dist(s, t) > 1e-7 for s, t in zip(lines, expected))):
        raise ValueError("unexpected pin axis, groove or taper profile")
    volume = math.pi/3*math.fsum((z1-z0)*(r0*r0+r0*r1+r1*r1) for z0, r0, _, z1, r1, _ in lines)
    if not math.isclose(volume, part.volume_mm3, abs_tol=1e-6, rel_tol=1e-10):
        raise ValueError("pin profile disagrees with resolved volume")
    return dict(profile_z_radius_mm=[list(s[:2]) for s in lines], profile_volume_mm3=volume,
                groove_intervals_z_mm=[[a-width, a], [b, b+width]], center_z_mm=length/2)


def _drawing(part):
    from .adapters.solidworks.compile import compile_model_drawing

    scale = next((s for s in (5., 2., 1., .5, .2) if part.bbox.zmax*s <= 235 and
                  part.parameters["Diameter"]*s <= 85), None)
    if not scale:
        raise ValueError("pin exceeds the trial drawing layout")
    drawing = DrawingSpec(
        model=part.name, name=part.name+"_Review", sheet="A3", scale=scale,
        title_block=dict(designer="AI", revision="TRIAL", Quantity="1"),
        notes=["双槽关于轴向中面对称，内肩距 [[=Span]]，括号内尺寸供参考。",
               "两槽各宽 [[=Groove]]，槽底直径 [[=Root]]，槽根圆角及公差待核。",
               "材料、热处理、挡圈选型、配合、防脱及强度待核。",
               "仅供几何评审，禁止加工、采购、装机和试载。"]).for_ai()
    plan = plan_part_drawing(drawing, part, frame_left_mm=25.)
    plan.name = drawing.name
    checks = summarize(check_drawing(plan))
    ops = compile_model_drawing(plan, Path(part.name+".SLDPRT"), part, {}, "cut")
    props = _one(ops, "set_custom_properties")["properties"]
    pdf = _one(ops, "export", format="pdf", required=True, reopen_saved=True)
    note = _one(ops, "note", anchor="above_title_block")
    dims = [o.args for o in ops if o.op == "shaft_dimension"]
    if (not checks["passed"] or props["DesignedBy"] != "AI" or props["PartNo"] != part.part_no
            or pdf.get("expected_notes") != list(plan.notes) or note["text"].splitlines() != list(plan.notes)
            or len(dims) != 11):
        raise ValueError(f"incomplete lead pin trial drawing: {checks['findings']}")
    for side, end in (("start", "起始"), ("end", "终止")):
        lead, tip = part.shaft_end_tapers[side]
        if not any(f"轴段{end}端锥面理论端径 Φ{tip:g}，至圆柱理论交线的轴向长度 {lead:g} mm。" in line
                   for line in plan.notes):
            raise ValueError(f"missing lead pin {side} taper dimensions")
    expected = {"overall_z": ("linear", part.bbox.zmax)}
    for i, (length, diameter) in enumerate(part.shaft_steps):
        expected[f"step{i}_dia"] = ("diameter", diameter)
        expected[f"step{i}_len"] = ("linear", length)
    for ref, (kind, value) in expected.items():
        dim = _one(ops, "shaft_dimension", view="front", kind=kind, ref=ref)
        if (not dim.get("pts") or not dim.get("pos") or dim.get("hide_text")
                or abs(float(dim["text"].strip("Φ()"))-value) > .0005):
            raise ValueError(f"missing or rounded pin dimension {ref}")
    return drawing, ops, dict(checks=checks, designer=props["DesignedBy"], scale=scale, notes=plan.notes,
                             operations=dict(Counter(op.op for op in ops)), dimensions=len(dims),
                             dimension_text={d["ref"]: d["text"] for d in dims},
                             taper_dimensions="technical_notes", native_executed=False, pdf_verified=False)


def compile_lead_pin(*, length_mm, diameter_mm, shoulder_span_mm, groove_mm, root_diameter_mm,
                     lead_mm, tip_diameter_mm, part_no, material, material_density_kg_m3=None) -> dict:
    """Span runs between the inner groove shoulders. Z=0 is the first end face."""
    from .adapters.solidworks.compile import compile_part
    from .adapters.solidworks.executor import SwExecutor

    dims = dict(Diameter=diameter_mm, Groove=groove_mm, Lead=lead_mm, Length=length_mm,
                Root=root_diameter_mm, Span=shoulder_span_mm, Tip=tip_diameter_mm)
    values = list(dims.values())
    if material_density_kg_m3 is not None:
        values.append(material_density_kg_m3)
    if (not all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in values)
            or not all(isinstance(v, str) and v.strip() == v and v for v in (part_no, material))
            or max(tip_diameter_mm, root_diameter_mm) >= diameter_mm
            or shoulder_span_mm+2*(groove_mm+lead_mm) >= length_mm):
        raise ValueError("expected a trial pin with two reduced ends, two grooves and positive cylindrical lands")
    end = dict(length="(Length-Span)/2-Groove", diameter="Diameter")
    groove = dict(length="Groove", diameter="Root")
    spec = PartSpec(
        name="LeadPin", part_no=part_no, title="双槽对称导入销试件", material=material,
        material_density_kg_m3=material_density_kg_m3, surface_treatment="待核", parameters=dims,
        properties=dict(DesignedBy="AI", DrawnBy="AI", CADMCP_REVIEW="hold"),
        base=dict(type="shaft", chamfer=0,
                  steps=[end, groove, dict(length="Span", diameter="Diameter"), groove, end],
                  end_tapers=[dict(side=side, length="Lead", end_diameter="Tip") for side in ("start", "end")]))
    part = resolve_part(spec)
    checks = summarize(check_part(part))
    if not checks["passed"]:
        raise ValueError(f"invalid lead pin: {checks['findings']}")
    ops = compile_part(spec, part, holes_via="cut")
    drawing, sheet_ops, preflight = _drawing(part)
    for op in ops+sheet_ops:
        signature(getattr(SwExecutor, "op_"+op.op)).bind(None, **op.args)
    return dict(part=spec.model_dump(mode="json"), drawing=drawing.planning_payload(),
                operations=[op.to_dict() for op in ops], volume_mm3=part.volume_mm3, mass_kg=part.mass_kg,
                checks=checks, drawing_preflight=preflight, **_trace(ops, part),
                native_executed=False, native_parameter_links=False, pdf_verified=False,
                retention_verified=False, strength_verified=False, purchase_authorized=False, production_release=False)
