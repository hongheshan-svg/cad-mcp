"""Reopen an installed blind-joint trial with an ideal hex socket and a bent hexagonal gauge."""
import base64
import hashlib
import math

from .bench_export import _roundtrip
from .step_pair import _bounds, _require_solid, _volume
from .translation import _distance


def _point(p, direction, length):
    return tuple(x+n*length for x, n in zip(p, direction))


def _one(shape):
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    it = TopExp_Explorer(shape, TopAbs_SOLID)
    if not it.More():
        raise ValueError("missing gauge solid")
    obj = it.Current()
    it.Next()
    if it.More():
        raise ValueError("disconnected gauge")
    return _require_solid(obj)


def _hex(p, axis, radial, radius):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Vec

    pivot = gp_Ax1(gp_Pnt(*p), gp_Dir(*axis))
    poly = BRepBuilderAPI_MakePolygon()
    for i in range(6):
        u = gp_Vec(*radial).Rotated(pivot, i*math.pi/3).Coord()
        poly.Add(gp_Pnt(*_point(p, u, radius)))
    poly.Close()
    return BRepBuilderAPI_MakeFace(poly.Wire()).Face()


def _extrude(face, direction, length):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Vec

    return BRepPrimAPI_MakePrism(face, gp_Vec(*direction).Multiplied(length)).Shape()


def _key(tip, axis, radial, pose, d, bend):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeRevol
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Vec

    r = pose.across_flats_mm/math.sqrt(3)
    rise, run = pose.inserted_leg_mm-r-bend, pose.cross_leg_mm-r-bend
    if bend <= r or bend+2*r > d.elbow_loss_mm or rise <= d.insertion_mm or run <= 0:
        raise ValueError("bend outside screened elbow envelope")
    first = _extrude(_hex(tip, axis, radial, r), axis, rise)
    end = _point(tip, axis, rise)
    normal = gp_Vec(*axis).Crossed(gp_Vec(*radial))
    pivot = gp_Ax1(gp_Pnt(*_point(end, radial, bend)), gp_Dir(normal))
    elbow = BRepPrimAPI_MakeRevol(_hex(end, axis, radial, r), pivot, math.pi/2)
    straight = _extrude(elbow.LastShape(), radial, run)
    tool = _one(BRepAlgoAPI_Fuse(BRepAlgoAPI_Fuse(first, elbow.Shape()).Shape(), straight).Shape())
    expected = math.sqrt(3)/2*pose.across_flats_mm**2*(rise+run+bend*math.pi/2)
    if not math.isclose(_volume(tool), expected, rel_tol=1e-6):
        raise ValueError("unexpected hex key volume")
    return tool


def _screw(origin, axis, radial, joint, option, d):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from .step_access import _cylinder

    site = joint.sites[0]
    stock = _cylinder(origin, axis, joint.head_diameter_mm/2, 0., joint.head_height_mm)
    for r, lo, hi in [(joint.major_mm/2, -site.web_mm, 0.),
                      (site.drill_diameter_mm/2, -option.length_mm, -site.web_mm)]:
        stock = BRepAlgoAPI_Fuse(stock, _cylinder(origin, axis, r, lo, hi)).Shape()
    tip = _point(origin, axis, joint.head_height_mm-d.insertion_mm)
    recess = _extrude(_hex(tip, axis, radial, d.socket_af_mm/math.sqrt(3)), axis, d.insertion_mm+1)
    return _one(BRepAlgoAPI_Cut(stock, recess).Shape()), tip


def export_key(q, joint, report, shapes):
    req = q.export
    index = report["screening"]["selected"]
    if index is None:
        raise ValueError("no screened screw for key export")
    option = joint.options[index]
    trial = report["driver_trials"][option.code]
    objects = {"Seat": shapes["Seat"], "Tap": shapes["Tap"]}
    for path in req.context_paths:
        keys = [k for k, v in report["inventory"].items() if v["path"] == path]
        if not keys or any(k in objects or report["inventory"][k]["proxy"] for k in keys):
            raise ValueError("select distinct STEP-backed neighboring occurrences")
        objects.update((k, shapes[k]) for k in keys)
    return export_key_group(req, q.driver, joint, option, trial, objects)


def export_key_group(req, driver, joint, option, trial, objects):
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Vec

    if req.pose_code not in trial["common_poses"]:
        raise ValueError("key pose must cover the complete group")
    pose = next(p for p in driver.poses if p.code == req.pose_code)
    rows = trial["poses"][pose.code]["sites"]
    row = rows[req.site]
    if not any(a <= deg <= b for a, b in row["positive_index_starts_deg"]
               for deg in (req.angle_deg, req.angle_deg+360)):
        raise ValueError("select a screened positive 60 degree index start")
    objects = objects.copy()
    for i, site in enumerate(rows):
        axis, origin = site["outward"], site["origin_mm"]
        pivot = gp_Ax1(gp_Pnt(*origin), gp_Dir(*axis))
        radial = gp_Vec(*site["zero"]).Rotated(pivot, math.radians(req.angle_deg)).Coord()
        objects[f"Screw{i}"], tip = _screw(origin, axis, radial, joint, option, driver)
        if i == req.site:
            objects["Key"] = _key(tip, axis, radial, pose, driver, req.bend_radius_mm)
    reopened, data = _roundtrip(objects)
    gaps = {}
    for key, obj in reopened.items():
        if key == "Key":
            continue
        gap, overlap = _distance(reopened["Key"], obj, (0., 0., 0.))
        if overlap > 0 or ((key == f"Screw{req.site}") != (gap <= 1e-5)):
            raise ValueError("unexpected hex key contact after STEP readback")
        gaps[key] = gap
    return dict(scope="static_nominal_socket_pilot_and_key_gauges", pose=req.model_dump(mode="json"),
                screw=option.code, key_gaps_mm=gaps, solid_count=len(reopened),
                member_bounds_mm={k: _bounds(v) for k, v in reopened.items()},
                sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                release_authorized=False, motion_authorized=False, production_release=False)
