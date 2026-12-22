"""Register pad through bores and clip their back faces against a table STEP."""
import math

from ..ir.assembly_resolve import apply
from ..ir.resolve import resolve_part
from ..pad_ring import plan_pad_ring
from .step_pair import _bounds, _mounted, _read
from .step_shoulders import measure_step_shoulders

_EPS = 1e-5


def _area(shape):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(shape, props)
    result = props.Mass()
    if not math.isfinite(result) or result < 0:
        raise ValueError("invalid footprint area")
    return result


def _boolean(op):
    from OCP.BRepCheck import BRepCheck_Analyzer

    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("invalid table contact operation")
    return op.Shape()


def _footprint(part, holes):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    b = part.bbox
    c = next((f["size"] for f in part.finishes if f["type"] == "chamfer"), 0.)
    wire = BRepBuilderAPI_MakePolygon()
    for x, z, dx, dz in [(b.xmin, b.zmin, 1, 1), (b.xmax, b.zmin, -1, 1),
                         (b.xmax, b.zmax, -1, -1), (b.xmin, b.zmax, 1, -1)]:
        pts = [(x, z+dz*c), (x+dx*c, z)] if c else [(x, z)]
        for u, v in pts if dx == dz else reversed(pts):
            wire.Add(gp_Pnt(u, b.ymax, v))
    wire.Close()
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    for _, point, diameter in holes:
        cutter = gp_Ax2(gp_Pnt(point[0], b.ymax-1, point[2]), gp_Dir(0, 1, 0))
        face = _boolean(BRepAlgoAPI_Cut(face, BRepPrimAPI_MakeCylinder(cutter, diameter/2, 2).Shape()))
    expected = b.size[0]*b.size[2]-2*c*c-sum(math.pi*d*d/4 for _, _, d in holes)
    if expected <= 0 or not math.isclose(_area(face), expected, abs_tol=_EPS):
        raise ValueError("could not verify the pad contact face")
    return face


def _opening_coverage(face, openings):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    low, high = _bounds(face)
    result = []
    for center, diameter in openings:
        r = diameter/2
        if any(center[i]+r < low[i] or center[i]-r > high[i] for i in (0, 1)):
            continue
        axis = gp_Ax2(gp_Pnt(center[0], center[1], center[2]-1), gp_Dir(0, 0, 1))
        tool = BRepPrimAPI_MakeCylinder(axis, r, 2).Shape()
        covered = _area(_boolean(BRepAlgoAPI_Common(face, tool)))
        if covered > _EPS:
            result.append(dict(center_mm=center, diameter_mm=diameter, covered_mm2=covered,
                               covered_fraction=covered/(math.pi*r*r)))
    return result


def review_support(req, table, data):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    report = plan_pad_ring(req)
    part = resolve_part(req.part)
    if not part.holes or any(not h.through or not h.cbore or h.intermediate_recesses
                             or h.drill_point_exit_depth is not None for h in part.holes):
        raise ValueError("expected simple through counterbores")
    b = part.bbox
    holes = [(f"{h.name}[{inst.index}]", (inst.xyz[0], b.ymax, inst.xyz[2]), h.drill)
             for h in part.holes for inst in h.instances]
    if len(holes) > 64 or len(holes)*len(report["pads"]) > 512:
        raise ValueError("too many mounting sites")
    raw = measure_step_shoulders(data)
    if raw["sha256"] != table.sha256:
        raise ValueError("table digest mismatch")
    pilots = []
    for i, p in enumerate(raw["blind_pilots"]):
        direction = [sum(a*b for a, b in zip(row, p["inward"])) for row in table.pose]
        if math.dist(direction, (0, 0, 1)) < _EPS:
            pilots.append((i, apply(table.pose, p["rim_center_mm"]), p))
    openings = []
    for pair in raw["plane_to_plane_bores"]:
        for bore in pair:
            center = apply(table.pose, bore["rim_center_mm"])
            direction = [sum(a*b for a, b in zip(row, bore["inward"])) for row in table.pose]
            if abs(center[2]-req.mounting_z_mm) <= _EPS and math.dist(direction, (0, 0, 1)) <= _EPS:
                openings.append((center, bore["pilot_diameter_mm"]))
    if len(openings)*len(report["pads"]) > 4096:
        raise ValueError("too many table openings")
    solid = _mounted(_read(data), table.pose)
    if abs(_bounds(solid)[0][2]-req.mounting_z_mm) > _EPS:
        raise ValueError("table bottom differs from mounting plane")
    footprint = _footprint(part, holes)
    area = _area(footprint)
    used = set()
    matched = 0
    for pad in report["pads"]:
        t = math.radians(pad["phase_deg"])
        c, s = math.cos(t), math.sin(t)
        r = req.pitch_radius_mm-(b.xmin+b.xmax)/2
        mid = (b.zmin+b.zmax)/2
        pose = [[c, 0, s, req.axis_xy_mm[0]+c*r-s*mid],
                [s, 0, -c, req.axis_xy_mm[1]+s*r+c*mid],
                [0, 1, 0, req.mounting_z_mm-b.ymax]]
        sites = []
        for name, pt, diameter in holes:
            xyz = apply(pose, pt)
            hits = [(i, p) for i, center, p in pilots if math.dist(center, xyz) <= _EPS]
            site = dict(name=name, center_mm=xyz, through_mm=diameter, matched=False)
            if len(hits) == 1 and hits[0][0] not in used:
                i, p = hits[0]
                used.add(i)
                matched += 1
                site.update(matched=True, pilot_index=i, pilot_mm=p["pilot_diameter_mm"],
                            straight_mm=p["straight_depth_mm"])
            sites.append(site)
        placed = _mounted(footprint, pose)
        common = _boolean(BRepAlgoAPI_Common(placed, solid))
        covered = _opening_coverage(placed, openings)
        supported = _area(common)
        if supported > area+_EPS:
            raise ValueError("contact area exceeds footprint")
        pad.update(world_from_pad_mm=pose, sites=sites, back_area_mm2=area, supported_mm2=supported,
                   unsupported_mm2=max(0., area-supported), covered_table_bores=covered,
                   residual_mm2=area-supported-sum(row["covered_mm2"] for row in covered))
    count = len(holes)*len(report["pads"])
    if matched != count:
        report["issues"].append("pilot_registration_review")
    if any(p["unsupported_mm2"] > _EPS for p in report["pads"]):
        report["issues"].append("partial_support")
    if any(p["covered_table_bores"] for p in report["pads"]):
        report["issues"].append("through_bore_coverage_review")
    report["unverified"].remove("support_cutouts")
    report["unverified"].extend(["tap_designation", "thread_engagement", "contact_pressure"])
    report.update(table=table.model_dump(mode="json"), mounting_sites=count, aligned_sites=matched)
    return report
