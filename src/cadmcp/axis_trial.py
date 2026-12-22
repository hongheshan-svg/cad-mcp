"""Editable trial of two measured rectangular pilot blocks on a crossed adapter."""
import math

from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly_resolve import apply, matmul, rotate_xyz, same_frame, translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.step_pair import _bounds, _mounted, placement
from .opposed_pilots import opposed_part, opposed_solid
from .rules import check_part, hole_edge_screen_mm, summarize


class AxisCapture(Strict):
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    adapter: RouteExport
    carriage: RouteExport
    tool: RouteExport


class AxisTrial(Strict):
    assembly_part_no: Label
    carriage_part_no: Label
    tool_part_no: Label
    block_material: Label
    basis: Label
    capture: AxisCapture | None = None


def _block(width, length, height, pitch, diameter, depth, angle):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    base = BRepPrimAPI_MakeBox(gp_Pnt(-width/2, -length/2, 0), width, length, height).Solid()
    r = diameter/2
    for y in (-pitch/2, pitch/2):
        drill = gp_Ax2(gp_Pnt(0, y, height+1), gp_Dir(0, 0, -1))
        tip = gp_Ax2(gp_Pnt(0, y, height-depth), gp_Dir(0, 0, -1))
        for cutter in (BRepPrimAPI_MakeCylinder(drill, r, depth+1),
                       BRepPrimAPI_MakeCone(tip, r, 0, r/math.tan(math.radians(angle/2)))):
            cut = BRepAlgoAPI_Cut(base, cutter.Shape())
            if not cut.IsDone() or cut.Shape().IsNull():
                raise ValueError("invalid interface block")
            base = cut.Shape()
    return base


def _identify(end, body):
    from .learn.step_sections import _compare_solid

    face = end["face"]
    lo, hi = _bounds(body)
    axis = next(i for i, v in enumerate(face["outward"]) if v)
    h = hi[axis]-lo[axis]
    width, length = end["symmetric_span_mm"]
    pitch = end["pair_pitch_mm"]
    profile = dict(width=width, length=length, height=h, pitch=pitch,
                   diameter=face["diameters_mm"][0], depth=end["straight_depths_mm"][0],
                   angle=end["tip_angles_deg"][0])
    if not 0 < profile["angle"] < 180 or max(end["total_depths_mm"]) >= h:
        raise ValueError("invalid blind pilot depth or tip")
    local = dict(axis="y", outward=[0, 0, -1], centers_mm=[[0, y, h] for y in (-pitch/2, pitch/2)])
    pose = placement(local, face, 1)
    ref = _block(**profile)
    check = _compare_solid(_mounted(body, pose), ref)
    result = dict(profile=profile, to_local_mm=pose, source_check=check, pattern="single" if check["matched"] else "unknown",
                  mating_centers_mm=local["centers_mm"])
    if check["matched"]:
        return result, ref
    # Only missing cuts can explain a second pair. Prove the *whole* solid
    # matches before changing the feature family or exposing the far port.
    gap = h - 2*max(end["total_depths_mm"])
    if check["source_only_mm3"] > check["numerical_epsilon_mm3"] or gap <= 0:
        return result, ref
    args = dict(width=length, thickness=width, **{k: profile[k] for k in ("pitch", "diameter", "depth", "angle")})
    args = {k: round(v, 8) for k, v in args.items()}
    pair = [[h/2, y, width/2] for y in (-pitch/2, pitch/2)]
    second_pose = placement(dict(axis="y", outward=[-1, 0, 0], centers_mm=pair), face, 1)
    opposed = opposed_solid(h, **args)
    comparison = _compare_solid(_mounted(body, second_pose), opposed)
    if not comparison["matched"]:
        result["opposed_check"] = comparison
        return result, ref
    result.update(pattern="opposed", source_check=comparison, single_end_check=check,
                  stock_profile=args, to_local_mm=second_pose, tip_gap_mm=gap,
                  mating_centers_mm=pair, far_centers_mm=[[-x, y, z] for x, y, z in pair])
    return result, opposed


