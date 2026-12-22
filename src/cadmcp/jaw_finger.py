"""One parallel-gripper finger in its contact frame. Support lies along +X."""
from collections import Counter
import math
from pathlib import Path

from .ir import DrawingSpec, PartSpec
from .ir.resolve import resolve_part


def finger_spec(*, part_no, material, material_density_kg_m3=None, reach_mm, nose_mm, width_mm,
                tip_mm, root_mm, transition_mm, mount_mm, bore_mm, pitch_mm) -> PartSpec:
    """The contact plane is Z=0. The two holes are centred on the mounting length."""
    values = dict(Reach=reach_mm, Nose=nose_mm, Width=width_mm, Tip=tip_mm, Root=root_mm,
                  Transition=transition_mm, Mount=mount_mm, Bore=bore_mm, Pitch=pitch_mm)
    if (not all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in values.values())
            or not all(isinstance(s, str) and s.strip() and s.strip() == s for s in (material, part_no))):
        raise ValueError("expected a trial number, material and positive finite dimensions in mm")
    if not (tip_mm < root_mm and transition_mm <= reach_mm
            and bore_mm < min(width_mm, pitch_mm, mount_mm-pitch_mm)):
        raise ValueError("expected a thinner tip and two separate bores inside the mounting pad")
    return PartSpec(
        name="JawFinger", title="变截面平行夹指试件", part_no=part_no, material=material,
        material_density_kg_m3=material_density_kg_m3, surface_treatment="待核",
        parameters=dict(sorted(values.items())),
        properties=dict(DesignedBy="AI", DrawnBy="AI", CADMCP_REVIEW="hold"),
        base=dict(type="extrude", thickness="Root", profile=dict(
            shape="rect", width="Nose+Reach+Mount", height="Width", center=["(Reach+Mount-Nose)/2", 0])),
        features=[dict(feature="pocket", name="Step", face="top", depth="Root-Tip",
                       profile=dict(shape="rect", width="Nose+Transition", height="Width",
                                    center=["(Transition-Nose)/2", 0])),
                  dict(feature="hole", name="Mounts", type="simple", face="top", size="Bore", depth="through",
                       positions=[["Reach+(Mount-Pitch)/2", 0], ["Reach+(Mount+Pitch)/2", 0]])])


def _parameters(spec):
    dims = {f"{name.lower()}_mm": value for name, value in spec.parameters.items()}
    try:
        nominal = finger_spec(part_no=spec.part_no, material=spec.material,
                              material_density_kg_m3=spec.material_density_kg_m3, **dims)
    except TypeError as exc:
        raise ValueError("expected the stepped finger parameters") from exc
    if nominal != spec:
        raise ValueError("expected the original finger feature recipe")
    return dims


def finger_drawing(spec: PartSpec) -> DrawingSpec:
    _parameters(spec)
    return DrawingSpec(
        name=spec.name+"_Review", model=spec.name, sheet="A3",
        sections=[dict(view="front", through=["Mounts", "Step"], kind="full", label="A")],
        title_block=dict(designer="AI", revision="TRIAL", Quantity="1"),
        notes=["仅供几何评审，禁止加工、采购、装机和试载。",
               "以接触面为厚度基准，指尖厚 [[=Tip]]，根部厚 [[=Root]]。",
               "接触中心距前端 [[=Nose]]，台阶距前端 [[=Nose+Transition]]。",
               "安装段长 [[=Mount]]，两孔居中，中心距 [[=Pitch]]。",
               "材料、夹持力、强度、挠度和安装适配待核。"]).for_ai()


