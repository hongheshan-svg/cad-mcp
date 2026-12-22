"""Offline review of a straight cylindrical sleeve, using the standard checked-build IR."""
import math
from collections import Counter
from inspect import signature
from pathlib import Path

from .detailing import check_drawing, plan_part_drawing
from .ir import DrawingSpec, PartSpec
from .ir.resolve import MIN_SHAFT_BORE_WALL_MM, resolve_part
from .rules import check_part, summarize


def _one(ops, op, **expected):
    matches = [o.args for o in ops if o.op == op and all(o.args.get(k) == v for k, v in expected.items())]
    if len(matches) != 1:
        raise ValueError(f"expected one sleeve operation {op} {expected}")
    return matches[0]


def prepare_sleeve(*, name: str, number: str, title: str, material: str, outer_mm: float,
                   inner_mm: float, length_mm: float, review_notes: tuple[str, ...] = (),
                   material_density_kg_m3: float | None = None) -> dict:
    """Compile an unbroken axial section. Paper-space limits apply to this A3 layout only."""
    from .adapters.solidworks.compile import compile_model_drawing, compile_part
    from .adapters.solidworks.executor import SwExecutor

    if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0
           for v in (outer_mm, inner_mm, length_mm)):
        raise ValueError("sleeve dimensions must be finite positive numbers")
    if not all(isinstance(s, str) and s.strip() for s in (name, number, title, material)):
        raise ValueError("missing sleeve identity or material")
    if not isinstance(review_notes, tuple) or any(
            not isinstance(s, str) or not s.strip() or len(s.splitlines(keepends=True)) != 1
            or s != s.splitlines()[0] or "[[=" in s for s in review_notes):
        raise ValueError("expected individual literal review notes")
    wall = (outer_mm - inner_mm) / 2
    if wall < MIN_SHAFT_BORE_WALL_MM:
        raise ValueError("insufficient radial sleeve wall")
    scale = next((s for s in (5., 2., 1., .5, .2, .1)
                  if 8 <= length_mm*s <= 210 and outer_mm*s <= 85 and inner_mm*s >= 5 and wall*s >= 1), None)
    if scale is None:
        raise ValueError("no suitable A3 full-length sleeve scale")
    spec = PartSpec(name=name, part_no=number, title=title, material=material,
                    material_density_kg_m3=material_density_kg_m3,
                    parameters=dict(Outer=outer_mm, Inner=inner_mm, Length=length_mm),
                    base=dict(type="shaft", steps=[dict(length="Length", diameter="Outer")],
                              bores=[dict(diameter="Inner")]))
    part = resolve_part(spec)
    volume = math.pi * wall * (outer_mm+inner_mm) * length_mm / 2
    if (part.shaft_steps != [(length_mm, outer_mm)] or part.shaft_chamfer or len(part.shaft_bores) != 1
            or not math.isclose(part.volume_mm3, volume, rel_tol=1e-10, abs_tol=1e-6)):
        raise ValueError("unexpected sleeve profile or volume")
    bore, = part.shaft_bores
    if not bore["through"] or (bore["d"], bore["z0"], bore["z1"]) != (inner_mm, 0., length_mm):
        raise ValueError("expected full sleeve bore")
    drawing = DrawingSpec(model=name, name=name+"_DRW", sheet="A3", scale=scale, broken_view=False,
                          general_tolerance="", general_geometric_tolerance=None, surface_finish=None,
                          title_block=dict(designer="AI"),
                          notes=[*review_notes, "仅供名义几何评审，禁止投产。"]).for_ai()
    plan = plan_part_drawing(drawing, part, frame_left_mm=5.)
    plan.name = drawing.name
    checks = summarize(check_part(part) + check_drawing(plan))
    if not checks["passed"]:
        raise ValueError(f"sleeve review errors: {checks['findings']}")
    ops = compile_part(spec, part, holes_via="cut")
    sheet = compile_model_drawing(plan, Path(name+".SLDPRT"), part, {}, "cut")
    for op in ops+sheet:
        signature(getattr(SwExecutor, "op_"+op.op)).bind(None, **op.args)
    _one(ops, "driving_shaft_profile", steps=[(length_mm, outer_mm)])
    _one(ops, "revolve", feature="Base", sketch="SK_Shaft", angle=360)
    _one(ops, "sketch_circles", sketch="SK_BORE1", points=[[0, 0, 0]], diameter=inner_mm)
    _one(ops, "extrude_cut", feature="BORE1", sketch="SK_BORE1", end="through_all", depth=length_mm)
    _one(ops, "verify_shaft", expected=([(length_mm, outer_mm)], inner_mm))
    _one(ops, "save_as", name=name, ext=".SLDPRT")
    _one(sheet, "save_as", name=drawing.name, ext=".SLDDRW")
    view, = plan.views
    if view.breaks or not view.full_section:
        raise ValueError("incomplete sleeve axial section")
    _one(sheet, "model_view", view="front", model=name+".SLDPRT", scale=scale)
    _one(sheet, "broken_out_section", view="front", depth=outer_mm/2)
    targets = dict(step0_dia=outer_mm, bore0_dia=inner_mm, overall_z=length_mm)
    for ref, value in targets.items():
        kind = "linear" if ref == "overall_z" else "diameter"
        dim = _one(sheet, "shaft_dimension", ref=ref, kind=kind, expected=value, view="front")
        if (not dim.get("managed") or not dim.get("pts") or dim.get("hide_text")
                or float(dim["text"].removeprefix("Φ")) != value):
            raise ValueError(f"rounded or unbound sleeve dimension {ref}")
    props = _one(sheet, "set_custom_properties")["properties"]
    pdf = _one(sheet, "export", format="pdf", required=True, reopen_saved=True)
    if (sorted(_one(sheet, "record_shaft_drawing")["refs"]) != sorted(targets)
            or props["PartNo"] != number or props["Description"] != title
            or props["DrawnBy"] != "AI" or props["DesignedBy"] != "AI" or pdf["print_plan"]["designer"] != "AI"):
        raise ValueError("sleeve drawing identity or readback mismatch")
    part_json, drawing_json = spec.model_dump(mode="json"), drawing.planning_payload()
    return dict(part=part_json, drawing=drawing_json, steps=[dict(spec=s) for s in (part_json, drawing_json)],
                volume_mm3=volume, geometry=dict(outer_mm=outer_mm, inner_mm=inner_mm, length_mm=length_mm,
                                                wall_mm=wall, through=True, axis="Z", z_mm=[0., length_mm]),
                checks=checks, warnings=[f for f in checks["findings"] if f["severity"] == "warning"],
                operations=dict(part=dict(Counter(o.op for o in ops)), drawing=dict(Counter(o.op for o in sheet)),
                                signature_bindings=len(ops)+len(sheet)),
                drawing_preflight=dict(designer="AI", sheet=plan.sheet, scale=scale, views=[view.type],
                                       axial_section_depth_mm=outer_mm/2, dimensions_mm=targets,
                                       notes=plan.notes, reopen_saved=True, pdf_required=True),
                pending=["native_geometry", "material_mapping", "saved_dimensions", "printed_pdf", "engineering_review"],
                native_executed=False, pdf_verified=False, production_release=False)