def _job(request, key, model, block):
    trial = request.board.drive.trial
    profile = block["profile"]
    identity = dict(name=model, part_no=getattr(trial, key+"_part_no"),
                    title="滑台接口试块" if key == "carriage" else "工具接口试块",
                    material=trial.block_material, surface_treatment="无")
    if block["pattern"] == "opposed":
        part = opposed_part(profile["height"], block["stock_profile"], **identity)
        layout = dict(orientation="landscape", part_left_reserve_mm=40)
        note = "两端按底孔试画，螺纹待核。"
    else:
        part = PartSpec(
            **identity,
            parameters=dict(Width=profile["width"], Length=profile["length"], Height=profile["height"],
                            Spacing=profile["pitch"], Pilot=profile["diameter"], Depth=profile["depth"]),
            base=dict(type="extrude", profile=dict(shape="rect", width="Width", height="Length"),
                      thickness="Height"),
            features=[dict(feature="hole", name="Pilots", face="top", type="simple", size="Pilot",
                           depth="Depth", drill_point_angle=profile["angle"],
                           positions=[[0, "-Spacing/2"], [0, "Spacing/2"]])])
        # The hole table raises the section. Keep its label right of the inverted A3 part number.
        scale = 1 if max(profile["width"], profile["length"], profile["height"]) <= 50 else "auto"
        layout = dict(scale=scale, hole_table=True, part_left_reserve_mm=75)
        note = "材料为试验假设，紧固待核。"
    sheet = DrawingSpec(model=model, sheet="A3", **layout,
                        title_block=dict(Project=request.project, revision=request.revision, designer="AI",
                                         Quantity="1", QuantityLayout="GBAboveDescription"),
                        notes=["只核对外形与底孔，禁止投产。", note]).for_ai()
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()), summarize(
        check_part(resolve_part(part)))


def _verify(capture, observed, blocks, refs, poses, plate, thickness):
    from .learn.step_sections import _compare_solid
    from .learn.step_pair import _common

    parts, solids = observed
    info = dict(exports={}, matches={}, errors=[], axis_errors_mm={}, far_errors_mm={}, overlaps_mm3={})
    actual = {}
    for key in poses:
        record = getattr(capture, key)
        hits = [(name, matrix) for name, (path, config, matrix) in parts.items()
                if (path, config) == (record.native, record.configuration)]
        if len(hits) != 1:
            info["errors"].append(key+"_occurrence")
            continue
        name, matrix = hits[0]
        actual[key] = matrix
        info["matches"][key] = name
        if not same_frame(poses[key], matrix):
            info["errors"].append(key+"_pose")
        if key != "adapter":
            check = info["exports"][key] = _compare_solid(solids[key], refs[key])
            if not check["matched"]:
                info["errors"].append(key+"_export")
    if not info["errors"]:
        for key, centers, z in (("carriage", plate["centers_mm"][2:], 0),
                                ("tool", plate["centers_mm"][:2], thickness)):
            errors = [math.dist(apply(actual["adapter"], (x, y, z)),
                                apply(actual[key], point))
                      for (x, y), point in zip(centers, blocks[key]["mating_centers_mm"], strict=True)]
            info["axis_errors_mm"][key] = errors
            if max(errors) > 1e-6:
                info["errors"].append(key+"_axis")
            if "far_centers_mm" in blocks[key]:
                height = blocks[key]["profile"]["height"]
                far_z = z + (height if key == "tool" else -height)
                far = [math.dist(apply(actual["adapter"], (x, y, far_z)), apply(actual[key], point))
                       for (x, y), point in zip(centers, blocks[key]["far_centers_mm"], strict=True)]
                info["far_errors_mm"][key] = far
                if max(far) > 1e-6:
                    info["errors"].append(key+"_far_axis")
        placed = {key: _mounted(solids[key], matrix[:3]) for key, matrix in actual.items()}
        for a, b in (("carriage", "adapter"), ("adapter", "tool"), ("carriage", "tool")):
            volume = _common(placed[a], placed[b])
            info["overlaps_mm3"][a+"_"+b] = volume
            if volume:
                info["errors"].append("overlap_"+a+"_"+b)
    info["matched"] = not info["errors"]
    return info


