"""A clearance fixture, with explicit surrogates for screws and an on-plate obstruction."""
from adjustment_plate import adjustment_request
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.slot_joint import SlotJoint, plan_slot_joint


def joint_request():
    def dimension(value):
        return dict(nominal_mm=value, error_mm=0.1)

    def screw(code, length, head, tool, price):
        return dict(code=code, length=dimension(length), head_max_mm=head, bearing_outer_min_mm=head-.4,
                    bearing_inner_max_mm=6.4, tool_max_mm=tool, unit_cost=price)

    return SlotJoint(
        basis="合成试验，四个 M6 盲孔。仅比较给定的直压头部及同轴圆柱工具，非标准件目录。",
        layout=adjustment_request(), grip=dimension(8), thread_depth=dimension(12),
        pilot_depth=dimension(15), min_projection_mm=7, min_thread_margin_mm=1,
        min_side_area_mm2=5, clearance_mm=.25, edge_loss_mm=.05,
        zones=[dict(name="Follower", kind="post", at_mm=(-15, -24), diameter_max_mm=12, location_mm=.05)],
        relocation=dict(name="Follower", step_mm=(1, 0), max_steps=4, basis="试验柱允许沿 X 正向移至 -11 mm"),
        hardware=[screw("Wide", 16, 18.8, 10, 1), screw("Short", 14, 10, 10, 1),
                  screw("Deep", 20, 10, 10, 1), screw("Narrow", 16, 8, 8, 1),
                  screw("Socket", 16, 10, 20, 1), screw("Compact", 16, 10, 10, 2)])


def trial_part(key, number, title, base, features=()):
    return PartSpec(name=key, title=title, part_no="CL-" + number, material="45#",
                    material_density_kg_m3=7850, surface_treatment="无", base=base, features=list(features))


def head_gauge(req, code):
    option, = [s for s in req.hardware if s.code == code]
    grip = req.grip.nominal_mm
    length = option.length.nominal_mm
    return trial_part("Gauge" + code, "03" if code == "Compact" else "X-" + code, "头部试规",
                      dict(type="shaft", steps=[dict(length=length-grip, diameter=4.8),
                                                dict(length=grip, diameter=req.layout.rods[0].diameter_max_mm),
                                                dict(length=6, diameter=option.head_max_mm)]))


def clamp_pose(req, name, shift, code):
    if req.relocation:
        raise ValueError("use the evaluated placement before building a pose")
    option, = [s for s in req.hardware if s.code == code]
    grip = req.grip.nominal_mm
    post, = req.zones

    def at(label, key, x, y, z):
        return dict(id=label, source="part:" + key, place=dict(mode="fixed", offset=[x, y, z]))

    # Plate underside at Z=20. The gauge tip is deliberately smaller than
    # the tap pilot. It reproduces only the shank through the slot and head.
    return AssemblySpec(
        name=name, title="调节板夹紧空间试验", part_no="CL-00" if name == "ClampTrial" else name,
        components=[dict(id="Base", source="part:ClampBase"),
                    at("Plate", "ClampPlate", 0, shift, 20),
                    at("Follower", "Follower", post.at_mm[0], post.at_mm[1]+shift, 20+grip)] +
                   [at(f"Check{i}", "Gauge"+code, *rod.at_mm, 20+grip-option.length.nominal_mm)
                    for i, rod in enumerate(req.layout.rods, 1)])


def clamp_jobs():
    req = joint_request()
    report = plan_slot_joint(req)
    if report["selected"] is None:
        raise ValueError("no permitted trial")
    req = SlotJoint.model_validate({**report["request"], "zones": report["evaluated_zones"], "relocation": None})
    choice = report["combinations"][report["selected"]]
    group = report["layouts"][choice["layout_index"]]
    w, h = req.layout.plate_mm
    jobs = []
    project = "ClampTrial"

    def plate(width, height, thickness):
        return dict(type="extrude", profile=dict(shape="rect", width=width, height=height), thickness=thickness)

    def sheet(model, qty, notes, **kwargs):
        return DrawingSpec(model=model.name, orientation="landscape",
                           notes=["几何试算，禁止投产。", *notes],
                           title_block=dict(Project=project, Quantity=str(qty), revision="T1", designer="AI"),
                           **kwargs).model_dump(mode="json")

    def add(part, notes, qty=1, size="A3", **kwargs):
        jobs.append(dict(part=part.model_dump(mode="json"), drawing=sheet(part, qty, notes, sheet=size, **kwargs)))

    tap = dict(feature="hole", name="ClampTap", type="tapped", size="M6", face="top",
               depth=req.pilot_depth.nominal_mm, thread_depth=req.thread_depth.nominal_mm,
               positions=[rod.at_mm for rod in req.layout.rods])
    add(trial_part("ClampBase", "01", "夹紧试验底座", plate(110, 130, 20), [tap]),
        ["盲孔底孔直段深 15，螺纹深 12，偏差均为 ±0.1 mm。", "孔心相对板心各轴位置偏差不超过 0.05 mm。"],
        size="A2", scale=1)
    jobs[-1]["drawing"]["title_block"]["revision"] = "T2"
    add(trial_part("ClampPlate", "02", "长槽试验板", plate(w, h, req.grip.nominal_mm), [group["feature"]]),
        ["板厚、槽宽、端圆心距偏差均为 ±0.1 mm。", "四槽对称，槽心相对板心各轴位置偏差不超过 0.05 mm。"],
        centered_slot_grid="Slots", sections="none")
    add(head_gauge(req, choice["code"]), ["小端仅模拟底孔内的定位段，无螺纹。"], qty=4)
    add(trial_part("Follower", "04", "随动占位柱",
                   dict(type="shaft", steps=[dict(length=16, diameter=req.zones[0].diameter_max_mm)])),
        ["仅模拟随动件所占空间。"])
    assy = clamp_pose(req, project, 0, choice["code"])
    drawing = sheet(assy, 1, ["上下板零位对中，上板沿 Y 移动 -6 至 +12 mm。",
                              f"占位柱心相对上板中心 X={req.zones[0].at_mm[0]:g}，Y={req.zones[0].at_mm[1]:g} mm。",
                              "仅查空间，试规不含螺纹，未设计锁止。"],
                    sheet="A2", scale=1, sections="none", bom_table=True, balloons=True, balloon_view="top")
    drawing["title_block"]["revision"] = "T2"
    return dict(project=project, report=report, plan=dict(jobs=jobs, assembly=assy.model_dump(mode="json"),
                                                        assembly_drawing=drawing))
