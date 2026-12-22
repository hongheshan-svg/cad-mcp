"""Measure registered blind-hole walls against the other trimmed faces of the same STEP solid."""
import math

from OCP.Bnd import Bnd_Box
from OCP.BRep import BRep_Builder
from OCP.BRepBndLib import BRepBndLib
from OCP.StdFail import StdFail_NotDone
from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
from OCP.BRepClass3d import BRepClass3d_SolidClassifier
from OCP.BRepExtrema import BRepExtrema_DistShapeShape
from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Plane
from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_IN
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS, TopoDS_Compound
from OCP.gp import gp_Dir, gp_Lin, gp_Pnt

_TOL = 1e-5


def _items(shape, kind, cast):
    explorer = TopExp_Explorer(shape, kind)
    while explorer.More():
        yield cast(explorer.Current())
        explorer.Next()


def _compound(faces):
    shape = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(shape)
    for face in faces:
        builder.Add(shape, face)
    return shape


def _segment(shape, a, b):
    length = math.dist(a, b)
    if length <= 2*_TOL:
        return "contact_or_unresolved"
    middle = gp_Pnt(*[(x+y)/2 for x, y in zip(a, b)])
    if BRepClass3d_SolidClassifier(shape, middle, 1e-7).State() != TopAbs_IN:
        return "midpoint_not_inside"
    query = IntCurvesFace_ShapeIntersector()
    query.Load(shape, 1e-7)
    line = gp_Lin(gp_Pnt(*a), gp_Dir(*[y-x for x, y in zip(a, b)]))
    query.Perform(line, _TOL, length-_TOL)
    if not query.IsDone() or query.NbPnt():
        return "boundary_or_unresolved"
    return "inside_sample_no_crossing"


def _split(shape, entry, end, radius, apex):
    groups = dict(straight=[], tip=[], mouth=[], other=[])
    for face in _items(shape, TopAbs_FACE, getattr(TopoDS, "Face_s", None) or TopoDS.Face):
        surface = BRepAdaptor_Surface(face)
        kind = surface.GetType()
        at_entry = at_end = False
        for edge in _items(face, TopAbs_EDGE, getattr(TopoDS, "Edge_s", None) or TopoDS.Edge):
            curve = BRepAdaptor_Curve(edge)
            if curve.GetType() != GeomAbs_Circle:
                continue
            circle = curve.Circle()
            if abs(circle.Radius()-radius) > _TOL:
                continue
            center = circle.Location().Coord()
            at_entry |= math.dist(center, entry) <= _TOL
            at_end |= math.dist(center, end) <= _TOL
        if at_entry and at_end and kind == GeomAbs_Cylinder:
            group = "straight"
        elif at_end and apex is None and kind == GeomAbs_Plane:
            group = "tip"
        elif at_end and apex is not None and kind == GeomAbs_Cone and math.dist(surface.Cone().Apex().Coord(), apex) <= _TOL:
            group = "tip"
        elif at_entry and kind == GeomAbs_Plane:
            group = "mouth"
        elif at_entry or at_end:
            return None
        else:
            group = "other"
        groups[group].append(face)
    if apex is None and len(groups["tip"]) != 1:
        return None
    if len(groups["mouth"]) != 1 or not groups["other"]:
        return None
    if any(len(groups[k]) not in (1, 2) for k in ("straight", "tip")):
        return None
    return groups


def _refine(source, target, a, b):
    """Reproject both endpoints. A circle-to-cone minimum can be missed at a periodic seam."""
    length = math.dist(a, b)
    for _ in range(8):
        previous = length
        for reverse, face in ((False, target), (True, source)):
            point = b if reverse else a
            vertex = BRepBuilderAPI_MakeVertex(gp_Pnt(*point)).Vertex()
            query = BRepExtrema_DistShapeShape(vertex, face)
            if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
                return None
            projected = query.PointOnShape2(1).Coord()
            gap = math.dist(projected, point)
            if not math.isfinite(gap):
                return None
            if gap < length:
                length = gap
                if reverse:
                    a = projected
                else:
                    b = projected
        if previous-length <= 1e-7:
            return a, b
    return None


def wall_distances(shape, site, drill):
    """Only for matched blind pilots. Never infer a required thickness."""
    end = [p + drill["straight_mm"]*n for p, n in zip(site.entry_mm, site.inward)]
    groups = _split(shape, site.entry_mm, end, site.drill_diameter_mm/2, drill["apex_mm"])
    if groups is None:
        return None
    return _distances(shape, {k: groups[k] for k in ("straight", "tip")}, groups["other"])


