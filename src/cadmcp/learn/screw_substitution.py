"""Trial replacement on the measured bearing planes of a saved assembly."""
import math

from pydantic import Field, model_validator

from ..drawing_delivery import Digest, Label
from ..guide_screw_check import RouteExport
from ..ir.common import Strict
from ..screw_geometry import ScrewGeometry, measure_screw
from ..screw_rims import Arc, reconstruct_faces
from ..stepped_joint import _dot
from .step_pair import _bounds, _common, _cross, _mounted
from .step_scene import EPS, _StepSources, _enclosing_box, _near


class ScrewSubstitution(Strict):
    basis: Label
    structure: str = Field(min_length=1, max_length=2048)
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    exports: list[RouteExport] = Field(min_length=2, max_length=64)
    screws: list[Label] = Field(min_length=1, max_length=16)
    receiver: Label
    clamped: Label
    candidate: RouteExport
    candidate_profile: ScrewGeometry | None = None

    @model_validator(mode="after")
    def distinct(self):
        if len(set(self.screws + [self.receiver, self.clamped])) != len(self.screws)+2:
            raise ValueError("expected distinct occurrences")
        if len({(e.native, e.configuration) for e in self.exports}) != len(self.exports):
            raise ValueError("duplicate export")
        profile = self.candidate_profile
        if profile and (profile.sha256.lower() != self.candidate.native_sha256
                        or profile.configuration != self.candidate.configuration):
            raise ValueError("measured candidate file or configuration differs")
        identities = {}
        for e in [*self.exports, self.candidate]:
            if identities.setdefault((e.native_sha256, e.configuration), e.sha256) != e.sha256:
                raise ValueError("conflicting STEP records for one native configuration")
        return self


def _area(shape):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(shape, props)
    area = props.Mass()
    if not math.isfinite(area) or area < 0:
        raise ValueError("invalid surface area")
    return area


