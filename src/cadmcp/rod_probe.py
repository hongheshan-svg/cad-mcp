"""Isolate the tapped region of a rod joint with a separate, nonfunctional control plate."""
from copy import deepcopy
import math
from pathlib import Path

from pydantic import model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly_resolve import translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.guide_travel import GuideReadback
from .learn.step_pair import _bounds, _common, _mounted, _overlap, _volume
from .learn.tap_overlap import tap_partition
from .rules import check_part
from .traverse_trial import EPS, _walls


class RodProbe(Strict):
    basis: Label
    part_no: Label
    assembly_no: Label
    saved: RouteExport | None = None
    low: GuideReadback | None = None
    high: GuideReadback | None = None

    @model_validator(mode="after")
    def coherent(self):
        if (self.low or self.high) and not self.saved:
            raise ValueError("rod probe captures require a saved control")
        return self


def _recipe(plan, probe, hole):
    spec = deepcopy(plan["part"])
    spec.update(name="RodControl", title="杆端干涉对照件", part_no=probe.part_no)
    end = spec["features"][-1]
    if end["name"] != "Rod" or end["type"] != "tapped" or end["face"] != "left":
        raise ValueError("require one end tap on the bridge")
    end.update(type="counterbore", size=hole.drill, counterbore=dict(diameter=hole.nominal, depth="Tap"),
               thread_depth=None)
    part = PartSpec(**spec)
    resolved = resolve_part(part)
    findings = check_part(resolved)
    if any(f["severity"] == "error" for f in findings):
        raise ValueError("control fails part checks: "+str(findings))
    sheet = deepcopy(plan["drawing"])
    sheet.update(model=part.name, notes=[
        "仅供实体干涉对照，禁止加工、采购、装机或替换原推板。",
        "杆孔入口按假设螺纹大径扩至深 [[=Tap]]，保留原底孔和钻尖。",
        "对照孔无螺纹，不具备连接功能。其余接口按原试件复核。"])
    return dict(part=part.model_dump(mode="json"), drawing=DrawingSpec(**sheet).model_dump(mode="json"),
                rules=findings)


def _verify_control(original, control, hole):
    """The entire change must be the prescribed cylindrical cut, including its exact depth."""
    from .learn.step_access import _cylinder

    x, y, z = hole.instances[0].xyz
    end = x+hole.thread_depth
    walls = sorted(_walls(control, 0), key=lambda w: w[3])
    required = [(y, z, hole.nominal, x, end), (y, z, hole.drill, end, x+hole.depth)]
    if len(walls) != 2 or any(math.dist(a, b) > EPS for a, b in zip(walls, required)):
        raise ValueError("control shoulder or remaining pilot differs")
    cut = _cylinder((x, y, z), (1, 0, 0), hole.nominal/2, 0., hole.thread_depth)
    expected = math.pi/4*(hole.nominal**2-hole.drill**2)*hole.thread_depth
    removed = _volume(original)-_volume(control)
    extra = _volume(control)-_common(original, control)
    if max(abs(removed-expected), abs(extra), abs(_common(cut, original)-expected),
           _common(cut, control)) > EPS:
        raise ValueError("control differs outside the prescribed tap region")
    return dict(removed_mm3=removed, expected_mm3=expected, added_mm3=max(0., extra))


