"""Static, retracted actuator on the high end of a newly made traverse plate."""
import math
from pathlib import Path

from pydantic import Field

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, same_frame, translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_contact import _patch
from .jaw_pickup import Pose, _planes
from .learn.guide_travel import GuideReadback, match_guide_trial
from .learn.step_pair import _bounds, _common, _mounted, _volume
from .stepped_joint import _rigid_matrix
from .traverse_options import Code

EPS = 1e-5


class TraverseMount(Strict):
    candidate: Code
    basis: Label
    assembly_no: Label
    plate: RouteExport
    seat: RouteExport
    drive: RouteExport
    drive_bodies: int = Field(ge=1, le=32)
    end_from_seat_mm: Pose = Field(description="零件到板高端坐标系，方向与新板局部系相同，原点为高端底边中点")
    end_from_drive_mm: Pose = Field(description="完全缩回的气缸到同一高端坐标系。杆尖与缸尾须分别为轴向两极值")
    old_rear_mm: float = Field(ge=-1e8, le=1e8, description="原装同口径尾部极值，按横移轴坐标")
    shoulder_depth_mm: float = Field(gt=0, le=1e5, description="从板高端向外量至气缸台肩支承面")
    scale: float = Field(gt=0, le=10)
    iso_scale: float | None = Field(default=None, gt=0, le=10, description="可指定轴测图的实际比例，默认随图纸布局")
    revision: Label = "T1"
    readback: GuideReadback | None = None


