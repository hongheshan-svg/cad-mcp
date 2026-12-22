"""Check containment of a mounted STEP solid in a declared turned envelope."""
import hashlib
import math

from ..ir.assembly_resolve import matmul, rotate_xyz, translate
from .port_body import _turned
from .step_pair import _bounds, _mounted, _read, _require_solid, _volume


def _placed_source(source, data):
    digest = hashlib.sha256(data).hexdigest()
    if digest != source.expected_sha256:
        raise ValueError("STEP digest mismatch")
    matrix = matmul(translate(*source.offset_mm), rotate_xyz(*source.rotate_deg))
    solid = _require_solid(_mounted(_read(data), matrix[:3]))
    return solid, matrix, digest


def review_shaft_envelope(shaft, source, data, box=None):
    return _check_mounted(shaft, source, *_placed_source(source, data), box)


def _check_mounted(shaft, source, solid, matrix, digest, box):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    limits = _bounds(solid)
    stations = []
    x = shaft.x_start_mm
    for seg in shaft.segments:
        stations.extend([(x, seg.start_radius_mm), (x+seg.length_mm, seg.end_radius_mm)])
        x += seg.length_mm
    envelope = _require_solid(_turned([0, shaft.axis_y_mm, shaft.axis_z_mm], [1, 0, 0], stations))
    volume = _volume(solid)
    if volume <= 0 or _volume(envelope) <= 0:
        raise ValueError("degenerate solid")
    op = BRepAlgoAPI_Cut(solid, envelope)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("shaft envelope subtraction failed")
    outside = []
    it = TopExp_Explorer(op.Shape(), TopAbs_SOLID)
    while it.More():
        piece = it.Current()
        outside.append(dict(bounds_mm=_bounds(piece), volume_mm3=_volume(piece)))
        it.Next()
    issues = []
    if outside:
        issues.append("shaft_outside_profile")
    if box is not None and any(limits[0][i] < box[2*i]-1e-6 or limits[1][i] > box[2*i+1]+1e-6
                               for i in range(3)):
        issues.append("shaft_outside_neighbour_box")
    return dict(sha256=digest, basis=source.basis, origin=source.origin, obstacle=shaft.obstacle,
                transform=matrix, bounds_mm=limits, volume_mm3=volume, outside=outside,
                issues=issues, contained=not outside, production_release=False)



def _quarter_rim(surface, face):
    """Recover a sharp circular edge and its tangency for a convex quarter torus."""
    from OCP.TopAbs import TopAbs_FORWARD, TopAbs_REVERSED

    torus = surface.Torus()
    if face.Orientation() != (TopAbs_FORWARD if torus.Position().Direct() else TopAbs_REVERSED):
        return None
    direction = torus.Axis().Direction()
    x, y, z = torus.Location().Coord()
    if math.hypot(direction.Y(), direction.Z()) > 1e-9:
        return None
    lo, hi = surface.FirstVParameter(), surface.LastVParameter()
    if abs(hi-lo-math.pi/2) > 1e-8 or abs(math.sin(2*lo)) > 1e-8:
        return None
    size = torus.MinorRadius()
    delta = size*(math.cos(lo)+math.cos(hi))
    end = x+direction.X()*size*(math.sin(lo)+math.sin(hi))
    radius = torus.MajorRadius()+delta
    return (round(y, 6), round(z, 6), round(x, 6), round(end, 6),
            round(radius, 6), round(size, 6), delta > 0)


def _outer_faces(solid):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Torus
    from OCP.TopAbs import TopAbs_FACE, TopAbs_FORWARD, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    cast = getattr(TopoDS, "Face_s", None) or TopoDS.Face
    faces = TopExp_Explorer(solid, TopAbs_FACE)
    groups = {}
    while faces.More():
        face = cast(faces.Current())
        faces.Next()
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_Torus:
            rim = _quarter_rim(surface, face)
            if rim and rim[-1]:
                y, z, x, end, r, _, _ = rim
                groups.setdefault((y, z), set()).add((min(x, end), max(x, end), r, r))
            continue
        if surface.GetType() == GeomAbs_Cylinder:
            geometry = surface.Cylinder()
            radius, slope = geometry.Radius(), 0.
        elif surface.GetType() == GeomAbs_Cone:
            geometry = surface.Cone()
            radius, slope = geometry.RefRadius(), math.tan(geometry.SemiAngle())
        else:
            continue
        axis = geometry.Axis().Direction()
        if math.hypot(axis.Y(), axis.Z()) > 1e-9:
            continue
        if face.Orientation() != (TopAbs_FORWARD if geometry.Position().Direct() else TopAbs_REVERSED):
            continue
        x, y, z = geometry.Location().Coord()
        lower, upper = _bounds(face)
        a, b = round(lower[0], 6), round(upper[0], 6)
        if b <= a:
            continue
        r = round(radius+(a-x)*slope*axis.X(), 6)
        s = round(radius+(b-x)*slope*axis.X(), 6)
        if min(r, s) < 0 or max(r, s) == 0:
            continue
        groups.setdefault((round(y, 6), round(z, 6)), set()).add((a, b, r, s))
    return groups


def _profile(faces, first, last):
    edges = sorted({x for a, b, _, _ in faces for x in (a, b)})
    if edges[0] != first or edges[-1] != last or len(edges) > 65:
        return None
    segments = []
    for lo, hi in zip(edges, edges[1:]):
        active = [(a, b, r, s) for a, b, r, s in faces if a <= lo and b >= hi]
        if not active:
            return None

        def outer(x):
            # The chord between maxima bounds every affine radius on the interval.
            return round(max(r+(s-r)*(x-a)/(b-a) for a, b, r, s in active), 6)

        segments.append(dict(length_mm=round(hi-lo, 6), start_radius_mm=outer(lo), end_radius_mm=outer(hi)))
    return segments


def extract_shaft_envelope(obstacle, source, data):
    from ..port_shaft import FittingShaft

    solid, matrix, digest = _placed_source(source, data)
    low, high = _bounds(solid)
    first, last = round(low[0], 6), round(high[0], 6)
    groups = _outer_faces(solid)
    candidates = []
    for (y, z), faces in groups.items():
        segments = _profile(faces, first, last)
        if segments:
            candidates.append((y, z, segments))
    report = dict(shaft=None, issues=[], origin=source.origin, sha256=digest, transform=matrix,
                  bounds_mm=[low, high], axes=len(groups), full_span_axes=len(candidates),
                  production_release=False)
    if len(candidates) != 1:
        report["issues"].append("ambiguous_axis" if candidates else "no_full_axial_profile")
        return report
    y, z, segments = candidates[0]
    shaft = FittingShaft(obstacle=obstacle, basis=f"{source.origin} STEP {digest}, nominal outer faces",
                         x_start_mm=first, axis_y_mm=y, axis_z_mm=z, segments=segments)
    check = _check_mounted(shaft, source, solid, matrix, digest, None)
    report.update(verification=check, issues=check["issues"])
    if check["contained"]:
        report["shaft"] = shaft.model_dump(mode="json")
    return report
