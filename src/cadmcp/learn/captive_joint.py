"""Static trial of a recessed flange trapping a headed insert against a backing plate."""
import base64
import gzip
from hashlib import sha256
import math

from ..jaw_contact import _patch
from ..traverse_trial import _walls
from .joint_bores import _joint_shells
from .locator_walls import _items
from .step_pair import _bounds, _common, _mounted, _require_solid, _volume_center

EPS = 1e-5


def _body(data):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeSolid

    shell, sheets, solid = _joint_shells(data, max_sheets=64)
    candidate = _require_solid(BRepBuilderAPI_MakeSolid(shell).Solid())
    _volume_center(candidate)
    return candidate, sheets, dict(sha256=sha256(data).hexdigest(), solid_input=solid,
                                   excluded_open_sheets=len(sheets))


def _frame(direction, center, length, z, upward):
    axis = "XYZ".index(direction[1])
    sign = (1 if upward else -1) * (1 if direction[0] == "+" else -1)
    u, v = [i for i in range(3) if i != axis]
    matrix = []
    for i, scale, offset in [(u, 1, center[0]), (v, sign*(-1 if axis == 1 else 1), center[1]),
                             (axis, sign, length)]:
        matrix.append([*(scale if i == j else 0 for j in range(3)), -scale*offset])
    matrix[2][3] += z
    return matrix


def _through_walls(board, axis):
    lo, hi = _bounds(board)
    walls = [w for w in _walls(board, axis) if abs(w[3]-lo[axis]) < EPS and abs(w[4]-hi[axis]) < EPS]
    if len(walls) > 256:
        raise ValueError("excessive backing pattern")
    return walls


def _hole_evidence(group, sheets, axis):
    notes = [w for s in sheets for inner in (True, False) for w in _walls(s, axis, inner=inner)]
    return [dict(center_mm=w[:2], diameter_mm=w[2], sheet_diameters_mm=[
        n[2] for n in notes if math.dist(n[:2], w[:2]) < EPS and min(n[4], w[4])-max(n[3], w[3]) > EPS])
        for w in group]


def mounting_patterns(data, direction, center):
    """Enumerate complete rectangular groups at the specified product datum, without a pitch."""
    board, sheets, info = _body(data)
    axis = "XYZ".index(direction[1])
    walls = _through_walls(board, axis)
    patterns = []
    for x, y, d, *_ in walls:
        if x >= center[0]-EPS or y >= center[1]-EPS:
            continue
        group = []
        for u in (x, 2*center[0]-x):
            for v in (y, 2*center[1]-y):
                targets = [w for w in walls if math.dist(w[:3], (u, v, d)) < EPS]
                if len(targets) == 1:
                    group.append(targets[0])
        if len(group) == 4:
            patterns.append(dict(pitch_mm=[2*(center[0]-x), 2*(center[1]-y)],
                                 holes=_hole_evidence(group, sheets, axis)))
    return dict(info, center_mm=center, patterns=patterns)


def _backing(data, direction, p, center_mm=None):
    board, sheets, info = _body(data)
    axis = "XYZ".index(direction[1])
    lo, hi = _bounds(board)
    corner = lo[axis] if direction[0] == "+" else hi[axis]
    walls = _through_walls(board, axis)
    candidates = []
    for x, y, d, *_ in walls:
        if center_mm is not None and math.dist((x+p["PitchX"]/2, y+p["PitchY"]/2), center_mm) > EPS:
            continue
        group = []
        for dx in (0, p["PitchX"]):
            for dy in (0, p["PitchY"]):
                matches = [w for w in walls if math.dist(w[:3], (x+dx, y+dy, d)) < EPS]
                if len(matches) == 1:
                    group.append(matches[0])
        if len(group) == 4:
            candidates.append(group)
    if len(candidates) != 1:
        raise ValueError("require one unambiguous through-hole pattern on the backing plate")
    group, = candidates
    info["holes"] = _hole_evidence(group, sheets, axis)
    center = [sum(w[i] for w in group)/4 for i in (0, 1)]
    frame = _frame(direction, center, corner, p["Height"], True)
    return _mounted(board, frame), dict(info, frame_mm=frame, thickness_mm=round(hi[axis]-lo[axis], 6))


