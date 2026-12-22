"""Synthetic signed-travel trial. These assumptions are not production requirements."""
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.slot_layout import SlotLayout, plan_slot_layout


def adjustment_request():
    return SlotLayout(
        basis="四根平行圆销固定，板沿 Y 平移。尺寸、偏差和相对费用仅供试算。",
        plate_mm=(96, 100), axis="y", moving="plate", travel_mm=(-6, 12),
        rods=[dict(at_mm=[x, y], diameter_max_mm=6) for y in (-17, 23) for x in (-27, 27)],
        tools=[dict(width_mm=w, setup_cost=c, cost_per_mm=1) for w, c in [(6.4, 1), (6.6, 5), (7, 14)]],
        pitch_step_mm=0.5, pitch_error_mm=0.1, width_error_mm=0.1,
        rod_location_mm=0.05, slot_location_mm=0.05, gap_mm=0.1, web_mm=5)


def trial_pose(request, name, shift):
    return AssemblySpec(
        name=name, part_no="ADJ-00" if name == "AdjustTrial" else name, title="调节行程试装",
        components=[dict(id=f"Rod{i}", source="part:AdjustPin",
                         place=dict(mode="fixed", offset=[*rod.at_mm, -6]))
                    for i, rod in enumerate(request.rods, 1)] + [
            dict(id="Plate", source="part:AdjustPlate", place=dict(mode="fixed", offset=[0, shift, 0]))])


def adjustment_jobs():
    request = adjustment_request()
    report = plan_slot_layout(request)
    if report["selected"] is None:
        raise ValueError("no trial layout")
    selected = report["candidates"][report["selected"]]
    w, h = request.plate_mm
    material = dict(material="45#", material_density_kg_m3=7850, surface_treatment="无")
    plate = PartSpec(name="AdjustPlate", title="四槽调节试板", part_no="ADJ-01", **material,
                     base=dict(type="extrude", thickness=8, profile=dict(shape="rect", width=w, height=h)),
                     features=[selected["feature"]])
    pin = PartSpec(name="AdjustPin", title="试配圆销", part_no="ADJ-02", **material,
                   base=dict(type="shaft", steps=[dict(length=20, diameter=request.rods[0].diameter_max_mm)]))
    project = "AdjustTrial"
    assembly = trial_pose(request, project, 0)

    def drawing(model, qty, notes, **kwargs):
        return DrawingSpec(model=model.name, sheet="A3", orientation="landscape",
                           notes=["行程试算，禁止投产。", *notes],
                           title_block=dict(Project=project, Quantity=str(qty), revision="T2", designer="AI"),
                           **kwargs).model_dump(mode="json")

    plate_sheet = drawing(plate, 1, ["槽宽和端圆心距允许偏差均为 ±0.10 mm。",
                                     "以板中心为原点，槽心 X、Y 各为 ±27、±20 mm。",
                                     "每个槽心在各轴的位置偏差不超过 0.05 mm。"],
                          centered_slot_grid="Slots", sections="none")
    pin_sheet = drawing(pin, len(request.rods), ["试配外径 5.98 至 6.00 mm。"])
    view = drawing(assembly, 1, ["销固定，板从零位沿 Y 移动 -6 至 +12 mm。",
                                 "以零位板心为原点，销心 X 取 ±27，Y 取 -17 和 23。",
                                 "销心各轴偏差不超过 0.05 mm。未设计支承和锁紧。"],
                   sections="none", scale=1, bom_table=True, balloons=True, balloon_view="front")
    return dict(project=project, report=report,
                plan=dict(jobs=[dict(part=part.model_dump(mode="json"), drawing=sheet)
                                for part, sheet in [(plate, plate_sheet), (pin, pin_sheet)]],
                          assembly=assembly.model_dump(mode="json"), assembly_drawing=view))