def _sheet(part, drawing):
    from .adapters.solidworks.compile import compile_model_drawing
    from .detailing import check_drawing, plan_part_drawing
    from .rules import summarize
    from .section import section_scope

    plan = plan_part_drawing(drawing, part, frame_left_mm=25.)
    plan.name = drawing.name
    checks = summarize(check_drawing(plan))
    scope = section_scope(part, plan.sections)
    ops = compile_model_drawing(plan, Path(part.name+".SLDPRT"), part, {}, "cut")

    def only(code, **fields):
        matches = [op.args for op in ops if op.op == code and all(op.args.get(k) == v for k, v in fields.items())]
        if len(matches) != 1:
            raise ValueError(f"expected one finger drawing operation: {code} {fields}")
        return matches[0]

    p, box = part.parameters, part.bbox
    props = only("set_custom_properties")["properties"]
    pdf = only("export", format="pdf")
    section = only("section_cut", view="front", kind="full", parent="top", label="A")
    floors = scope["cuts"][0]["nominal_floor_segments"]
    step = only("leader_note", ref="Step")
    if (not checks["passed"] or props["DesignedBy"] != "AI" or props["PartNo"] != part.part_no
            or not pdf.get("required") or not pdf.get("reopen_saved") or pdf.get("expected_notes") != list(plan.notes)
            or not section["required"] or scope["unselected_internal_groups"] or len(floors) != 1
            or floors[0]["pocket"] != "Step" or abs(floors[0]["thickness_mm"]-p["Tip"]) > 1e-6
            or not step.get("anchor") or abs(step["at_model"][0]-p["Transition"]) > 1e-6):
        raise ValueError("incomplete stepped finger drawing or section")

    # Ordinate zero is the front of the stock, not the pin contact point.
    top = only("model_view", view="top")
    diameter = only("through_hole_diameter", view="top", ref="Mounts")
    horizontal = only("ordinate_dimensions", view="top", orient="h")["targets"]
    vertical = only("ordinate_dimensions", view="top", orient="v")["targets"]
    xs = sorted(row["value_mm"] for row in horizontal)
    holes = part.holes[0].instances
    if (len(xs) != 2 or len(vertical) != 1 or not all(r["arc"] for r in horizontal+vertical)
            or math.dist(xs, [i.xyz[0]-box.xmin for i in holes]) > 1e-6
            or abs(vertical[0]["value_mm"]+box.ymin) > 1e-6 or abs(xs[1]-xs[0]-p["Pitch"]) > 1e-6
            or diameter["prefix"] != "2×" or diameter["diameter"] != p["Bore"]):
        raise ValueError("missing or displaced finger mounting dimensions")
    # Native EDGE selection needs a paper point on the circle. The planner
    # rounds sheet picks to 0.01 mm; this is not a machining tolerance.
    cx, cy = top["center"]
    scale = top["scale"]
    rims = [(cx+(i.xyz[0]-(box.xmin+box.xmax)/2)*scale, cy) for i in holes]
    radii = [math.dist(diameter["anchor"], center) for center in rims]
    radius = p["Bore"]*scale/2
    if min(radii) < .01 or sum(abs(r-radius) <= .01 for r in radii) != 1:
        raise ValueError("diameter pick is not on a unique mounting rim")
    return dict(status="compiled", designer=props["DesignedBy"], checks=checks,
                operations=dict(Counter(op.op for op in ops)), views=[v.type for v in plan.views],
                dimensions=len(plan.dims), section_scope=scope, notes=plan.notes, step_callout=step["text"],
                mounting_diameter=diameter, x_from_nose_mm=xs, y_from_edge_mm=vertical[0]["value_mm"],
                pitch_from_ordinates_mm=xs[1]-xs[0], native_executed=False, pdf_verified=False,
                production_release=False)


def compile_finger(spec: PartSpec) -> dict:
    """Compare the standard SW cuts with a separate extrusion of the XZ profile."""
    from .adapters.solidworks.compile import compile_part
    from .learn.jaw_finger import make_finger, replay_finger
    from .learn.step_change import _difference
    from .learn.step_pair import _bounds, _volume
    from .rules import check_part, summarize

    dims = _parameters(spec)
    part = resolve_part(spec)
    checks = summarize(check_part(part))
    if not checks["passed"]:
        raise ValueError(f"invalid finger: {checks['findings']}")
    operations = [op.to_dict() for op in compile_part(spec, part, holes_via="cut")]
    replay = replay_finger(operations)
    diff = _difference(make_finger(**dims), replay)
    if not diff["same_solid"] or not math.isclose(_volume(replay), part.volume_mm3, rel_tol=1e-9, abs_tol=1e-6):
        raise ValueError("finger cuts, side profile and resolved volume do not agree")
    drawing = finger_drawing(spec)
    return dict(part=spec.model_dump(mode="json"), drawing=drawing.planning_payload(), operations=operations,
                volume_mm3=part.volume_mm3, mass_kg=part.mass_kg, bounds_mm=_bounds(replay),
                mounting_centers_mm=[list(i.xyz) for i in part.holes[0].instances],
                checks=checks, drawing_preflight=_sheet(part, drawing), difference=diff,
                native_executed=False, gripping_force_verified=False, strength_verified=False,
                purchase_authorized=False, production_release=False)