def _planes(body, sign):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    for face in _items(body, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_Plane:
            plane = surface.Plane()
            normal = -sign if face.Orientation() == TopAbs_REVERSED else sign
            if math.dist(plane.Axis().Direction().Coord(), (0, 0, normal)) < 1e-9:
                yield plane.Location().Z(), face


def _contact(lower, upper, level):
    return _patch([f for z, f in _planes(lower, 1) if abs(z-level) < EPS],
                  [f for z, f in _planes(upper, -1) if abs(z-level) < EPS])["area_mm2"]


def _insert(data, direction, p):
    body, _, info = _body(data)
    axis = "XYZ".index(direction[1])
    outer = _walls(body, axis, inner=False)
    if p is None:
        largest = max((w[2] for w in outer), default=0.)
        heads = [w for w in outer if abs(w[2]-largest) < EPS]
    else:
        heads = [w for w in outer if w[2] > p["Bore"]+2*p["EdgeC"]]
    if len(heads) != 1:
        raise ValueError("require one complete cylindrical head larger than the shoulder opening")
    head, = heads
    start = _bounds(body)[int(direction[0] == "-")][axis]
    level = p["Height"] if p else 0.
    frame = _frame(direction, head[:2], start, level, False)
    pin = _mounted(body, frame)
    # A chamfer can extend the head beyond the end of its full diameter.
    stops = [z for z, face in _planes(pin, -1) if p is None or
             max(abs(s[i]) for s in _bounds(face) for i in (0, 1)) > p["Bore"]/2+EPS]
    if p is None and stops:
        stops = [max(stops)]
    if not stops or _bounds(pin)[0][2] >= min(0., min(stops))-EPS:
        raise ValueError("no retaining face or stem through the flange")
    thickness = level-min(stops)
    if thickness <= 0:
        raise ValueError("invalid insert shoulder")
    return pin, dict(info, frame_mm=frame, head_diameter_mm=head[2], head_thickness_mm=thickness,
                     overall_length_mm=level-_bounds(pin)[0][2])


def _shift(body, x, y, drop):
    return _mounted(body, [[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, -drop]])


def insert_envelope(data, direction, p=None):
    """Measure the retaining annulus and prove the entire stem fits its circular envelope."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_SOLID
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from ..jaw_pickup import _face_area

    pin, info = _insert(data, direction, p)
    top = p["Height"] if p else 0.
    level = top-info["head_thickness_mm"]
    shoulders = [f for z, f in _planes(pin, -1) if abs(z-level) < EPS]
    radii = set()
    for face in shoulders:
        for edge in _items(face, TopAbs_EDGE, "Edge"):
            curve = BRepAdaptor_Curve(edge)
            if curve.GetType() != GeomAbs_Circle or math.hypot(*curve.Circle().Location().Coord()[:2]) > EPS:
                raise ValueError("require a concentric circular retaining annulus")
            radii.add(round(curve.Circle().Radius(), 8))
    if len(radii) != 2:
        raise ValueError("require two distinct rims at the retaining shoulder")
    stem, stop = sorted(radii)
    if not math.isclose(sum(_face_area(f) for f in shoulders), math.pi*(stop**2-stem**2),
                        rel_tol=1e-8, abs_tol=1e-7):
        raise ValueError("incomplete retaining annulus")
    # Reject lobes or another collar even when flats interrupt the cylindrical stem wall.
    remainder = pin
    for start, end, radius in ((level, top+1, info["head_diameter_mm"]/2),
                               (_bounds(pin)[0][2]-1, level, stem)):
        axis = gp_Ax2(gp_Pnt(0, 0, start), gp_Dir(0, 0, 1))
        op = BRepAlgoAPI_Cut(remainder, BRepPrimAPI_MakeCylinder(axis, radius, end-start).Shape())
        if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
            raise ValueError("could not verify insert envelope")
        remainder = op.Shape()
    if any(True for _ in _items(remainder, TopAbs_SOLID, "Solid")):
        raise ValueError("insert projects outside assumed head or stem envelope")
    return dict(info, stem_diameter_mm=2*stem, stop_diameter_mm=2*stop)


def opening_sweep(joint, measured, tight_model):
    """Enclose parallel translations in every azimuth, including simultaneous axial motion."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from .stepped_flange import replay

    flange = replay(tight_model)
    b = joint.fit
    radius = joint.radial_demand_mm + b.radial_reserve_mm + b.eccentricity_mm
    reach = (measured["head_thickness_mm"] + b.head_thickness_pm_mm + b.closure_pm_mm
             + joint.axial_demand_mm + b.axial_reserve_mm)
    gauges = {}
    for name, start in (("head", tight_model.thickness-reach), ("stem", 0.)):
        r = (measured[name+"_diameter_mm"] + b.insert_diameter_pm_mm)/2 + radius
        axis = gp_Ax2(gp_Pnt(0, 0, start), gp_Dir(0, 0, 1))
        sweep = BRepPrimAPI_MakeCylinder(axis, r, tight_model.thickness-start).Shape()
        gauges[name] = dict(diameter_mm=2*r, reach_mm=tight_model.thickness-start,
                            overlap_mm3=_common(flange, sweep))
    return dict(scope="flange_only_parallel_translation", gauges=gauges,
                clear=all(v["overlap_mm3"] == 0 for v in gauges.values()))


def check_joint(q, plate, insert, flange, p, export_step=False, *, center_mm=None):
    from .bench_export import _roundtrip

    board, base = _backing(plate, q.plate_inward, p, center_mm)
    pin, cap = _insert(insert, q.head_to_stem, p)
    z = p["Height"]
    travel = p["SocketDepth"]-cap["head_thickness_mm"]
    radial = (p["Socket"]-cap["head_diameter_mm"])/2
    issues = []
    result = dict(plate=base, insert=cap, axial_play_mm=travel, head_radial_gap_mm=radial,
                  axial_margin_mm=travel-q.axial_demand_mm, radial_margin_mm=radial-q.radial_demand_mm,
                  issues=issues, thread_confirmed=False, production_release=False,
                  motion_authorized=False, scope="sampled_static_poses")
    if travel < 0 or radial < 0:
        issues.append("head_does_not_fit")
        return result
    if travel+EPS < q.axial_demand_mm:
        issues.append("insufficient_axial_play")
    if radial+EPS < q.radial_demand_mm:
        issues.append("insufficient_head_clearance")
    lower = _shift(pin, 0., 0., travel)
    contacts = result["contact_mm2"] = dict(
        flange_plate=_contact(flange, board, z), insert_plate=_contact(pin, board, z),
        insert_shoulder=_contact(flange, lower, z-p["SocketDepth"]))
    if min(contacts.values()) <= EPS:
        issues.append("missing_end_contact")
    if center_mm is not None:
        from ..jaw_pickup import _face_area

        # A matching bolt pattern may surround a cutout or sit on a narrow ledge.
        for name, shape in (("flange_plate", flange), ("insert_plate", pin)):
            full = sum(_face_area(f) for level, f in _planes(shape, 1) if abs(level-z) < EPS)
            result.setdefault("required_contact_mm2", {})[name] = full
            if not math.isclose(contacts[name], full, rel_tol=1e-8, abs_tol=1e-6):
                issues.append("partial_support_"+name)
    result["plate_flange_overlap_mm3"] = _common(board, flange)
    poses = result["poses"] = []
    r = q.radial_demand_mm
    for drop in sorted({0., travel/2, travel}):
        for x, y in dict.fromkeys([(0., 0.), (r, 0.), (-r, 0.), (0., r), (0., -r)]):
            placed = _shift(pin, x, y, drop)
            poses.append(dict(offset_mm=[x, y, -drop], flange_mm3=_common(placed, flange),
                              plate_mm3=_common(placed, board)))
    if result["plate_flange_overlap_mm3"] or any(v["flange_mm3"] or v["plate_mm3"] for v in poses):
        issues.append("sampled_interference")
    # Deliberate geometric overtravel only. Never issue a motion command.
    if not issues:
        probe = .01
        result["beyond_limit"] = dict(
            extra_mm=probe, shoulder_overlap_mm3=_common(_shift(pin, 0., 0., travel+probe), flange),
            radial_overlap_mm3=_common(_shift(pin, radial+probe, 0., travel/2), flange))
        if not all(result["beyond_limit"].values()):
            issues.append("unconfirmed_stop")
    if export_step and not issues:
        bodies = dict(Plate=board, Flange=flange, Insert=_shift(pin, 0., 0., travel/2))
        reopened, raw = _roundtrip(bodies)
        if any(_common(reopened[a], reopened[b]) for a, b in (
                ("Plate", "Flange"), ("Plate", "Insert"), ("Flange", "Insert"))):
            raise ValueError("interference on joint STEP readback")
        result["diagnostic"] = dict(sha256=sha256(raw).hexdigest(), solids=len(reopened),
                                    step_gzip_base64=base64.b64encode(gzip.compress(raw, mtime=0)).decode())
    return result