def _box(shape):
    bounds = Bnd_Box()
    BRepBndLib.Add_s(shape, bounds, False)
    return bounds


def _distances(shape, sources, targets):
    try:
        return _nearest_faces(shape, sources, targets)
    except StdFail_NotDone:
        return None


def _nearest_faces(shape, sources, targets):
    result = {}
    boxes = [(_box(target), target) for target in targets]
    for name, faces in sources.items():
        source = _compound(faces)
        candidates = []
        bounds = _box(source)
        limit = math.inf
        ordered = [(bounds.Distance(box), i, target) for i, (box, target) in enumerate(boxes)]
        for lower, order, target in sorted(ordered, key=lambda pair: pair[0]):
            # The distance of enclosing boxes is a lower bound. Retain ties
            # for the subsequent material-segment check.
            if lower > limit + _TOL:
                break
            # Some trimmed planes fail only in one operand order.
            reverse = False
            try:
                distance = BRepExtrema_DistShapeShape(source, target)
            except StdFail_NotDone:
                distance = BRepExtrema_DistShapeShape(target, source)
                reverse = True
            if not distance.IsDone() or not distance.NbSolution() or not math.isfinite(distance.Value()):
                return None
            before = len(candidates)
            for i in range(1, distance.NbSolution()+1):
                a, b = distance.PointOnShape1(i).Coord(), distance.PointOnShape2(i).Coord()
                if reverse:
                    a, b = b, a
                length = math.dist(a, b)
                if not math.isfinite(length):
                    return None
                if abs(length - distance.Value()) <= 1e-7:
                    kind = BRepAdaptor_Surface(target).GetType()
                    if kind in (GeomAbs_Cylinder, GeomAbs_Cone):
                        refined = _refine(source, target, a, b)
                        if refined is None:
                            return None
                        a, b = refined
                    candidates.append(dict(distance_mm=math.dist(a, b), from_mm=a, to_mm=b, target=kind.name,
                                           reverse_query=reverse, order=order))
            if len(candidates) == before:
                return None
            limit = min(limit, min(c["distance_mm"] for c in candidates[before:]))
        # Preserve the STEP traversal order at shared edges with equal distances.
        candidates.sort(key=lambda c: (c["distance_mm"], c["order"]))
        best = candidates[0]
        for candidate in candidates:
            # Parallel faces can give equal distances along the mouth and
            # inside the stock. Never replace a short gap with a longer one.
            if candidate["distance_mm"] > best["distance_mm"] + 1e-7:
                break
            candidate["segment"] = _segment(shape, candidate["from_mm"], candidate["to_mm"])
            if candidate["segment"] == "inside_sample_no_crossing":
                best = candidate
                break
        best.pop("order")
        result[name] = best
    return result


