"""Replan a synthetic pivot demonstration fixture. All dimensions are trial inputs."""
import math

from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.rotary_clearance import RotarySweep, plan_rotary_clearance


def fixture_request(clearance_mm=4):
    return RotarySweep(
        basis="合成回转试算，闭合时臂沿 X，绕 Z 正向转动。仅查摆臂与固定方座。",
        axis="Z", origin_mm=[-58, -56, 0], start_deg=0, end_deg=90, clearance_mm=clearance_mm,
        moving={"Link": [-74, 62, -70, -42, 16, 30]},
        stationary={"Post": [-1, 25, 1, 27, 14, 38]},
        relocation=dict(stationary="Post", basis="方座及安装孔一起向右移，每次 2 mm",
                        axis="X", step_mm=2, steps=32))


def fixture_jobs(clearance_mm=4):
    req = fixture_request(clearance_mm)
    sweep = plan_rotary_clearance(req)
    trial = sweep["relocation"]["trial"]
    if trial is None:
        raise ValueError("no available post position in the trial range")
    x0, y0, _ = req.origin_mm
    x1, x2, y1, y2, _, _ = trial["box_mm"]
    x, y = (x1+x2)/2, (y1+y2)/2
    if max(abs(x1), abs(x2)) > 95 or max(abs(y1), abs(y2)) > 90:
        raise ValueError("post off base")
    project = "SwingTrial"
    notes = ["方案试算，禁止投产。"]
    jobs = []

    def add(key, number, label, base, positions=(), quantity=1):
        name = project + key
        part = PartSpec(name=name, title=label, part_no="SWT-" + number, material="45#",
                        material_density_kg_m3=7850, base=base,
                        features=[dict(feature="hole", type="simple", name="PinHole", size=13,
                                       positions=positions)] if positions else [])
        sheet = DrawingSpec(model=name, sheet="A3", orientation="landscape", notes=notes,
                            title_block=dict(Project=project, Quantity=str(quantity), revision="T1", designer="AI"))
        jobs.append(dict(part=part.model_dump(mode="json"), drawing=sheet.model_dump(mode="json")))

    def plate(width, depth, thickness):
        return dict(type="extrude", thickness=thickness, profile=dict(shape="rect", width=width, height=depth))

    add("Base", "01", "回转底板", plate(190, 180, 14), [(x0, y0), (x, y)])
    add("Link", "02", "回转摆臂", plate(136, 28, 14), [(-52, 0)])
    add("Post", "03", "试验方座", plate(26, 26, 24), [(0, 0)])
    add("Pin", "04", "试验销", dict(type="shaft", steps=[dict(length=38, diameter=12)]), quantity=2)

    def at(label, key, tx, ty, tz):
        return dict(id=label, source="part:" + project + key, place=dict(offset=[tx, ty, tz], mode="fixed"))

    assembly = AssemblySpec(
        name=project, part_no="SWT-00", title="回转间隙试装",
        components=[dict(id="Base", source="part:" + project + "Base"),
                    at("Post", "Post", x, y, 14), at("Link", "Link", x0+52, y0, 16),
                    at("Pivot", "Pin", x0, y0, 0), at("Locator", "Pin", x, y, 0)])
    drawing = DrawingSpec(
        model=project, sheet="A2", scale=1, orientation="landscape", sections="none",
        bom_table=True, balloons=True, balloon_view="front",
        notes=notes + [f"摆臂绕左销逆时针转 90°，与方座净距要求 {clearance_mm:g} mm。",
                       "仅核对名义位置，未设计支承、锁紧和限位。"],
        title_block=dict(Project=project, revision="T1", designer="AI"))
    return dict(project=project, request=req.model_dump(mode="json"), sweep=sweep,
                plan=dict(jobs=jobs, assembly=assembly.model_dump(mode="json"),
                          assembly_drawing=drawing.model_dump(mode="json")))


def probe_pose(job, *, name, angle_deg, original):
    """Two-body check. Keep diagnostic poses out of the drawing and its BOM."""
    point = job["request"]["origin_mm"]
    x, y = point[:2]
    x1, x2, y1, y2, _, _ = (job["request"]["stationary"]["Post"] if original
                            else job["sweep"]["relocation"]["trial"]["box_mm"])
    rad = math.radians(angle_deg)
    prefix = "part:" + job["project"]
    return AssemblySpec(name=name, title="摆臂位姿试验", part_no=name, components=[
        dict(id="Post", source=prefix+"Post",
             place=dict(offset=[(x1+x2)/2, (y1+y2)/2, 14], mode="fixed")),
        dict(id="Link", source=prefix+"Link",
             place=dict(offset=[x+52*math.cos(rad), y+52*math.sin(rad), 16],
                        rotate=[0, 0, angle_deg], mode="fixed"))])