def _walls(shape, axis, *, inner=True):
    """Full circular walls only. Group the two half faces often exported by SW."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    from .jaw_fit import _each
    from .jaw_pickup import _face_area

    groups = {}
    for obj in _each(shape, TopAbs_FACE):
        face = TopoDS.Face(obj)
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Cylinder:
            continue
        cyl = surface.Cylinder()
        if (face.Orientation() == TopAbs_REVERSED) != (inner == cyl.Direct()):
            continue
        if abs(cyl.Axis().Direction().Coord()[axis]) < 1-1e-12:
            continue
        center = [v for i, v in enumerate(cyl.Location().Coord()) if i != axis]
        key = tuple(round(v, 6) for v in (*center, 2*cyl.Radius(), *(p[axis] for p in _bounds(face))))
        groups[key] = groups.get(key, 0.) + _face_area(face)
    return [k for k, area in groups.items() if k[4] > k[3]+EPS and
            math.isclose(area, math.pi*k[2]*(k[4]-k[3]), rel_tol=1e-6, abs_tol=1e-6)]


def _contacts(left, right, x):
    # Reuse the coplanar patch integrator in its Y-normal frame.
    turn = rotate_xyz(0, 0, 90)[:3]
    a = list(_planes(_mounted(left, turn), 1, x))
    b = list(_planes(_mounted(right, turn), -1, x))
    return _patch(a, b)["area_mm2"]


def _holes(spec, rail, plate, seat, end):
    b = spec.bbox
    if (math.dist(_bounds(plate)[0], (b.xmin, b.ymin, b.zmin)) > EPS or
            math.dist(_bounds(plate)[1], (b.xmax, b.ymax, b.zmax)) > EPS or
            not math.isclose(_volume(plate), spec.volume_mm3, rel_tol=1e-7, abs_tol=.001)):
        raise ValueError("plate envelope or volume differs from the proposed blank")
    ends, rails, bores = _walls(plate, 0), _walls(plate, 2), _walls(seat, 0)
    back = _bounds(seat)[0][0]
    taps, row = [], []
    for hole in spec.holes:
        if hole.name != rail and hole.face != "left":
            continue
        for inst in hole.instances:
            x, y, z = inst.xyz
            if hole.name == rail:
                expected = (x, y, hole.drill, z-hole.depth, z)
                if not any(math.dist(expected, w) < EPS for w in rails):
                    raise ValueError("missing or displaced rail pilot")
                row.append(x)
            else:
                expected = (y, z, hole.drill, x, x+hole.depth)
                if not hole.thread_depth or not any(math.dist(expected, w) < EPS for w in ends):
                    raise ValueError("high end pilot differs from proposal")
                matches = [d for cy, cz, d, lo, hi in bores if d > hole.nominal and
                           math.dist((cy, cz, lo, hi), (y, z, back, end)) < EPS]
                if len(matches) != 1:
                    raise ValueError("seat needs a coaxial through bore at every high end tap")
                taps.append(dict(yz_mm=[y, z], major_mm=hole.nominal, bore_mm=matches[0],
                                 radial_allowance_mm=(matches[0]-hole.nominal)/2))
    if not taps or not row:
        raise ValueError("require high end taps and a rail row")
    return taps, row, bores


def _neck(bores, bodies, shoulder, end):
    # Demand one continuous cylindrical register through the front land.
    matches = []
    for i, body in enumerate(bodies):
        for y, z, diameter, lo, hi in _walls(body, 0, inner=False):
            if lo > shoulder+EPS or hi < end-EPS:
                continue
            for cy, cz, bore, a, b in bores:
                if (math.dist((y, z, shoulder, end), (cy, cz, a, b)) <= EPS and bore > diameter):
                    matches.append(dict(body=i, yz_mm=[y, z], diameter_mm=diameter, bore_mm=bore,
                                        radial_allowance_mm=(bore-diameter)/2))
    if len(matches) != 1:
        raise ValueError("require one coaxial actuator register spanning the shoulder bore")
    return matches[0]


def plan_mount(request, options_report, mount, plate, seat, drive, records=None):
    row = options_report["candidates"].get(mount.candidate)
    if not row or not row["feasible"] or "trial" not in row:
        raise ValueError("require a feasible new plate candidate")
    trial = row["trial"]
    spec = resolve_part(PartSpec(**trial["blank"]["part"]))
    end = -trial["length_mm"]/2
    poses = [translate(0, 0, 0)] + [matmul(translate(end, 0, 0), _rigid_matrix(m))
                                    for m in (mount.end_from_seat_mm, mount.end_from_drive_mm)]
    names, components = {}, []
    for key, ref, pose in zip(("Plate", "Seat", "Drive"), (mount.plate, mount.seat, mount.drive), poses):
        file = Path(ref.native).name
        names[file] = dict(sha256=ref.native_sha256, configuration=ref.configuration)
        offset, angles = [r[3] for r in pose[:3]], euler_xyz(pose)
        if not same_frame(matmul(translate(*offset), rotate_xyz(*angles)), pose, tol=1e-8):
            raise ValueError("cannot represent the proposed mounting rotation")
        components.append(dict(id=key, source="file:"+file, place=dict(mode="fixed", offset=offset, rotate=angles)))
    if len({f.casefold() for f in names}) != 3 or len(drive) != mount.drive_bodies:
        raise ValueError("require three distinct files and the declared drive body count")
    seat = _mounted(seat, poses[1][:3])
    drive = [_mounted(s, poses[2][:3]) for s in drive]
    center = sum(trial["support_mm"])/2
    tip = center-max(_bounds(s)[1][0] for s in drive)
    rear = center-min(_bounds(s)[0][0] for s in drive)
    if abs(tip-trial["after"]["request"]["retracted_tip_mm"]) > EPS:
        raise ValueError("mounted rod tip differs from the retracted datum")
    if abs(rear-mount.old_rear_mm-row["rear_shift_mm"]) > EPS:
        raise ValueError("actual rear envelope differs from the declared rear shift")
    taps, rail, bores = _holes(spec, request.blank.rail_feature, plate, seat, end)
    if math.dist(sorted(center-x for x in rail), trial["hole_centers_mm"]) > EPS:
        raise ValueError("rail row differs from trial")
    shoulder = end-mount.shoulder_depth_mm
    neck = _neck(bores, drive, shoulder, end)
    overlaps = [_common(plate, seat)] + [_common(a, b) for a in (plate, seat) for b in drive]
    if not all(abs(v) <= 1e-6 for v in overlaps):
        raise ValueError("solid overlap at the proposed mounting")
    area = _contacts(seat, plate, end)
    shoulder_area = _contacts(drive[neck["body"]], seat, shoulder)
    if min(area, shoulder_area) <= EPS:
        raise ValueError("missing end or shoulder support patch")
    asm = AssemblySpec(name="TraverseMountTrial", title="横移驱动端试装", part_no=mount.assembly_no,
                       components=components)
    sheet = DrawingSpec(
        model=asm.name, sheet="A2", projection="first_angle", scale=mount.scale, sections="none",
        views=[dict(type=v) for v in ("front", "top", "left")]+[dict(type="iso", scale=mount.iso_scale or "sheet")],
        title_block=dict(designer="AI", revision=mount.revision), bom_table=True, balloons=True, balloon_view="top",
        notes=["仅核驱动端缩回位置，禁止据此投产或运行。", "导轨、紧固件及外部管线未装，接口与装拆另验。",
               f"相对原装缸尾变化 {row['rear_shift_mm']:+.3f} mm，现场余量待核。",
               "行程、承载、缓冲与停位另验。"])
    result = dict(candidate=mount.candidate, basis=mount.basis, assembly=asm.model_dump(mode="json"),
                  drawing=sheet.model_dump(mode="json"), files=names, end_taps=taps, register=neck,
                  seat_contact_mm2=area, shoulder_contact_mm2=shoulder_area, retracted_tip_mm=tip,
                  rear_mm=rear, rear_shift_mm=rear-mount.old_rear_mm, max_overlap_mm3=max(overlaps),
                  scope="static_retracted_interfaces_only", readback=None, production_release=False,
                  purchase_authorized=False, motion_authorized=False)
    if mount.readback:
        check = records["interference"]
        matched, digest = match_guide_trial(result, mount.readback, records["structure"], check)
        if check["count"]:
            raise ValueError("native interference reported on the retracted assembly")
        result["readback"] = dict(assembly_sha256=digest, instances=matched, interference_count=0)
    return result