def _shoulder_overlap(shape, shoulder, straight, major):
    """Intersect the disputed segment with the actual annular face, without extrapolation."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge

    a, b = straight["from_mm"], straight["to_mm"]
    if (math.dist(a, b) <= 2*_TOL or major["segment"] != "inside_sample_no_crossing"
            or math.dist(b, major["to_mm"]) > _TOL):
        return None
    line = BRepBuilderAPI_MakeEdge(gp_Pnt(*a), gp_Pnt(*b)).Edge()
    common = BRepAlgoAPI_Common(line, shoulder)
    if not common.IsDone() or common.Shape().IsNull():
        return None
    edges = list(_items(common.Shape(), TopAbs_EDGE, getattr(TopoDS, "Edge_s", None) or TopoDS.Edge))
    if len(edges) != 1:
        return None
    curve = BRepAdaptor_Curve(edges[0])
    ends = [curve.Value(t).Coord() for t in (curve.FirstParameter(), curve.LastParameter())]
    start, split = sorted(ends, key=lambda p: math.dist(a, p))
    prefix, remaining = math.dist(a, split), math.dist(split, b)
    if (math.dist(start, a) > _TOL or min(prefix, remaining) <= 2*_TOL
            or math.dist(split, major["from_mm"]) > _TOL
            or abs(prefix + remaining - straight["distance_mm"]) > _TOL
            or abs(remaining - major["distance_mm"]) > _TOL
            or _segment(shape, split, b) != "inside_sample_no_crossing"):
        return None
    return dict(shoulder_mm=prefix, split_mm=split, interior_span_mm=remaining)


def _verify_reciprocal(records):
    """Resolve only a shoulder prefix also witnessed by the adjacent hole in reverse."""
    for row in records:
        profile = row.get("surface_distances")
        if not profile or "shoulder_overlap" not in profile["straight"]:
            continue
        if profile["tip"]["segment"] != "inside_sample_no_crossing":
            continue
        major = profile["major"]
        matches = set()
        for other in records:
            if other is row or other["status"] != "measured":
                continue
            for candidate in other["surface_distances"].values():
                if (math.dist(candidate["from_mm"], major["to_mm"]) <= _TOL
                        and math.dist(candidate["to_mm"], major["from_mm"]) <= _TOL):
                    matches.add(other["site"])
        if len(matches) == 1:
            row["reciprocal_site"] = matches.pop()
            row["status"] = "measured_with_shoulder"


def _thread_profile(shape, site, drill, spec):
    shoulder = [p + spec.depth_mm*n for p, n in zip(site.entry_mm, site.inward)]
    end = [p + drill["straight_mm"]*n for p, n in zip(site.entry_mm, site.inward)]
    pilot = _split(shape, shoulder, end, site.drill_diameter_mm/2, drill["apex_mm"])
    major = _split(shape, site.entry_mm, shoulder, spec.major_mm/2, None)
    if not pilot or not major or not pilot["mouth"][0].IsSame(major["tip"][0]):
        return None
    own = major["straight"] + major["mouth"]
    other = [face for face in pilot["other"] if not any(face.IsSame(f) for f in own)]
    profile = _distances(shape, dict(major=major["straight"], straight=pilot["straight"], tip=pilot["tip"]),
                         other)
    if profile and profile["straight"]["segment"] != "inside_sample_no_crossing":
        try:
            overlap = _shoulder_overlap(shape, pilot["mouth"][0], profile["straight"], profile["major"])
        except StdFail_NotDone:
            overlap = None
        if overlap:
            profile["straight"]["shoulder_overlap"] = overlap
    return profile


def thread_checks(shapes, scene, wall_checks, *, extra=(), inspect_solid=None):
    """Cut each occurrence's specified major-diameter envelopes into a private solid copy."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2

    from .step_pair import _volume

    drills = {w["site"]: w for w in wall_checks if w["role"] == "drill"}
    results = []
    sites = dict(enumerate(scene.sites)) | {t.site: t for t in extra}
    envelopes = [*scene.thread_envelopes, *extra]
    for key in dict.fromkeys(t.tap for t in envelopes):
        specs = [t for t in envelopes if t.tap == key]
        shape = shapes[key]
        records = [dict(site=t.site, part=key, status="unverified") for t in specs]
        results.extend(records)
        if any(drills[t.site]["status"] != "matched" for t in specs):
            continue
        for spec, row in zip(specs, records, strict=True):
            site = sites[spec.site]
            axis = gp_Ax2(gp_Pnt(*site.entry_mm), gp_Dir(*site.inward))
            tool = BRepPrimAPI_MakeCylinder(axis, spec.major_mm/2, spec.depth_mm).Shape()
            cut = BRepAlgoAPI_Cut(shape, tool)
            if not cut.IsDone() or cut.Shape().IsNull() or not BRepCheck_Analyzer(cut.Shape()).IsValid():
                row["status"] = "invalid_cut"
                break
            expected = math.pi/4 * (spec.major_mm**2 - site.drill_diameter_mm**2) * spec.depth_mm
            removed = _volume(shape) - _volume(cut.Shape())
            row.update(expected_annulus_mm3=expected, removed_mm3=removed)
            if not math.isclose(removed, expected, rel_tol=1e-7, abs_tol=1e-6):
                row["status"] = "annulus_mismatch"
                break
            shape = cut.Shape()
        else:
            for spec, row in zip(specs, records, strict=True):
                profile = _thread_profile(shape, sites[spec.site], drills[spec.site], spec)
                row["surface_distances"] = profile
                if profile and all(d["segment"] == "inside_sample_no_crossing" for d in profile.values()):
                    row["status"] = "measured"
            _verify_reciprocal(records)
            if inspect_solid is not None:
                inspect_solid(key, shape)
    return results
