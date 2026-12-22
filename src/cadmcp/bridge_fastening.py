"""Trial four cap screws on the measured slider grid. No thread or load certification."""
import math
from itertools import product
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .blind_screw import blind_screw
from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, PartSpec
from .ir.assembly_resolve import matmul, rotate_xyz, translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.guide_retainer import GuideScrew, socket_screw_part
from .learn.guide_travel import GuideReadback
from .learn.step_pair import _bounds, _common, _mounted, _volume
from .standards import COARSE_PITCH
from .traverse_trial import EPS, _walls

Size = Annotated[float, Field(gt=0, le=10000)]
Error = Annotated[float, Field(ge=0, le=10000)]


class CapCatalog(Strict):
    supplier: Label
    sku: Label
    source: Label
    catalog_material: Label
    screw: GuideScrew
    full_thread: Literal[True]
    head_diameters_mm: tuple[Size, Size]
    head_heights_mm: tuple[Size, Size]


class SliderCatalog(Strict):
    code: Label
    source: Label
    thread: Label
    depth_mm: Size
    length_mm: Size
    width_mm: Size
    pitch_mm: tuple[Size, Size]


class StraightTool(Strict):
    code: Label
    source: Label
    flats_mm: Size
    blade_mm: Size
    overall_mm: Size
    handle_diameter_mm: Size
    entry_mm: Size
    withdrawal_gap_mm: Size
    clearance_mm: Size
    overhead_mm: Size | None = None  # above plate


class BridgeFastening(Strict):
    basis: Label
    catalog: CapCatalog
    block: SliderCatalog
    tool: StraightTool
    assembly_no: Label
    length_error_mm: Error
    grip_error_mm: Error
    depth_error_mm: Error
    radial_error_mm: Error
    recess_error_mm: Error
    minimum_bearing_mm: Size
    minimum_cover_mm: Size
    saved: RouteExport | None = None
    low: GuideReadback | None = None
    high: GuideReadback | None = None

    @model_validator(mode="after")
    def coherent(self):
        c, t = self.catalog, self.tool
        s = c.screw
        d, h = c.head_diameters_mm, c.head_heights_mm
        if d[0] > d[1] or h[0] > h[1] or s.socket_depth_mm >= h[0] or 2*s.socket_flats_mm/math.sqrt(3) >= d[0]:
            raise ValueError("invalid cap limits or socket")
        if (s.socket_flats_mm != t.flats_mm or t.entry_mm > s.socket_depth_mm
                or not t.entry_mm < t.blade_mm < t.overall_mm):
            raise ValueError("straight tool differs from socket or has invalid lengths")
        if (self.low or self.high) and not self.saved:
            raise ValueError("require the saved cap before assembly readback")
        return self


def _planes_x(body):
    """Dominant planar pair for comparison only. Keep the entire body for clearance."""
    from OCP.TopAbs import TopAbs_FACE
    from .jaw_fit import _each
    from .jaw_pickup import _face_area

    areas = {}
    for face in _each(body, TopAbs_FACE):
        a, b = _bounds(face)
        if b[0]-a[0] < 1e-6:
            x = round(a[0], 6)
            areas[x] = areas.get(x, 0.) + _face_area(face)
    return sorted(sorted(areas, key=areas.get, reverse=True)[:2])


