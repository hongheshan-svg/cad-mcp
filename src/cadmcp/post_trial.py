"""Nominal socket screws for a post trial, without helical thread geometry."""
import math

from .ir import PartSpec
from .ir.resolve import resolve_part
from .rules import check_part, summarize
from .standards import ext_thread


def socket_part(req, name, option):
    length = option["length_mm"]
    socket = req.solid
    major = ext_thread(req.thread)[0]
    r = socket.across_flats_mm/math.sqrt(3)
    points = [[r*math.cos(i*math.pi/3), r*math.sin(i*math.pi/3)] for i in range(6)]
    part = PartSpec(name=name, part_no=option["code"], title=f"试装螺钉{req.thread}×{length:g}",
                    category="standard", material=socket.material, surface_treatment="仅试装",
                    parameters=dict(Cap=req.head_diameter_mm, Head=req.head_height_mm, Major=major,
                                    UnderHead=length, SocketDepth=socket.depth_mm),
                    base=dict(type="extrude", thickness="Head", profile=dict(shape="circle", diameter="Cap")),
                    features=[dict(feature="boss", name="NominalRod", face="top", height="UnderHead",
                                   profile=dict(shape="circle", diameter="Major")),
                              dict(feature="pocket", name="Socket", face="bottom", depth="SocketDepth",
                                   profile=dict(shape="polygon", points=points))])
    checks = summarize(check_part(resolve_part(part)))
    if not checks["passed"]:
        raise ValueError(f"socket trial failed checks: {checks['findings']}")
    return part.model_dump(mode="json")


def socket_parts(spec, layout, selected):
    req = spec.post_screws
    variants = {}
    parts, components = [], []
    for key, label, bottom in (("bottom", "Base", True), ("top", "Arm", False)):
        option = selected[key]
        if option["code"] not in variants:
            name = "Post"+label+"Screw"
            variants[option["code"]] = name
            parts.append(socket_part(req, name, option))
        seat = (selected["depth_mm"] if bottom else
                sum(layout[k+"_size_mm"][2] for k in ("shoe", "post", "arm")))
        pattern = [(x, layout["post_y_mm"]+d) for d in spec.post_rows
                   for x in (-spec.post_pitch_mm/2, spec.post_pitch_mm/2)]
        for i, (x, y) in enumerate(pattern, 1):
            top = seat + (-1 if bottom else 1)*req.head_height_mm
            components.append(dict(id=f"{label}Bolt{i}", source="part:"+variants[option["code"]],
                                   place=dict(mode="fixed", offset=[x, y, top],
                                              rotate=[0 if bottom else 180, 0, 0])))
    return parts, components


def socket_reference(part):
    """Independent OCC solid, using the across-flats dimension and socket depth."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec

    q = part["parameters"]
    head = BRepPrimAPI_MakeCylinder(q["Cap"]/2, q["Head"]).Solid()
    rod = BRepPrimAPI_MakeCylinder(q["Major"]/2, q["Head"]+q["UnderHead"]).Solid()
    blank = BRepAlgoAPI_Fuse(head, rod).Shape()
    half = max(abs(y) for x, y in part["features"][1]["profile"]["points"])
    x = half/math.sqrt(3)
    poly = BRepBuilderAPI_MakePolygon()
    for a, b in ((2*x, 0), (x, half), (-x, half), (-2*x, 0), (-x, -half), (x, -half)):
        poly.Add(gp_Pnt(a, b, -1))
    poly.Close()
    face = BRepBuilderAPI_MakeFace(poly.Wire()).Face()
    socket = BRepPrimAPI_MakePrism(face, gp_Vec(0, 0, q["SocketDepth"]+1)).Shape()
    return BRepAlgoAPI_Cut(blank, socket).Shape()


def post_contacts(stack, spec, selected, frames, occurrences, parts, placed, native_report, *, tray=None):
    """Bind each contact to one measured pilot, not just a size or total volume."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from .axial_overlap import compare_axial_overlaps
    from .ir.assembly_resolve import apply
    from .learn.step_access import _cylinder
    from .learn.step_pair import _overlap
    from .learn.step_sections import _compare_solid
    from .standards import tap_drill

    joints, regions, issues = [], {}, []
    available = set(parts)
    paths = [(site, spec, selected[site["end"]], "BridgePost") for site in stack["sites"]]
    if tray:
        rest, mount, choice = tray
        paths.extend((site, mount.screws, choice, "BridgeArm") for site in rest["sites"])
    for site, family, option, receiving in paths:
        major = ext_thread(family.thread)[0]/2
        pilot = tap_drill(family.thread)/2
        seat, entry = site["seat_mm"], site["entry_mm"]
        axis = [0., 0., 1. if site["end"] == "bottom" else -1.]
        found = [k for k in available if parts[k]["part_no"] == option["code"]
                 and math.dist(apply(frames[k], (0, 0, family.head_height_mm)), seat) < 1e-5]
        if len(found) != 1:
            issues.append("screw_seat_mismatch")
            continue
        key, = found
        available.remove(key)
        reach = option["length_mm"]-site["grip_mm"]
        tip = [a+reach*b for a, b in zip(entry, axis, strict=True)]
        observed = apply(frames[key], (0, 0, family.head_height_mm+option["length_mm"]))
        if math.dist(tip, observed) > 1e-5 or not 0 < reach < site["straight_pilot_mm"]:
            issues.append(key+"_projection")
            continue
        ring = BRepAlgoAPI_Cut(_cylinder(entry, axis, major, 0, reach),
                               _cylinder(entry, axis, pilot, -1, reach+1)).Shape()
        volume, shape = _overlap(placed[key], placed[receiving])
        if not math.isfinite(volume) or volume <= 0:
            issues.append(key+"_missing_overlap")
            continue
        comparison = _compare_solid(shape, ring)
        if not comparison["matched"]:
            issues.append(key+"_off_annulus")
        regions[key] = dict(instance=occurrences[key], end=site["end"], code=option["code"],
                            entry_mm=entry, tip_mm=observed, projection_mm=reach, region=comparison)
        joints.append(dict(outer=occurrences[key], bore=occurrences[receiving],
                           basis="nominal screw vs measured pilot, cylindrical interference only",
                           origin_mm=list(entry), axis=axis, outer_profile_mm=[[0., major], [reach, major]],
                           bore_profile_mm=[[0., pilot], [site["straight_pilot_mm"], pilot]]))
    match = None
    count = 2*selected["quantity_per_end"]+(2 if tray else 0)
    if available or len(joints) != count:
        issues.append("incomplete_post_contacts")
    elif not issues:
        match = compare_axial_overlaps(native_report, joints)
        if match["consistent"] != count or match["unmatched_indices"]:
            issues.append("post_native_interference")
    return dict(issues=issues, regions=regions, native=match, thread_verified=False,
                strength_verified=False, production_release=False)