def _nose_profile(rod, entry, radius, pilot, insertion):
    """Reconstruct a straight end or one coaxial chamfer. Reject other profiles without guessing."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone
    from OCP.TopAbs import TopAbs_FACE
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from .jaw_fit import _each
    from .learn.step_access import _cylinder

    x, y, z = entry
    tip = x+insertion
    # A wrench flat behind the nut can trim the same cylindrical face. Only inspect the projection.
    a, b = _bounds(rod)
    box = BRepPrimAPI_MakeBox(gp_Pnt(x, a[1]-1, a[2]-1), gp_Pnt(tip+1, b[1]+1, b[2]+1)).Shape()
    volume, nose = _overlap(rod, box)
    walls = [w for w in _walls(nose, 0, inner=False)
             if math.dist(w[:3], (y, z, 2*radius)) <= EPS and w[3] <= x+EPS < w[4]]
    if len(walls) != 1:
        return None
    straight = min(insertion, walls[0][4]-x)
    taper = insertion-straight
    end = radius
    pieces = [_cylinder(entry, (1, 0, 0), radius, 0., straight)]
    if taper > EPS:
        flats = [(a, b) for face in _each(rod, TopAbs_FACE) for a, b in [_bounds(face)]
                 if max(abs(a[0]-tip), abs(b[0]-tip)) <= EPS]
        if len(flats) != 1:
            return None
        a, b = flats[0]
        end = (b[1]-a[1])/2
        if not EPS < end < radius-EPS or math.dist((a[1], a[2], b[1], b[2]),
                                                     (y-end, z-end, y+end, z+end)) > EPS:
            return None
        axis = gp_Ax2(gp_Pnt(x+straight, y, z), gp_Dir(1, 0, 0))
        pieces.append(BRepPrimAPI_MakeCone(axis, radius, end, taper).Shape())
    common = sum(_common(rod, piece) for piece in pieces)
    if max(abs(volume-common), abs(sum(map(_volume, pieces))-common)) > EPS:
        return None
    # Integrate the frustum only to the point at which it fits inside the pilot.
    r = max(end, pilot)
    run = taper*(radius-r)/(radius-end) if taper > EPS else 0.
    expected = math.pi*((radius**2-pilot**2)*straight +
                        run*((radius**2+radius*r+r**2)/3-pilot**2))
    return dict(straight_mm=straight, taper_mm=taper, end_diameter_mm=2*end,
                annular_end_mm=straight+run, expected_overlap_mm3=expected)


def _swap(row, probe, key, overlap, volume):

    asm, files = deepcopy(row["assembly"]), dict(row["files"])
    bridge, = [item for item in asm["components"] if item["id"] == "Bridge"]
    name = Path(probe.saved.native).name
    if (name.casefold() in {k.casefold() for k in files}
            or probe.saved.native_sha256 in {v["sha256"] for v in files.values()}):
        raise ValueError("require distinct control part and filename")
    del files[bridge["source"].removeprefix("file:")]
    files[name] = dict(sha256=probe.saved.native_sha256, configuration=probe.saved.configuration)
    bridge["source"] = "file:"+name
    asm.update(name="Control"+key.title(), title="杆端干涉对照装配", part_no=probe.assembly_no+"-"+key.upper())
    box = None
    if volume:
        box = [v+d for pt in _bounds(overlap) for v, d in zip(pt, bridge["place"]["offset"])]
    return dict(offset_mm=row["offset_mm"], assembly=AssemblySpec(**asm).model_dump(mode="json"), files=files,
                guide_overlap_mm3=row["guide_overlap_mm3"], rod_intersection_box_mm=box, readback=None)


def rod_probe(q, plan, original, rod, overlap, continuous, control, records):
    from .traverse_bridge import _capture

    probe = q.rod_probe
    if len({s.casefold() for s in (q.part_no, q.assembly_no, probe.part_no, probe.assembly_no)}) != 4:
        raise ValueError("give the control and its assembly separate trial numbers")
    hole = resolve_part(PartSpec(**plan["part"])).holes[-1]
    entry = [v+d for v, d in zip(hole.instances[0].xyz, plan["offset_mm"])]
    v = plan["rod_model_overlap_mm3"]
    band = tap_partition(entry, (1, 0, 0), hole.nominal/2, hole.drill/2,
                         min(plan["projection_mm"], hole.thread_depth), (overlap, v) if v else None)
    nose = _nose_profile(rod, entry, hole.nominal/2, hole.drill/2, plan["projection_mm"])
    consistent = nose is not None and abs(nose["expected_overlap_mm3"]-v) <= EPS
    result = dict(basis=probe.basis, status="hold", thread_verified=False, production_release=False,
                  motion_authorized=False, purchase_authorized=False, partition=band, ends={},
                  nose_profile=nose, profile_consistent=consistent,
                  thread_reserve_mm=hole.thread_depth-plan["projection_mm"],
                  pilot_reserve_mm=hole.depth-plan["projection_mm"], **_recipe(plan, probe, hole))
    if not probe.saved:
        return result
    result["saved"] = _verify_control(original, control, hole)
    # Recompute in the original plate frame, then translate the residual box to each working pose.
    local_rod = _mounted(rod, translate(*[-v for v in plan["offset_mm"]])[:3])
    residual, intersection = _overlap(control, local_rod)
    result["residual_mm3"] = residual
    for key, row in plan["ends"].items():
        trial = _swap(row, probe, key, intersection, residual)
        result["ends"][key] = trial
        record = getattr(probe, key)
        if record:
            cap = trial["readback"] = _capture(trial, record, records[key], residual, continuous)
            before = row["readback"]
            trial["isolated_to_tap_region"] = bool(
                consistent and v > EPS and band["outside_mm3"] <= EPS and residual <= EPS
                and before["drive_bridge_volume_consistent"] and before["drive_bridge_box_consistent"]
                and not cap["drive_bridge_records"] and cap["drive_bridge_volume_consistent"]
                and all(r["guide_consistent"] and not r["other_interferences"] for r in (before, cap)))
    return result