def screen(bridge, plan, carriage):
    q = bridge.fastening
    c, b = q.catalog, q.block
    s = c.screw
    if s.thread != bridge.mounting_thread or b.thread != s.thread or s.length_mm not in bridge.screw_lengths_mm:
        raise ValueError("candidate differs from bridge thread or length options")
    major = float(s.thread[1:])
    if s.pitch_mm != COARSE_PITCH.get(major) or c.head_diameters_mm[0] <= major:
        raise ValueError("invalid screw pitch or shoulder")
    a, z = _bounds(carriage)
    planes = _planes_x(carriage)
    span = planes[1]-planes[0] if len(planes) == 2 else None
    pitch = [hi-lo for lo, hi in plan["grid_mm"]]
    depth = plan["assumed_hole_depth_mm"]
    if math.dist([*pitch, depth, z[1]-a[1]], [*b.pitch_mm, b.depth_mm, b.width_mm]) > EPS:
        raise ValueError("catalog pattern, width or depth differs from slider geometry")
    # The nominal smooth hole provides only one limiting depth. Derate it
    # once and use that same minimum for both limits, without inventing a pilot.
    limit = round(depth-q.depth_error_mm, 9)
    params = dict(length_mm=s.length_mm, grip_mm=plan["grip_mm"], thread_depth_mm=limit, pilot_depth_mm=limit,
                  min_projection_mm=bridge.min_projection_mm, min_thread_margin_mm=bridge.screw_margin_mm)
    for name, delta in zip(("length", "grip", "thread_depth", "pilot_depth"),
                           (q.length_error_mm, q.grip_error_mm, 0., 0.)):
        params[name+"_lower_mm"], params[name+"_upper_mm"] = -delta, delta
    axial = blind_screw(params)
    drill = resolve_part(PartSpec(**plan["part"])).holes[0].drill
    small, large = c.head_diameters_mm
    height = c.head_heights_mm[1]
    margins = dict(shank=(drill-major)/2-q.radial_error_mm,
                   head=(bridge.head_diameter_mm-large)/2-q.radial_error_mm,
                   bearing=(small-drill)/2-q.radial_error_mm,
                   cover=bridge.recess_mm-height-q.recess_error_mm)
    failures = list(axial["failures"])
    for k, value in margins.items():
        minimum = {"bearing": q.minimum_bearing_mm, "cover": q.minimum_cover_mm}.get(k)
        if value <= 0 or (minimum and value < minimum-1e-9):
            failures.append(k)
    if abs(z[0]-a[0]-b.length_mm) > EPS and (span is None or abs(span-b.length_mm) > EPS):
        failures.append("slider_length")
    result = dict(basis=q.basis, inputs=q.model_dump(mode="json", exclude={"saved", "low", "high"}),
                  slider=dict(envelope_mm=z[0]-a[0], dominant_planes_mm=planes, span_mm=span,
                              length_difference_mm=z[0]-a[0]-b.length_mm, pitch_mm=pitch, identity_verified=False),
                  depth_lower_bound_mm=limit, axial=axial, margins_mm=margins, failures=failures,
                  status="hold", part=None, ends={}, thread_verified=False, load_verified=False,
                  service_verified=False, purchase_authorized=False, motion_authorized=False, production_release=False)
    if not failures:
        result["part"] = socket_screw_part(s, large, height).model_dump(mode="json")
    return result


