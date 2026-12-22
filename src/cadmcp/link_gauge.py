"""A two-hole interface coupon, independent of the original clevis and pivot."""
import math

from .detailing import check_drawing, plan_part_drawing
from .ir import DrawingSpec, PartSpec
from .ir.resolve import resolve_part
from .rules import check_part, summarize
from .section import section_scope


def link_gauge_job(*, part_no: str, length_mm: float, width_mm: float, thickness_mm: float,
                   pitch_mm: float, bore_mm: float, counterbore_mm: float, depth_mm: float,
                   material: str) -> dict:
    """Centre the row on local XY. Z=0 seats on the mating plate, +Z faces the screw heads."""
    if any(not isinstance(s, str) or not s.strip() or s.strip() != s for s in (part_no, material)):
        raise ValueError("expected a separate trial part number and an explicit trial material")
    params = dict(Length=length_mm, Width=width_mm, Thick=thickness_mm, Pitch=pitch_mm,
                  Bore=bore_mm, Recess=counterbore_mm, SeatDepth=depth_mm)
    if not all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in params.values()):
        raise ValueError("expected finite positive gauge dimensions in mm")
    walls = dict(end_mm=(length_mm-pitch_mm-counterbore_mm)/2,
                 side_mm=(width_mm-counterbore_mm)/2,
                 between_mm=pitch_mm-counterbore_mm,
                 shoulder_mm=(counterbore_mm-bore_mm)/2,
                 web_mm=thickness_mm-depth_mm)
    if min(walls.values()) <= 0:
        raise ValueError("the two counterbores need distinct openings, positive walls and a supporting shoulder")
    part = PartSpec(
        name="LinkMountGauge", title="固定座孔列检验试片", part_no=part_no,
        material=material, surface_treatment="待核", parameters=params,
        base=dict(type="extrude", profile=dict(shape="rect", width="Length", height="Width"),
                  thickness="Thick"),
        features=[dict(feature="hole", name="Mounts", face="top", type="counterbore", size="Bore",
                       counterbore=dict(diameter="Recess", depth="SeatDepth"), depth="through",
                       positions=[["-Pitch/2", 0], ["Pitch/2", 0]])])
    drawing = DrawingSpec(
        model=part.name, name=part.name + "_Review", sheet="A3", hole_table=True,
        sections=[dict(kind="full", view="front", through=["Mounts"], label="A")],
        title_block=dict(designer="AI", revision="TRIAL", Quantity="1"),
        notes=["仅核孔距 [[=Pitch]] 和沉孔台阶，禁止加工、采购及承载试验。",
               "材料、孔位公差和座面贴合待核。"]).for_ai()
    resolved = resolve_part(part)
    plan = plan_part_drawing(drawing, resolved, frame_left_mm=25.)
    plan.name = drawing.name
    checks = summarize(check_part(resolved) + check_drawing(plan))
    if not checks["passed"]:
        raise ValueError(f"invalid interface gauge or drawing: {checks['findings']}")
    scope = section_scope(resolved, plan.sections)
    # An automatic local section can show a recess while missing the shoulder.
    if (len(scope["cuts"]) != 1 or len(plan.hole_table) != 2
            or {h["index"] for h in scope["cuts"][0]["axial_counterbores"]} != {0, 1}):
        raise ValueError("the review drawing must tabulate and axially section both counterbores")
    volume = (length_mm * width_mm * thickness_mm
              - math.pi/2 * (bore_mm**2 * walls["web_mm"] + counterbore_mm**2 * depth_mm))
    if not math.isclose(volume, resolved.volume_mm3, rel_tol=1e-10, abs_tol=1e-6):
        raise ValueError("resolved gauge volume does not match its stepped hole dimensions")
    model = part.model_dump(mode="json")
    sheet = drawing.planning_payload()
    steps = [dict(spec=model, expect=dict(volume_mm3=volume, volume_tol_mm3=.001)),
             dict(spec=sheet, expect=dict(pdf_pages=1))]
    return dict(part=model, drawing=sheet, steps=steps, checks=checks, section_scope=scope,
                centers_xy_mm=[list(inst.uv) for inst in resolved.holes[0].instances],
                seating_z_mm=0., opening_z_mm=thickness_mm, shoulder_z_mm=walls["web_mm"],
                margins=walls, volume_mm3=volume, mass_kg=resolved.mass_kg,
                scope="mounting_interface_coupon", native_executed=False, seating_verified=False,
                strength_verified=False, purchase_authorized=False, production_release=False)
