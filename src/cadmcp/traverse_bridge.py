"""End-tapped carriage plates for a rigid inline cylinder trial."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from .blind_screw import blind_screw
from .bridge_fastening import BridgeFastening
from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.guide_travel import GuideReadback
from .rod_probe import RodProbe
from .learn.step_pair import _bounds
from .rod_engagement import RodEngagement, check_engagement
from .rules import check_part
from .traverse_trial import EPS, _walls

Positive = Annotated[float, Field(gt=0, le=1e4)]
Thread = Annotated[str, Field(pattern=r"^M[1-9][0-9]?(?:\.[0-9]+)?$")]


class FlatInterface(Strict):
    basis: Label
    modeled_bore_mm: Positive
    assumed_depth_mm: Positive


class TraverseBridge(Strict):
    basis: Label
    part_no: Label
    assembly_no: Label
    material: Label
    surface: Label
    height_mm: Positive
    edge_mm: Positive
    web_mm: Positive
    nut_margin_mm: Positive
    rod_thread: Thread
    rod_tap_mm: Positive
    pilot_mm: Positive
    rod_thread_margin_mm: Positive
    mounting_thread: Thread
    head_diameter_mm: Positive
    recess_mm: Positive
    screw_lengths_mm: list[Positive] = Field(min_length=1, max_length=32)
    min_projection_mm: Positive
    screw_margin_mm: Positive
    scale: Positive
    revision: Label = "T1"
    saved: RouteExport | None = None
    low: GuideReadback | None = None
    high: GuideReadback | None = None
    fastening: BridgeFastening | None = None
    flat_interface: FlatInterface | None = None
    rod_probe: RodProbe | None = None
    rod_engagement: RodEngagement | None = None

    @model_validator(mode="after")
    def coherent(self):
        if self.rod_engagement and not (self.low and self.high):
            raise ValueError("require both original bridge captures before checking rod engagement")
        if self.rod_probe and not (self.low and self.high):
            raise ValueError("require both original bridge captures before a rod probe")
        if self.low or self.high:
            if not self.saved:
                raise ValueError("bridge readback requires a saved plate")
        if len(set(self.screw_lengths_mm)) != len(self.screw_lengths_mm):
            raise ValueError("duplicate screw lengths")
        return self


def _grid(carriage, diameter):
    top = _bounds(carriage)[1][2]
    holes = [w for w in _walls(carriage, 2) if abs(w[4]-top) < EPS and abs(w[2]-diameter) < EPS]
    xs, ys = (sorted({h[i] for h in holes}) for i in (0, 1))
    if (len(holes) != 4 or len(xs) != 2 or len(ys) != 2 or len({w[:2] for w in holes}) != 4
            or len({h[3:] for h in holes}) != 1):
        raise ValueError("require four equal top cylinders in one rectangular pattern")
    return xs, ys, holes[0][4]-holes[0][3]


def _rod_diameter(rod, plane, tip, cy, cz):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    a, b = _bounds(rod)
    if tip <= plane+EPS:
        raise ValueError("rod must project beyond the nut")
    box = BRepPrimAPI_MakeBox(gp_Pnt(plane, a[1]-1, a[2]-1), gp_Pnt(tip+1, b[1]+1, b[2]+1)).Shape()
    clip = BRepAlgoAPI_Common(rod, box)
    if not clip.IsDone() or clip.Shape().IsNull():
        raise ValueError("cannot isolate the rod nose")
    lo, hi = _bounds(clip.Shape())
    if math.dist([lo[0], hi[0], lo[1]+hi[1], lo[2]+hi[2], hi[1]-lo[1]],
                 [plane, tip, 2*cy, 2*cz, hi[2]-lo[2]]) > EPS:
        raise ValueError("rod envelope is not centred on the cylinder axis")
    return hi[1]-lo[1]


def _part(q, dims):
    flat = q.flat_interface is not None
    relief = [] if flat else [
        dict(feature="pocket", face="bottom", name="Relief", depth="Step",
             profile=dict(shape="rect", width="Length-Land", height="Width", center=["Land/2", 0]))]
    return PartSpec(
        name="FlatBridge" if flat else "RodBridge", part_no=q.part_no,
        title="换轨推板试件" if flat else "横移推板试件", material=q.material, surface_treatment=q.surface,
        parameters=dims, base=dict(type="extrude", profile=dict(shape="rect", width="Length", height="Width"),
                                   thickness="Height"),
        features=[
            *relief,
            dict(feature="hole", face="top", name="Mount", type="counterbore", size=q.mounting_thread,
                 depth="through", counterbore=dict(diameter="HeadD", depth="HeadT"),
                 pattern=dict(kind="grid", origin=["First-Length/2", "-Span/2"], nx=2, ny=2, dx="Pitch", dy="Span")),
            dict(feature="hole", face="left", name="Rod", type="tapped", size=q.rod_thread,
                 depth="Pilot", thread_depth="Tap", drill_point_angle=118, positions=[[0, "Axis"]])])


def flat_drawing(part, scale, revision="T1"):
    return DrawingSpec(
        model=part.name, sheet="A2", orientation="landscape", scale=scale, projection="first_angle",
        views=[dict(type=t) for t in ("front", "top", "bottom", "left")]+[dict(type="iso", scale=scale*.4)],
        hole_table=True, part_left_reserve_mm=25, title_block=dict(designer="AI", revision=revision, Quantity="1"),
        notes=["换轨接口试件，禁止加工、采购或运行。", "杆端轴高从平底面量取，四孔按孔表复核。",
               "紧固件、有效牙深、锁紧、偏载及实际安装另核。", "支承板安装孔需另行设计复核。"])


def _drawing(q, part):
    if q.flat_interface:
        return flat_drawing(part, q.scale, q.revision)
    return DrawingSpec(
        model=part.name, sheet="A2", orientation="landscape", scale=q.scale, projection="first_angle",
        views=[dict(type=t) for t in ("front", "top", "bottom", "left")]+[dict(type="iso", scale=q.scale*.4)],
        hole_table=True, part_left_reserve_mm=25, title_block=dict(designer="AI", revision=q.revision, Quantity="1"),
        notes=["仅用于几何试装，禁止加工、采购或运行。",
               "底面从杆孔端留台长 [[=Land]]，余段全宽铣深 [[=Step]]。",
               "滑块安装面至沉孔肩厚 [[=Height-Step-HeadT]]。孔位按孔表复核。",
               "杆端及滑块螺纹、有效牙和配合待核。", "偏载、浮动补偿、锁紧及工具空间另验。"])


def design_bridge(q, carriage, rod, nut, axis_yz, clearance):
    cy, cz = axis_yz
    front, back = _bounds(carriage)
    nlo, nhi = _bounds(nut)
    # Use the flat forward face of the seating nut as the X datum.
    x = round(nhi[0], 6)
    tip = _bounds(rod)[1][0]
    nose = _rod_diameter(rod, x, tip, cy, cz)
    flat = q.flat_interface
    major = float(q.mounting_thread[1:])
    xs, ys, depth = _grid(carriage, flat.modeled_bore_mm if flat else major)
    if flat:
        if flat.modeled_bore_mm > major+EPS or flat.assumed_depth_mm > depth+EPS:
            raise ValueError("flat plate thread assumption exceeds observed hole")
        depth = flat.assumed_depth_mm
    if abs(sum(ys)/2-cy) > EPS:
        raise ValueError("cylinder not centred across slide hole rows")
    pitch, span = xs[1]-xs[0], ys[1]-ys[0]
    first = xs[0]-x
    # A flat underside sits on the runner. A stepped trial centres the rod in the thick end.
    axis = round(cz-back[2], 6) if flat else q.height_mm/2
    drop = 0. if flat else round(axis+back[2]-cz, 6)
    grip = q.height_mm-drop-q.recess_mm
    width = span+2*q.edge_mm
    length = first+pitch+q.edge_mm
    if not ((flat or 0 < drop < q.height_mm) and grip >= q.web_mm and 0 < first < length):
        raise ValueError("stock cannot provide a step and counterbore shoulder")
    if (min(cy+width/2-nhi[1], nlo[1]-(cy-width/2), cz+q.height_mm-axis-nhi[2], nlo[2]-(cz-axis))
            < q.nut_margin_mm-EPS):
        raise ValueError("stock cannot contain the nut envelope and edge allowance")
    if min(q.edge_mm-q.head_diameter_mm/2, min(pitch, span)-q.head_diameter_mm) < q.web_mm:
        raise ValueError("counterbore rim or spacing below required web")
    if (q.rod_tap_mm-(tip-x) < q.rod_thread_margin_mm-EPS or
            q.pilot_mm-q.rod_tap_mm < float(q.rod_thread[1:])/2-EPS):
        raise ValueError("rod projection or tap runout exceeds allowance")
    # Reserve even the point of the drill inside the full-height end.
    dims = dict(Length=length, Width=width, Height=q.height_mm, Axis=axis,
                First=first, Pitch=pitch, Span=span, HeadD=q.head_diameter_mm, HeadT=q.recess_mm,
                Tap=q.rod_tap_mm, Pilot=q.pilot_mm)
    if not flat:
        dims.update(Step=drop, Land=first/2)
    pilot = resolve_part(_part(q, dims)).holes[-1]
    if abs(pilot.nominal-nose) > EPS or min(axis, q.height_mm-axis, width/2)-pilot.nominal/2 < q.web_mm:
        raise ValueError("rod major envelope or end edge margin differs")
    total = pilot.depth+pilot.drill_point_depth
    if flat:
        land = first-q.head_diameter_mm/2
        shoulder_gap = None
        if land-total < q.web_mm:
            raise ValueError("insufficient web between rod pilot and mounting hole")
    else:
        land = math.ceil(total+q.web_mm-1e-9)
        shoulder_gap = front[0]-x-land
        if shoulder_gap <= clearance+EPS or first-land-q.head_diameter_mm/2 < q.web_mm:
            raise ValueError("insufficient space for drill point, step and slide end clearance")
        dims.update(Land=land)
    part = _part(q, dims)
    resolved = resolve_part(part)
    mount = resolved.holes[0]
    if mount.drill <= mount.nominal or q.head_diameter_mm <= mount.drill:
        raise ValueError("require clearance and a larger head recess")
    findings = check_part(resolved)
    if any(row["severity"] == "error" for row in findings):
        raise ValueError("bridge fails part checks: "+str(findings))
    screws = [dict(length_mm=s, **blind_screw(dict(length_mm=s, grip_mm=grip, thread_depth_mm=depth,
                   pilot_depth_mm=depth, min_projection_mm=q.min_projection_mm,
                   min_thread_margin_mm=q.screw_margin_mm))) for s in q.screw_lengths_mm]
    if all(s["failures"] for s in screws):
        raise ValueError("no screw meets the assumed projection and bottom reserve")
    return dict(basis=q.basis, part=part.model_dump(mode="json"), drawing=_drawing(q, part).model_dump(mode="json"),
                offset_mm=[x+length/2, cy, cz-axis], grid_mm=[xs, ys], shoulder_gap_mm=shoulder_gap,
                web_after_point_mm=land-total, grip_mm=grip, rod_diameter_mm=nose, projection_mm=tip-x,
                assumed_hole_depth_mm=depth, screws=screws, rules=findings, thread_verified=False,
                load_verified=False, production_release=False, motion_authorized=False,
                purchase_authorized=False, status="hold")


def verify_plate(plan, local):
    """Verify the end pilot, four complete shoulders and the relief before trial assembly."""
    from .learn.step_pair import _volume

    part = resolve_part(PartSpec(**plan["part"]))
    b, dim = part.bbox, plan["part"]["parameters"]
    lo, hi = _bounds(local)
    if (math.dist([*lo, *hi], [b.xmin, b.ymin, b.zmin, b.xmax, b.ymax, b.zmax]) > EPS
            or not math.isclose(_volume(local), part.volume_mm3, rel_tol=1e-8, abs_tol=.001)):
        raise ValueError("bridge envelope or volume changed")
    mount, pilot = part.holes
    ends = _walls(local, 0)
    shoulder = b.zmax-mount.cbore[1]
    expected = []
    for inst in mount.instances:
        x, y, top = inst.xyz
        expected.extend([(x, y, mount.cbore[0], shoulder, top), (x, y, mount.drill, dim.get("Step", 0.), shoulder)])
    walls = _walls(local, 2)
    if (len(walls) != len(expected) or any(sum(math.dist(a, w) < EPS for w in walls) != 1 for a in expected)
            or len(ends) != 1 or math.dist(ends[0], (0, dim["Axis"], pilot.drill, b.xmin, b.xmin+pilot.depth)) > EPS):
        raise ValueError("mounting shoulders or end pilot differ from bridge")
    return dict(volume_mm3=_volume(local), pilot_diameter_mm=pilot.drill, shoulder_count=len(mount.instances))


def _capture(row, record, raw, expected_rod, continuous):
    from .traverse_guide import _guide_capture

    result = _guide_capture(row, record, raw, row["guide_overlap_mm3"], continuous)
    names = result["instances"]
    target = sorted([names["Drive"], names["Bridge"]])
    hits, other = [], []
    for item in result["other_interferences"]:
        if sorted(item["components"]) == target:
            hits.append(item)
        else:
            other.append(item)
    measured = math.fsum(hit["volume_mm3"] for hit in hits)
    boxes = [(hit.get("location") or {}).get("body_box_mm") for hit in hits]
    envelope = None
    if boxes and all(isinstance(b, list) and len(b) == 6
                     and all(type(v) in (float, int) and math.isfinite(v) for v in b)
                     and all(b[i] < b[i+3] for i in range(3)) for b in boxes):
        envelope = [(min if i < 3 else max)(b[i] for b in boxes) for i in range(6)]
    expected = row["rod_intersection_box_mm"]
    result.update(drive_bridge_mm3=measured, drive_bridge_records=hits, other_interferences=other,
                  drive_bridge_box_mm=envelope, drive_bridge_box_consistent=bool(
                      envelope and expected and math.dist(envelope, expected) <= .001),
                  drive_bridge_volume_consistent=(bool(hits) == (expected_rod > 0) and
                                                  math.isclose(measured, expected_rod, abs_tol=.001, rel_tol=1e-5)))
    return result


def trial_bridge(q, motion, carriage, parts, fixed, path, axis_yz, local, records, continuous, probe_data=None):
    from copy import deepcopy
    from pathlib import Path

    from .ir import AssemblySpec
    from .ir.assembly_resolve import rotate_xyz, translate
    from .jaw_contact import _patch
    from .jaw_pickup import _planes
    from .learn.step_pair import _common, _mounted, _overlap
    from .learn.translation import check_translation
    from .traverse_trial import _contacts

    if not all(s["readback"] for s in motion["ends"].values()):
        raise ValueError("require both verified working poses before sizing the bridge")
    clearance = motion["clearance_mm"]
    plan = design_bridge(q, carriage, parts["Rod"], parts["Nut"], axis_yz, clearance)
    if not q.saved:
        return plan
    plan["saved"] = verify_plate(plan, local)
    offset = plan["offset_mm"]
    shape = _mounted(local, translate(*offset)[:3])
    nut = _contacts(parts["Nut"], shape, _bounds(shape)[0][0])
    top = _bounds(carriage)[1][2]
    turn = rotate_xyz(-90, 0, 0)[:3]
    bearing = _patch(list(_planes(_mounted(carriage, turn), 1, top)),
                     list(_planes(_mounted(shape, turn), -1, top)))
    if (min(nut, bearing["area_mm2"]) <= EPS or _common(shape, carriage) > 1e-6
            or _common(shape, parts["Nut"]) > 1e-6):
        raise ValueError("require seating on both the nut and slide without penetration")
    sweep = check_translation({"Bridge": shape}, fixed, path, clearance, 1024)
    rod, overlap = _overlap(shape, parts["Rod"])
    plan.update(nut_contact_mm2=nut, block_contact_mm2=bearing["area_mm2"], external_clearance=sweep,
                rod_model_overlap_mm3=rod, ends={}, thread_fit_unresolved=True)
    name = Path(q.saved.native).name
    for key, end in motion["ends"].items():
        asm, files = deepcopy(end["assembly"]), dict(end["files"])
        if (name.casefold() in {f.casefold() for f in files}
                or q.saved.native_sha256 in {v["sha256"] for v in files.values()}):
            raise ValueError("require distinct bridge and trial components")
        files[name] = dict(sha256=q.saved.native_sha256, configuration=q.saved.configuration)
        delta = [offset[0]+end["extension_mm"], *offset[1:]]
        asm["components"].append(dict(id="Bridge", source="file:"+name, place=dict(mode="fixed", offset=delta)))
        asm.update(name="Bridge"+key.title(), title="横移推板端位试装", part_no=q.assembly_no+"-"+key.upper())
        bounds = [x+(end["extension_mm"] if i == 0 else 0.)
                  for v in _bounds(overlap) for i, x in enumerate(v)] if rod else None
        row = dict(offset_mm=end["offset_mm"], rod_intersection_box_mm=bounds,
                   assembly=AssemblySpec(**asm).model_dump(mode="json"),
                   files=files, guide_overlap_mm3=end["guide_overlap_mm3"], readback=None)
        record = getattr(q, key)
        if record:
            row["readback"] = _capture(row, record, records[key], rod, continuous)
        plan["ends"][key] = row
    if q.rod_probe:
        from .rod_probe import rod_probe

        plan["rod_probe"] = rod_probe(q, plan, local, parts["Rod"], overlap, continuous, *probe_data)
    if q.rod_engagement:
        plan["rod_engagement"] = check_engagement(q.rod_engagement, q, plan, parts["Rod"], parts["Nut"], axis_yz)
    return plan
