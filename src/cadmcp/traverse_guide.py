"""Propose a cropped, single-row rail against the actual traverse plate layout."""
import math

from pydantic import Field, model_validator

from .blind_screw import blind_screw
from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.guide_travel import GuideReadback
from .learn.step_pair import _bounds, _volume
from .traverse_options import Code
from .traverse_trial import EPS, _walls


class TraverseGuide(Strict):
    candidate: Code
    basis: Label
    trial_no: Label
    stock: RouteExport
    block: RouteExport
    rail: RouteExport | None = None
    screw_lengths_mm: list[float] = Field(min_length=1, max_length=16)
    min_projection_mm: float = Field(gt=0)
    min_thread_margin_mm: float = Field(ge=0)
    min_end_web_mm: float = Field(gt=0)
    clearance_mm: float = Field(gt=0, description="滑块对板、座、保持缩回的缸模型要求的净距，仅几何检查")
    readback: GuideReadback | None = None

    @model_validator(mode="after")
    def check_inputs(self):
        if self.readback and not self.rail:
            raise ValueError("assembly readback requires the saved rail")
        if (not all(0 < v <= 1e5 for v in self.screw_lengths_mm)
                or len(set(self.screw_lengths_mm)) != len(self.screw_lengths_mm)):
            raise ValueError("require distinct positive screw lengths")
        return self


def rail_bores(shape, center_x=0.):
    """Only paired complete clearance and counterbore walls with a common shoulder."""
    lo, hi = _bounds(shape)
    walls = _walls(shape, 1)
    matches = []
    for x, z, d, a, shoulder in walls:
        for cx, cz, head, y, b in walls:
            if d >= head or math.dist((x, z, shoulder, hi[1]), (cx, cz, y, b)) > EPS:
                continue
            matches.append(dict(x=x, z=z, bore_mm=d, recess_mm=head, wall_mm=shoulder-a,
                                grip_mm=shoulder-lo[1], recess_depth_mm=b-shoulder))
    if (len(walls) != 2*len(matches) or not 2 <= len(matches) <= 128
            or any(abs(q["x"]-center_x) > EPS for q in matches)
            or len({q["z"] for q in matches}) != len(matches)):
        raise ValueError("require a centred row of distinct complete counterbores")
    return sorted(matches, key=lambda q: q["z"])


def cut_solid(stock, keep):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.gp import gp_Pnt

    from .jaw_fit import _each
    from .learn.step_pair import _require_solid

    lo, hi = _bounds(stock)
    a, b = keep
    box = BRepPrimAPI_MakeBox(gp_Pnt(lo[0]-1, lo[1]-1, a), gp_Pnt(hi[0]+1, hi[1]+1, b)).Shape()
    op = BRepAlgoAPI_Common(stock, box)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("cannot isolate proposed rail")
    solid, = _each(op.Shape(), TopAbs_SOLID)
    return _require_solid(solid)