def plan_trial(request, report, mounts, observed):
    drive = report["drive"]
    choice = drive["selected"]
    settings = request.board.drive
    trial = settings.trial
    issues = []
    out = drive["trial"] = dict(issues=issues, status="hold", production_release=False,
                                basis=trial.basis, fasteners_verified=False, blocks={})
    report["unresolved"].append("接口试块仅复核静态几何，须另核实际选型、紧固和运动。试装有问题时不可用接板单件替代整组")
    numbers = [trial.assembly_part_no, trial.carriage_part_no, trial.tool_part_no, settings.adapter.part_no]
    reserved = [job["part"]["part_no"] for job in report["jobs"]]
    if "assembly" in report:
        reserved.append(report["assembly"]["part_no"])
    if "probe" in report:
        for obj in (report["probe"], report["probe"].get("seating", {})):
            if "job" in obj:
                reserved.append(obj["job"]["part"]["part_no"])
    keys = {s.casefold() for s in numbers}
    if len(keys) != 4 or keys.intersection(s.casefold() for s in reserved):
        raise ValueError("distinct trial part and assembly numbers required")
    faces = report["drive_interfaces"]
    thickness = settings.adapter.thickness_mm
    jobs = [drive["job"]]
    components = [dict(id="Plate", source="part:AxisAdapter", place=dict(mode="fixed"))]
    poses = {"adapter": translate(0, 0, 0)}
    refs = {}
    for key, model, face, body in (("tool", "ToolBlock", faces["tool"], mounts[0]),
                                    ("carriage", "SlideBlock", faces["carriages"][choice], mounts[1])):
        block, refs[key] = _identify(face, body)
        out["blocks"][key] = block
        if not block["source_check"]["matched"]:
            issues.append(key+"_profile")
            continue
        profile = block["profile"]
        web = hole_edge_screen_mm(profile["diameter"])
        span = profile["diameter"] + 2*web
        block["edge_screen"] = dict(minimum_web_mm=web, minimum_width_mm=span,
                                    minimum_length_mm=profile["pitch"]+span,
                                    actual_web_mm=(min(profile["width"], profile["length"]-profile["pitch"])
                                                   - profile["diameter"])/2)
        job, block["checks"] = _job(request, key, model, block)
        if any(f["rule"] == "R002" for f in block["checks"]["findings"]):
            issues.append(key+"_edge")
            continue
        if not block["checks"]["passed"]:
            issues.append(key+"_rules")
            continue
        jobs.append(job)
        if block["pattern"] == "opposed":
            rotation = [0, 90, -90] if key == "tool" else [0, -90, 0]
        else:
            rotation = [180, 0, 90] if key == "tool" else [0, 0, 0]
        orient = rotate_xyz(*rotation)
        center = [sum(axis)/2 for axis in zip(*block["mating_centers_mm"], strict=True)]
        target = [0, 0, thickness if key == "tool" else 0]
        offset = [round(a-b, 10) for a, b in zip(target, apply(orient, center), strict=True)]
        poses[key] = matmul(translate(*offset), orient)
        if "far_centers_mm" in block:
            block["far_centers_assembly_mm"] = [apply(poses[key], pt) for pt in block["far_centers_mm"]]
        components.append(dict(id=key.title(), source="part:"+model,
                               place=dict(mode="fixed", offset=offset, rotate=rotation)))
    if issues:
        return
    if trial.capture:
        out["capture"] = _verify(trial.capture, observed, out["blocks"], refs, poses,
                                 drive["trials"][choice]["adapter"], thickness)
        if not out["capture"]["matched"]:
            issues.append("assembly_readback")
            return
    asm = AssemblySpec(name="AxisFit", title="横移轴接口试装", part_no=trial.assembly_part_no, components=components)
    sheet = DrawingSpec(model=asm.name, sheet="A3", sections="none",
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")], balloon_view="front",
                        title_block=dict(Project=request.project, revision=request.revision, designer="AI"),
                        notes=["仅试装接口块，不含紧固件。", "承载及运动待核，禁止投产。"]).for_ai()
    out.update(jobs=jobs, assembly=asm.model_dump(mode="json"), assembly_drawing=sheet.planning_payload())