def verify_cap(c, body):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE
    from .learn.locator_walls import _items

    s = c.screw
    d, h = c.head_diameters_mm[1], c.head_heights_mm[1]
    major, length = float(s.thread[1:]), s.length_mm
    expected = [(0., 0., d, 0., h), (0., 0., major, h, h+length)]
    walls = _walls(body, 2, inner=False)
    volume = math.pi*(d*d*h+major*major*length)/4-math.sqrt(3)/2*s.socket_flats_mm**2*s.socket_depth_mm
    if (len(walls) != 2 or any(sum(math.dist(a, w) < EPS for w in walls) != 1 for a in expected)
            or abs(_volume(body)-volume) > 1e-4):
        raise ValueError("cap walls or volume differ from the gauge")
    angles = []
    for face in _items(body, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        n = plane.Axis().Direction().Coord()
        if abs(n[2]) > 1-1e-9:
            continue
        dist = sum(x*y for x, y in zip(n, plane.Location().Coord()))
        lo, hi = _bounds(face)
        if math.dist([n[2], abs(dist)*2, lo[2], hi[2]], [0., s.socket_flats_mm, 0., s.socket_depth_mm]) > EPS:
            raise ValueError("socket flats or depth differ")
        angles.append(math.atan2(n[1]*dist, n[0]*dist))
    angles.sort()
    if len(angles) != 6 or any(abs(v-angles[0]-i*math.pi/3) > 1e-6 for i, v in enumerate(angles)):
        raise ValueError("require six regular hex flats")
    return dict(volume_mm3=volume, flats=len(angles))


def _service(q, point, plate_top, obstacles):
    """Nominal straight withdrawal with the driver. Seat and tapped hole are intentional contacts."""
    from .learn.service_routes import _nearest
    from .learn.step_access import _cylinder
    from .learn.step_scene import _enclosing_box

    t, c = q.tool, q.catalog
    h = c.head_heights_mm[1]
    travel = plate_top-point[2]+h+c.screw.length_mm+t.withdrawal_gap_mm
    boxes = {k: _enclosing_box(v) for k, v in obstacles.items()}
    probes = dict(blade=(t.flats_mm/math.sqrt(3), -t.entry_mm, travel+t.blade_mm),
                  handle=(t.handle_diameter_mm/2, t.blade_mm-t.entry_mm, travel+t.overall_mm))
    checks = {}
    for name, (radius, start, stop) in probes.items():
        solid = _cylinder(point, (0., 0., 1.), radius, start, stop)
        checks[name] = _nearest([solid], obstacles, boxes)
    # Check head against neighbors including the other caps. Its own counterbore
    # and the axial through bore were independently checked for size and location.
    head = _cylinder(point, (0., 0., 1.), c.head_diameters_mm[1]/2, -h, travel)
    neighbors = {k: v for k, v in obstacles.items() if k != "Bridge"}
    checks["head"] = _nearest([head], neighbors, {k: boxes[k] for k in neighbors})
    need = point[2]+travel+t.overall_mm-plate_top+t.clearance_mm
    return dict(checks=checks, lift_mm=travel, required_overhead_mm=need,
                overhead_ok=None if t.overhead_mm is None else t.overhead_mm >= need,
                modeled_neighbors_clear=all(r["minimum_mm"] >= t.clearance_mm for r in checks.values()))


def _assembly(q, base, points, extension, key):
    from copy import deepcopy

    asm, files = deepcopy(base["assembly"]), dict(base["files"])
    name = Path(q.saved.native).name
    if (name.casefold() in {f.casefold() for f in files}
            or q.saved.native_sha256 in {v["sha256"] for v in files.values()}):
        raise ValueError("require an independent cap file")
    files[name] = dict(sha256=q.saved.native_sha256, configuration=q.saved.configuration)
    for label, (x, y, z) in points.items():
        asm["components"].append(dict(id=label, source="file:"+name, place=dict(
            mode="fixed", offset=[x+extension, y, z], rotate=[180., 0., 0.])))
    asm.update(name="Fastened"+key.title(), title="推板紧固件端位试装", part_no=q.assembly_no+"-"+key.upper())
    return dict(assembly=AssemblySpec(**asm).model_dump(mode="json"), files=files,
                guide_overlap_mm3=base["guide_overlap_mm3"], readback=None,
                rod_intersection_box_mm=base["rod_intersection_box_mm"])


def trial_caps(bridge, motion, carriage, parts, fixed, path, local, cap, records, continuous):
    from .jaw_contact import _patch
    from .jaw_pickup import _planes
    from .learn.translation import check_translation
    from .traverse_bridge import _capture

    q, plan = bridge.fastening, motion["bridge"]
    if not all(plan.get("ends", {}).get(k, {}).get("readback") for k in ("low", "high")):
        raise ValueError("require reopened bridge trials at both ends before adding caps")
    result = screen(bridge, plan, carriage)
    if not q.saved:
        return result
    if result["failures"]:
        raise ValueError("cannot seat this cap: "+str(result["failures"]))
    result["saved"] = verify_cap(q.catalog, cap)
    plate = _mounted(local, translate(*plan["offset_mm"])[:3])
    top = _bounds(plate)[1][2]
    shoulder = top-bridge.recess_mm
    points = {f"Cap{i}": (x, y, shoulder+q.catalog.head_heights_mm[1])
              for i, (x, y) in enumerate(product(*plan["grid_mm"]), 1)}
    pins = {k: _mounted(cap, matmul(translate(*v), rotate_xyz(180, 0, 0))[:3]) for k, v in points.items()}
    turn = rotate_xyz(-90, 0, 0)[:3]
    lands = list(_planes(_mounted(plate, turn), 1, shoulder))
    result["bearing_mm2"] = {}
    for label, pin in pins.items():
        area = _patch(lands, list(_planes(_mounted(pin, turn), -1, shoulder)))["area_mm2"]
        if area <= EPS or any(_common(pin, item) > 1e-6 for item in (plate, carriage, *parts.values())):
            raise ValueError("cap lacks seating or intersects moving parts")
        result["bearing_mm2"][label] = area
    result["external_clearance"] = check_translation(pins, fixed, path, motion["clearance_mm"], 1024)
    for key, base in plan["ends"].items():
        extension = motion["ends"][key]["extension_mm"]
        row = _assembly(q, base, points, extension, key)
        shifted = {k: _mounted(v, translate(-extension, 0., 0.)[:3]) for k, v in fixed.items()}
        scene = dict(shifted | parts | pins, Bridge=plate, Block=carriage)
        row["service"] = {k: _service(q, v, top, {n: s for n, s in scene.items() if n != k})
                          for k, v in points.items()}
        record = getattr(q, key)
        if record:
            row["readback"] = _capture(row, record, records[key], plan["rod_model_overlap_mm3"], continuous)
        result["ends"][key] = row
    return result