def crop_plan(request, comparison, guide, stock):
    row = comparison["candidates"].get(guide.candidate)
    if not row or not row["feasible"] or "trial" not in row:
        raise ValueError("require a feasible replacement plate")
    trial = row["trial"]
    lo, hi = _bounds(stock)
    track = trial["after"]["request"]["rail_mm"]
    targets = [v-track[0] for v in trial["hole_centers_mm"]]
    length = track[1]-track[0]
    center_x = (lo[0]+hi[0])/2 if row.get("rail_change") else 0.
    holes = rail_bores(stock, center_x)
    possible = []
    for first in holes:
        a = first["z"]-targets[0]
        b = a+length
        if a < lo[2]-EPS or b > hi[2]+EPS:
            continue
        subset = [h for h in holes if a < h["z"] < b]
        if len(subset) != len(targets) or any(abs(h["z"]-a-t) > EPS for h, t in zip(subset, targets)):
            continue
        # Excluded holes also matter. A discarded counterbore can notch the finished end.
        web = min(abs(h["z"]-end)-h["recess_mm"]/2 for h in holes for end in (a, b))
        if web < guide.min_end_web_mm:
            continue
        possible.append((a, b, web))
    if not possible:
        raise ValueError("stock row cannot meet the complete layout and end webs")
    a, b, web = min(possible, key=lambda k: (abs((k[0]-lo[2])-(hi[2]-k[1])), k[0]))
    if length >= hi[2]-lo[2]-EPS:
        raise ValueError("expected a shorter rail than the registered stock")
    kept = cut_solid(stock, (a, b))
    measured = rail_bores(kept, center_x)
    if len(measured) != len(targets) or any(abs(h["z"]-a-t) > EPS for h, t in zip(measured, targets)):
        raise ValueError("cut rail lost a mounting hole")
    part = resolve_part(PartSpec(**trial["blank"]["part"]))
    tap, = [h for h in part.holes if h.name == request.blank.rail_feature]
    if (not tap.thread_depth or any(abs(i.xyz[1]) > EPS for i in tap.instances)
            or any(h["bore_mm"] <= tap.nominal for h in measured)):
        raise ValueError("require a centred tapped row with shank clearance")
    for hole in measured:
        hole["axis_mm"] = track[0]+hole["z"]-a
        hole["screws"] = [dict(length_mm=length_mm, **blind_screw(dict(
            length_mm=length_mm, grip_mm=hole["grip_mm"], thread_depth_mm=tap.thread_depth,
            pilot_depth_mm=tap.depth, min_projection_mm=guide.min_projection_mm,
            min_thread_margin_mm=guide.min_thread_margin_mm))) for length_mm in guide.screw_lengths_mm]
    plan = dict(source_sha256=guide.stock.native_sha256, configuration=guide.stock.configuration,
                box_mm=[*lo, *hi], keep_mm=[a, b], trim_mm=[max(0., a-lo[2]), max(0., hi[2]-b)],
                alternatives=len(possible), min_web_mm=web, volume_mm3=_volume(kept),
                holes=measured, plate_top_mm=part.bbox.zmax, major_mm=tap.nominal,
                production_release=False, purchase_authorized=False, motion_authorized=False)
    return plan, kept


