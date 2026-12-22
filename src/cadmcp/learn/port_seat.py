"""Check trimmed shoulder faces, including shoulders clipped by wrench flats."""
import math

from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import apply, invert_rigid, matmul, rotate_xyz, translate
from ..jaw_fit import _area
from ..jaw_pickup import _face_area
from .locator_walls import _items
from .step_access import _cylinder
from .step_change import _cut
from .step_pair import _bounds, _mounted, _overlap, _read

_EPS = 1e-6


def _frame(q):
    # In the measurement frame the port centre is the origin and +Y is outward.
    i = "XYZ".index(q.outward[1])
    sign = 1 if q.outward[0] == "+" else -1
    rows = [[0., 0., 0., 0.] for _ in range(3)]
    rows[0][(i-1) % 3], rows[1][i], rows[2][(i+1) % 3] = 1., sign, sign
    return matmul(rows+[[0., 0., 0., 1.]], translate(*[-x for x in q.center_mm]))


def _surfaces(solid, *, host, diameter):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane, GeomAbs_Cylinder, GeomAbs_Cone
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    walls, planes = [], []
    for face in _items(solid, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        reverse = face.Orientation() == TopAbs_REVERSED
        if surface.GetType() == GeomAbs_Plane:
            plane = surface.Plane()
            normal = plane.Axis().Direction().Y()*(-1 if reverse == plane.Direct() else 1)
            if normal*(1 if host else -1) >= 1-1e-12:
                planes.append((plane.Location().Y(), face))
        elif host and surface.GetType() == GeomAbs_Cone:
            # A tapered mouth is an axis reference only, never a thread fit.
            cone = surface.Cone()
            if (reverse == cone.Direct() and abs(cone.Axis().Direction().Y()) >= 1-1e-12
                    and math.hypot(cone.Location().X(), cone.Location().Z()) <= _EPS):
                low, high = _bounds(face)
                if low[1] < -_EPS and abs(high[1]) <= _EPS:
                    walls.append((low[1], high[1], None, face))
        elif surface.GetType() == GeomAbs_Cylinder:
            cyl = surface.Cylinder()
            if reverse != (host == cyl.Direct()) or abs(cyl.Axis().Direction().Y()) < 1-1e-12:
                continue
            if math.hypot(cyl.Location().X(), cyl.Location().Z()) > _EPS:
                continue
            if not host and abs(2*cyl.Radius()-diameter) > _EPS:
                continue
            low, high = _bounds(face)
            if low[1] < -_EPS:
                walls.append((low[1], high[1], 2*cyl.Radius(), face))
    if not walls:
        raise ValueError("no registered coaxial bore" if host else "no inserted nominal shank")
    return walls, planes


def _shoulder(walls, planes):
    from OCP.TopAbs import TopAbs_EDGE

    def edges(face):
        return _items(face, TopAbs_EDGE, "Edge")

    heights = set()
    faces = []
    for y, plane in planes:
        # A plane at the same height elsewhere on a tee is not its bearing face.
        if any(abs(y-hi) <= _EPS and any(a.IsSame(b) for a in edges(plane) for b in edges(cyl))
               for _, hi, _, cyl in walls):
            heights.add(y)
            faces.append(plane)
    if not heights or max(heights)-min(heights) > _EPS:
        raise ValueError("expected one shoulder level adjoining the nominal shank")
    return min(heights), faces


def _blocked_orientation(frame, fitting, tip, spec, data):
    """A fixed point remains inside the moving part if its inverse path misses every shell."""
    from itertools import product
    from OCP.BRep import BRep_Tool
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeVertex
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.TopAbs import TopAbs_IN, TopAbs_SHELL, TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX
    from OCP.gp import gp_Pnt
    from .translation import _gap

    moving = _mounted(fitting, rotate_xyz(0., spec.angle_deg, 0.)[:3])
    fixed = _mounted(_read(data), matmul(frame, spec.pose)[:3])
    parts = (moving, fixed)
    guard = _EPS+spec.error_mm+sum(max(BRep_Tool.MaxTolerance_s(s, k)
                                       for k in (TopAbs_VERTEX, TopAbs_EDGE, TopAbs_FACE)) for s in parts)
    report = dict(status="inconclusive", outward_angle_deg=spec.angle_deg, guard_mm=guard,
                  tested_depth_mm=[0., tip], samples=0)
    (lo, hi), (a, b) = map(_bounds, parts)
    ranges = [(max(lo[i]+(tip if i == 1 else 0.), a[i]), min(hi[i], b[i])) for i in range(3)]
    if any(y-x <= 2*guard for x, y in ranges):
        return report
    shells = [list(_items(s, TopAbs_SHELL, "Shell")) for s in parts]
    classifiers = [BRepClass3d_SolidClassifier(s) for s in parts]
    fractions = (.5, .25, .75, .125, .875, .375, .625)
    points = [[x+(y-x)*t for t in fractions] for x, y in ranges]
    for coords in product(*points):
        report["samples"] += 1
        point = gp_Pnt(*coords)
        end = gp_Pnt(coords[0], coords[1]-tip, coords[2])
        for i, probe in ((0, point), (0, end), (1, point)):
            classifiers[i].Perform(probe, 1e-7)
            if classifiers[i].State() != TopAbs_IN:
                break
        else:
            edge = BRepBuilderAPI_MakeEdge(point, end).Edge()
            vertex = BRepBuilderAPI_MakeVertex(point).Vertex()
            distances = [min(_gap(sample, shell) for shell in group)
                         for sample, group in zip((edge, vertex), shells)]
            if min(distances) > guard:
                report.update(status="blocked", point_mm=apply(invert_rigid(frame), coords),
                              inverse_segment_end_mm=apply(invert_rigid(frame), end.Coord()),
                              moving_shell_mm=distances[0], fixed_shell_mm=distances[1])
                break
    return report


def _registration(q, host_data, fitting_data):
    frame = _frame(q)
    host = _mounted(_read(host_data), matmul(frame, q.host_pose)[:3])
    fitting = _mounted(_read(fitting_data), matmul(frame, q.fitting_pose)[:3])
    bores, seats = _surfaces(host, host=True, diameter=q.nominal_diameter_mm)
    walls, planes = _surfaces(fitting, host=False, diameter=q.nominal_diameter_mm)
    gap, shoulders = _shoulder(walls, planes)
    seats = [face for y, face in seats if abs(y) <= _EPS]
    if not seats:
        raise ValueError("no outward seat plane at the registered port centre")
    tip = -_bounds(fitting)[0][1]
    if not any(min(hi, top, 0.)-max(lo, bottom) > _EPS for lo, hi, _, _ in bores
               for bottom, top, _, _ in walls if abs(top-gap) <= _EPS):
        raise ValueError("shank and bore intervals do not meet")
    from OCP.TopAbs import TopAbs_EDGE
    edges = [edge for face in seats for edge in _items(face, TopAbs_EDGE, "Edge")]
    rim = [diam for _, hi, diam, wall in bores if abs(hi) <= _EPS and any(
        edge.IsSame(other) for other in _items(wall, TopAbs_EDGE, "Edge") for edge in edges)]
    if not rim:
        raise ValueError("no coaxial port wall adjoining the registered face")
    return frame, host, fitting, seats, gap, shoulders, tip, None in rim


def port_contact(q, host_data, fitting_data, load):
    frame, host, fitting, seats, gap, shoulders, tip, conical_entry = _registration(q, host_data, fitting_data)
    area = math.fsum(_face_area(face) for face in shoulders)
    projected = math.fsum(_area(_mounted(f, translate(0., -gap, 0.)[:3]), seat)
                          for f in shoulders for seat in seats)
    if projected > area+_EPS:
        raise ValueError("inconsistent projected seat area")
    contact = 0. if abs(gap) > _EPS else math.fsum(_area(f, seat) for f in shoulders for seat in seats)
    if contact > area+_EPS:
        raise ValueError("inconsistent shoulder contact")
    volume, common = _overlap(host, fitting)
    outside = 0.
    if volume:
        cylinder = _cylinder((0., 0., 0.), (0., 1., 0.), q.nominal_diameter_mm/2+_EPS,
                             -tip-_EPS, _EPS)
        outside = _cut(common, cylinder)["volume_mm3"]
    issues = []
    if gap > _EPS:
        issues.append("shoulder_gap")
    elif gap < -_EPS:
        issues.append("shoulder_below_plane")
    elif area-contact > _EPS:
        issues.append("partial_support" if contact > _EPS else "missing_support")
    if outside:
        issues.append("overlap_outside_nominal")
    if volume:
        issues.append("verify_overlap")
    neighbors = {key: _blocked_orientation(frame, fitting, tip, spec, load(spec.part))
                 for key, spec in q.neighbors.items()}
    if any(item["status"] == "blocked" for item in neighbors.values()):
        issues.append("blocked_orientation")
    return dict(status="hold", basis=q.basis, input_sha256=spec_digest(q.model_dump(mode="json")),
                neighbors=neighbors, conical_entry=conical_entry,
                tip_depth_mm=tip, shoulder_gap_mm=gap, shoulder_mm2=area, projected_mm2=projected,
                actual_contact_mm2=contact, unsupported_mm2=max(0., area-contact),
                overlap_mm3=volume, outside_nominal_mm3=outside, issues=issues,
                thread_verified=False, seal_verified=False, motion_authorized=False, production_release=False)