def _step_faces(shape):
    """Read all nondegenerate circular edges, independent of the native face partition."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Plane, GeomAbs_Torus
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
    from .locator_walls import _items

    kinds = {GeomAbs_Plane: "plane", GeomAbs_Cylinder: "cylinder", GeomAbs_Torus: "torus", GeomAbs_Cone: "cone"}
    patches = []
    for face in _items(shape, TopAbs_FACE, "Face"):
        arcs = []
        for edge in _items(face, TopAbs_EDGE, "Edge"):
            if BRep_Tool.Degenerated_s(edge):
                continue
            curve = BRepAdaptor_Curve(edge)
            if curve.GetType() != GeomAbs_Circle:
                continue
            circle = curve.Circle()
            start, end = curve.FirstParameter(), curve.LastParameter()
            points = tuple(curve.Value(u).Coord() for u in (start, (start+end)/2, end))
            arcs.append(Arc(circle.Location().Coord(), circle.Axis().Direction().Coord(), circle.Radius(),
                            (end-start)*circle.Radius(), points))
        if arcs:
            patches.append((kinds.get(BRepAdaptor_Surface(face).GetType()), _area(face), arcs))
    return reconstruct_faces(patches)


def _compare_profiles(native, exported):
    """Order by topology from head to tip. Compare in the unchanged local frame."""
    a, b = measure_screw(native), measure_screw(exported)
    for i, j in zip(a["face_order"], b["face_order"], strict=True):
        u, v = native.faces[i], exported.faces[j]
        if (u.kind != v.kind or not math.isclose(u.mm2, v.mm2, rel_tol=1e-6, abs_tol=1e-7)
                or len(u.rims) != len(v.rims)
                or any(sum(math.dist(rim, other) <= 1e-6 for other in v.rims) != 1 for rim in u.rims)):
            raise ValueError("candidate native and STEP circular profiles differ")
    return dict(status="matched", surfaces=len(a["face_order"]), dimensions=a)


def _datum(solid):
    """A full planar annulus with two concentric rims. The outward normal points to the tip."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED
    from .locator_walls import _items

    options = []
    for face in _items(solid, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        curves = [BRepAdaptor_Curve(e) for e in _items(face, TopAbs_EDGE, "Edge")]
        if not curves or any(c.GetType() != GeomAbs_Circle for c in curves):
            continue
        center = curves[0].Circle().Location().Coord()
        if any(math.dist(center, c.Circle().Location().Coord()) > EPS for c in curves):
            continue
        small, large = min(c.Circle().Radius() for c in curves), max(c.Circle().Radius() for c in curves)
        if small <= EPS or large-small <= EPS or abs(_area(face)-math.pi*(large**2-small**2)) > EPS:
            continue
        if any(min(abs(c.Circle().Radius()-r) for r in (small, large)) > EPS for c in curves):
            continue
        if any(abs(sum(c.LastParameter()-c.FirstParameter() for c in curves
                       if abs(c.Circle().Radius()-r) < EPS)-math.tau) > EPS for r in (small, large)):
            continue
        normal = surface.Plane().Axis().Direction().Coord()
        if face.Orientation() == TopAbs_REVERSED:
            normal = tuple(-v for v in normal)
        ref = min(range(3), key=lambda k: abs(normal[k]))
        direction = [float(i == ref)-normal[ref]*normal[i] for i in range(3)]
        x = [v/math.hypot(*direction) for v in direction]
        frame = [[*a, -_dot(a, center)] for a in (x, _cross(normal, x), normal)]
        options.append((frame, small, large, face))
    if len(options) != 1:
        raise ValueError("expected one complete annular bearing face")
    return options[0]


def _bands(shape, internal):
    """Join split coaxial cylindrical patches only for a complete, unbroken wall."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from .locator_walls import _items

    groups = {}
    for face in _items(shape, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != GeomAbs_Cylinder or (face.Orientation() == TopAbs_REVERSED) != internal:
            continue
        cyl = surf.Cylinder()
        if (math.hypot(*cyl.Location().Coord()[:2]) > EPS
                or math.hypot(*cyl.Axis().Direction().Coord()[:2]) > 1e-8):
            continue
        low, high = _bounds(face)
        key = tuple(round(t, 6) for t in (cyl.Radius(), low[2], high[2]))
        groups[key] = groups.get(key, 0.) + _area(face)
    complete = sorted((a, b, r) for (r, a, b), area in groups.items()
                      if abs(area-math.tau*r*(b-a)) <= EPS and b-a > EPS)
    # A second cut can leave a seam at the old depth. Both sides must
    # independently cover the full circumference before joining the intervals.
    joined = []
    for a, b, r in complete:
        if joined and joined[-1][1:] == (a, r):
            joined[-1] = (joined[-1][0], b, r)
        else:
            joined.append((a, b, r))
    return joined


def _measure(shape):
    frame, inner, outer, face = _datum(shape)
    local = _mounted(shape, frame)
    lo, hi = _bounds(local)
    bands = _bands(local, False)
    if len(bands) != 2:
        raise ValueError("expected cylindrical head and shank")
    (start, shoulder, head), (root, end, rod) = bands
    if (abs(head-outer) > EPS or abs(shoulder) > EPS or root < -EPS or rod > inner+EPS
            or max(abs(abs(v)-outer) for v in (*lo[:2], *hi[:2])) > EPS
            or not (lo[2] <= start+EPS < 0 and end <= hi[2]+EPS)):
        raise ValueError("inconsistent screw axis or bearing plane")
    return frame, face, dict(head_diameter_mm=2*head, head_height_mm=-lo[2], root_mm=2*inner,
                             shank_mm=2*rod, length_mm=hi[2], straight_mm=[root, end])


def _align(source, target):
    """Compose inverse(target) with source, both world-to-seat rigid transforms."""
    return [[sum(target[k][i]*(source[k][j]-(target[k][3] if j == 3 else 0.)) for k in range(3))
             for j in range(4)] for i in range(3)]


def _contact(plane, clamp):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.TopAbs import TopAbs_FACE
    from .locator_walls import _items

    total = 0.
    box = _enclosing_box(plane)
    for face in _items(clamp, TopAbs_FACE, "Face"):
        if not _near(box, _enclosing_box(face)):
            continue
        op = BRepAlgoAPI_Common(plane, face)
        if not op.IsDone() or op.Shape().IsNull():
            raise ValueError("failed bearing contact measurement")
        total += _area(op.Shape())
    return total


def _seat_margins(bands, screw, grip):
    """Only claim a direct seat when the straight passage covers the entire grip."""
    through = [(a, b, r) for a, b, r in bands if abs(a) <= EPS and abs(b-grip) <= EPS]
    recess = [(a, b, r) for a, b, r in bands if a < -EPS and abs(b) <= EPS]
    if len(through) != 1 or len(bands) != 1+len(recess) or len(recess) > 1:
        return None
    radius = through[0][2]
    result = dict(passage_mm=2*radius, root_radial_mm=radius-screw["root_mm"]/2,
                  shank_radial_mm=radius-screw["shank_mm"]/2)
    if recess:
        start, _, head_radius = recess[0]
        if head_radius <= radius:
            return None
        result.update(counterbore_mm=2*head_radius, counterbore_depth_mm=-start,
                      head_radial_mm=head_radius-screw["head_diameter_mm"]/2,
                      head_recess_mm=-start-screw["head_height_mm"])
    return result


def _trial(targets, context, study):
    # Measure all substitutions in the same pose, including mutual collisions.
    obstacles = {**context, **targets}
    boxes = {name: _enclosing_box(shape) for name, shape in obstacles.items()}
    rows = []
    for name, solid in targets.items():
        frame, face, screw = _measure(solid)
        walls = _bands(_mounted(context[study.receiver], frame), True)
        if len(walls) != 1 or walls[0][0] < -EPS:
            raise ValueError("expected one straight coaxial receiving bore ahead of bearing plane")
        entry, end, radius = walls[0]
        hits = {}
        for other, part in obstacles.items():
            if other != name and _near(boxes[name], boxes[other]):
                volume = _common(solid, part)
                if volume > 0:
                    hits[other] = volume
        area = _contact(face, context[study.clamped])
        seat = _seat_margins(_bands(_mounted(context[study.clamped], frame), True), screw, entry)
        issues = []
        length = screw["length_mm"]
        if area <= EPS:
            issues.append("no_bearing_contact")
        if length <= entry+EPS:
            issues.append("no_insertion")
        if length >= end-EPS:
            issues.append("reaches_or_exceeds_straight_wall")
        if abs(screw["shank_mm"]-2*radius) > EPS:
            issues.append("diameter_difference")
        if hits:
            issues.append("solid_overlap")
        rows.append(dict(screw=name, dimensions=screw, contact_mm2=area, bore_mm=2*radius,
                         nominal_seat_margins=seat,
                         grip_mm=entry, straight_wall_mm=end-entry, insertion_mm=max(0., length-entry),
                         shortfall_mm=max(0., entry-length),
                         straight_reserve_mm=end-length, overlaps_mm3=hits, issues=issues))
    return rows


def compare_replacement(study, parts, paths, candidate_path, *, rework=None):
    if not {study.receiver, study.clamped} <= parts.keys():
        raise ValueError("missing receiver or clamped occurrence")
    source = _StepSources()
    context, original, placed, poses = {}, {}, {}, {}
    candidate = source[candidate_path]
    comparison = None
    if study.candidate_profile:
        exported = ScrewGeometry(sha256=study.candidate.sha256, configuration=study.candidate.configuration,
                                 faces=_step_faces(candidate))
        comparison = _compare_profiles(study.candidate_profile, exported)
    frame, _, _ = _measure(candidate)
    for name, (native, config, pose) in parts.items():
        body = _mounted(source[paths[native, config]], pose[:3], copy=False)
        if name not in study.screws:
            context[name] = body
            continue
        original[name] = body
        poses[name] = _align(frame, _datum(body)[0])
        placed[name] = _mounted(candidate, poses[name])
    report = dict(status="hold", basis=study.basis, assembly_sha256=study.assembly_sha256,
                structure_sha256=study.structure_sha256, export_binding_verified=False,
                candidate_profile_comparison=comparison,
                configuration=study.configuration, candidate=study.candidate.model_dump(),
                receiver=study.receiver, clamped=study.clamped, candidate_matrices_mm=poses,
                baseline=_trial(original, context, study), replacement=_trial(placed, context, study),
                thread_fit_verified=False, purchase_authorized=False, production_release=False)
    if rework is not None:
        from .seat_rework import plan_seat
        report["rework"] = plan_seat(study, parts, context, placed, poses, report, rework)
    return report