def _rail_faces(solid):
    """Recognize only bounded planes and circular cylinders with line/arc trims."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Cylinder, GeomAbs_Line, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE
    from OCP.TopoDS import TopoDS

    from .jaw_fit import _each

    for item in _each(solid, TopAbs_FACE):
        face = TopoDS.Face(item)
        surf = BRepAdaptor_Surface(face)
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(face, props)
        center = props.CentreOfMass().Coord()
        sign = -1 if face.Orientation() == TopAbs_REVERSED else 1
        if surf.GetType() == GeomAbs_Plane:
            plane = surf.Plane()
            side = sign if plane.Direct() else -sign
            surface = ("plane", *(side*v for v in plane.Axis().Direction().Coord()))
        elif surf.GetType() == GeomAbs_Cylinder:
            cylinder = surf.Cylinder()
            axis = cylinder.Axis().Direction().Coord()
            axis_sign = 1 if axis[max(range(3), key=lambda i: abs(axis[i]))] > 0 else -1
            loc = cylinder.Location().Coord()
            shift = sum(a*b for a, b in zip(loc, axis))
            surface = ("cylinder", sign if cylinder.Direct() else -sign, cylinder.Radius(),
                       *(axis_sign*v for v in axis), *(a-shift*b for a, b in zip(loc, axis)))
        else:
            raise ValueError("unsupported rail surface")
        loops = []
        for wire in _each(face, TopAbs_WIRE):
            edges = []
            for edge in _each(wire, TopAbs_EDGE):
                curve = BRepAdaptor_Curve(TopoDS.Edge(edge))
                if curve.GetType() not in (GeomAbs_Line, GeomAbs_Circle):
                    raise ValueError("unsupported rail edge")
                a, b = curve.FirstParameter(), curve.LastParameter()
                points = [curve.Value(a+(b-a)*t).Coord() for t in (0., .25, .5, .75, 1.)]
                if edge.Orientation() == TopAbs_REVERSED:
                    points.reverse()
                edges.append((curve.GetType(), points))
            if not edges:
                raise ValueError("empty rail boundary")
            loops.append(edges)
        if not loops or props.Mass() <= 0:
            raise ValueError("empty rail surface")
        yield surface, center, props.Mass(), loops


def _paired(left, right, same):
    if len(left) != len(right):
        return False
    remaining = list(right)
    for a in left:
        for i, b in enumerate(remaining):
            if same(a, b):
                remaining.pop(i)
                break
        else:
            return False
    return True


def verify_rail(expected, actual):
    """Coincident rolling profiles can yield an empty Boolean common even on self-comparison."""
    def same_edge(a, b):
        return a[0] == b[0] and all(math.dist(p, q) <= EPS for p, q in zip(a[1], b[1]))

    def same_face(a, b):
        return (a[0][0] == b[0][0] and math.dist(a[0][1:], b[0][1:]) <= 1e-7
                and math.dist(a[1], b[1]) <= EPS and math.isclose(a[2], b[2], rel_tol=1e-8, abs_tol=EPS)
                and _paired(a[3], b[3], lambda l, r: _paired(l, r, same_edge)))

    faces = list(_rail_faces(expected))
    error = abs(_volume(expected)-_volume(actual))
    if not faces or error > .001 or not _paired(faces, list(_rail_faces(actual)), same_face):
        raise ValueError("rail surfaces, oriented trims or volume changed")
    return dict(faces=len(faces), volume_difference_mm3=error)


def _guide_capture(plan, capture, records, overlap, continuous):
    from .learn.guide_travel import match_guide_trial

    check = records["interference"]
    names, digest = match_guide_trial(plan, capture, records["structure"], check)
    expected = sorted([names["Rail"], names["Block"]])
    volumes, other = [], []
    for pair in check["interferences"]:
        volume = pair["volume_mm3"]
        if type(volume) not in (int, float) or not math.isfinite(volume) or volume <= 0:
            raise ValueError("invalid native interference volume")
        if sorted(pair["components"]) == expected:
            volumes.append(volume)
        else:
            other.append(pair)
    measured = math.fsum(volumes)
    agrees = ((measured > 0) == (overlap > 0) and (not continuous or overlap > 0)
              and math.isclose(measured, overlap, rel_tol=1e-5, abs_tol=1e-6))
    return dict(assembly_sha256=digest, instances=names, guide_mm3=measured,
                guide_consistent=agrees, other_interferences=other, count=check["count"])


def plan_guide(request, comparison, mount, mounted, guide, stock, rail, block, plate, seat, drive, records):
    """The assembly is at full retraction. The swept block check excludes all moving rod hardware."""
    from pathlib import Path

    from .ir import AssemblySpec
    from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, same_frame, translate
    from .jaw_contact import _patch
    from .jaw_pickup import _planes
    from .learn.guide_travel import check_guide_travel
    from .learn.step_pair import _common, _mounted
    from .learn.translation import _box_gap, check_translation

    if not mount.readback or guide.candidate != mount.candidate:
        raise ValueError("require a verified drive-end assembly of this same candidate")
    crop, expected = crop_plan(request, comparison, guide, stock)
    if rail is None:
        rail = expected
        checked = None
    else:
        checked = verify_rail(expected, rail)
    trial = comparison["candidates"][guide.candidate]["trial"]
    after = trial["after"]["request"]
    start, stop = trial["unrestrained_offsets_mm"]
    carriage = after["carriage_mm"]
    lo, hi = _bounds(block)
    if abs((hi[2]-lo[2])-(carriage[1]-carriage[0])) > EPS:
        raise ValueError("block length differs from declared carriage")
    # Retain common frames unless a new installed height and centred runner were declared.
    change = comparison["candidates"][guide.candidate].get("rail_change")
    dx = dy = rx = 0.
    if change:
        from .guide_substitution import _grid

        _grid(block)
        low, high = _bounds(rail)
        rx = (low[0]+high[0])/2
        dx = rx-(lo[0]+hi[0])/2
        dy = low[1]+change["installed_height_mm"]-hi[1]
    base = crop["keep_mm"][0] - after["rail_mm"][0]
    dz = base+carriage[0]-lo[2]
    reserve = max(request.min_guide_reserve_mm, request.budget.guide_reserve_mm+request.budget.guide_error_mm)
    aligned = _mounted(block, translate(dx, dy, 0.)[:3]) if change else block
    travel = check_guide_travel(aligned, rail, dz+start, dz+stop, reserve)
    if not travel["samples"]:
        raise ValueError("actual block lacks full stroke reserve")
    center = sum(trial["support_mm"])/2
    pose = [[0., 0., -1., center+base], [-1., 0., 0., rx],
            [0., 1., 0., crop["plate_top_mm"]-crop["box_mm"][1]], [0., 0., 0., 1.]]
    seated = _mounted(rail, pose[:3])
    turn = rotate_xyz(-90, 0, 0)[:3]
    level = crop["plate_top_mm"]
    patch = _patch(list(_planes(_mounted(plate, turn), 1, level)),
                   list(_planes(_mounted(seated, turn), -1, level)))
    if patch["area_mm2"] <= EPS or _common(plate, seated) > 1e-6:
        raise ValueError("rail must seat on the new plate")
    rows = list(mounted["assembly"]["components"])
    fixed = {"Plate": plate}
    for row in rows[1:]:
        p = row["place"]
        matrix = matmul(translate(*p["offset"]), rotate_xyz(*p["rotate"]))[:3]
        if row["id"] == "Seat":
            fixed["Seat"] = _mounted(seat, matrix)
        else:
            for i, s in enumerate(drive):
                fixed[f"Retracted{i}"] = _mounted(s, matrix)
    for name, body in fixed.items():
        if name != "Plate" and _box_gap(_bounds(body), _bounds(seated), [0]*3, [0]*3) < EPS:
            if _common(body, seated) > 1e-6:
                raise ValueError("stationary rail intersects "+name)
    block_pose = matmul(pose, translate(dx, dy, dz+stop))
    runner = _mounted(block, block_pose[:3])
    # The cylinder remains in the captured pose. A bound against that pose
    # is not a synchronized motion check with the extended rod.
    clearance = check_translation({"Block": runner}, fixed, [(0., 0., 0.), (stop-start, 0., 0.)],
                                  guide.clearance_mm, 256)
    overlap = travel["samples"][-1]["overlap_mm3"]
    result = dict(basis=guide.basis, candidate=guide.candidate, rail_plan=crop, saved_rail=checked,
                  seat_contact_mm2=patch["area_mm2"], relative_zero_mm=dz, full_offsets_mm=[start, stop],
                  travel=travel, block_against_retracted_group=clearance, retracted_overlap_mm3=overlap,
                  scope="diagnostic_only_retracted_drive", status="hold", production_release=False,
                  purchase_authorized=False, motion_authorized=False, readback=None)
    if change:
        result["alignment"] = dict(rail_center_mm=rx, block_xy_mm=[dx, dy], basis=change["basis"],
                                   installed_height_mm=change["installed_height_mm"])
    if not guide.rail:
        return result
    files = dict(mounted["files"])
    for key, ref, matrix in (("Rail", guide.rail, pose), ("Block", guide.block, block_pose)):
        name = Path(ref.native).name
        offset, angles = [r[3] for r in matrix[:3]], euler_xyz(matrix)
        if not same_frame(matmul(translate(*offset), rotate_xyz(*angles)), matrix, tol=1e-8):
            raise ValueError("cannot represent guide rotation")
        rows.append(dict(id=key, source="file:"+name, place=dict(mode="fixed", offset=offset, rotate=angles)))
        files[name] = dict(sha256=ref.native_sha256, configuration=ref.configuration)
    if len({n.casefold() for n in files}) != 5 or guide.stock.native_sha256 == guide.rail.native_sha256:
        raise ValueError("require distinct guide trial components and a cropped rail")
    assembly = AssemblySpec(name="GuideMountProbe", title="横移导向副干涉诊断", part_no=guide.trial_no, components=rows)
    result.update(assembly=assembly.model_dump(mode="json"), files=files)
    if guide.readback:
        result["readback"] = _guide_capture(result, guide.readback, records, overlap,
                                            travel.get("continuous_penetration", False))
    return result
