"""Collect full blind bores and trimmed exterior support faces in closed workspace parts."""
import math

from ...changeset import _sha256
from ...side_locator import EPS, advance, dot, trimmed_spans
from .hole_faces import _disk, _drill_rim


def _mm(values):
    return tuple(float(v)*1000 for v in values[:3])


def _walls(ex, body):
    walls = []
    for raw in body.GetFaces() or ():
        face = ex._qi(raw, "Face2")
        if not face.FaceInSurfaceSense() or not ex._qi(face.GetSurface(), "Surface").IsCylinder():
            continue
        edges = face.GetEdges() or ()
        if len(edges) != 2:
            continue
        rims = []
        for edge in edges:
            rim = _drill_rim(ex, edge)
            if not rim:
                break
            neighbors = [ex._qi(f, "Face2") for f in ex._qi(edge, "Edge").GetTwoAdjacentFaces2() or ()]
            planes = [f for f in neighbors if ex._qi(f.GetSurface(), "Surface").IsPlane()]
            if len(planes) != 1:
                break
            plane, = planes
            rim.update(normal=list(plane.Normal), disk=_disk(ex, plane, plane.GetEdges() or ()) is not None)
            rims.append(rim)
        if len(rims) == 2:
            walls.append(dict(rims=rims, area_mm2=face.GetArea()*1e6))
    return walls


def _extreme(ex, body, toward):
    direction = [-v for v in toward]
    try:
        hit = body.GetExtremePoint(*direction, 0., 0., 0.)
    except (TypeError, ex.pythoncom.com_error):
        hit = None
    if not isinstance(hit, tuple):
        slots = [ex.win32.VARIANT(ex.pythoncom.VT_BYREF | ex.pythoncom.VT_R8, 0.) for _ in range(3)]
        result = body.GetExtremePoint(*direction, *slots)
        hit = result if isinstance(result, tuple) else (result, *(s.value for s in slots))
    if len(hit) != 4 or not hit[0] or not all(math.isfinite(x) for x in hit[1:]):
        raise ValueError("cannot measure external support plane")
    return dot(_mm(hit[1:]), toward)


def _support(ex, bodies, request):
    mouths, axis, toward = request.in_mate()
    extrema = [_extreme(ex, b, toward) for b in bodies]
    return _spans(ex, bodies, mouths, axis, toward, extrema, request.projection_mm)


def _spans(ex, bodies, mouths, axis, toward, extrema, length):
    nearest = min(extrema)
    spans = [[] for _ in mouths]
    for bound, body in zip(extrema, bodies, strict=True):
        if bound > nearest+EPS:
            continue
        for raw in body.GetFaces() or ():
            face = ex._qi(raw, "Face2")
            normal = face.Normal
            if not normal or math.dist(normal, [-x for x in toward]) > 1e-8:
                continue
            surface = ex._qi(face.GetSurface(), "Surface")
            if not surface.IsPlane() or abs(dot(_mm(surface.PlaneParams[3:]), toward)-nearest) > EPS:
                continue
            lines, circles = [], []
            for edge in face.GetEdges() or ():
                edge = ex._qi(edge, "Edge")
                curve = ex._qi(edge.GetCurve(), "Curve")
                if curve.IsLine():
                    lines.append([_mm(ex._qi(v, "Vertex").GetPoint())
                                  for v in (edge.GetStartVertex(), edge.GetEndVertex())])
                elif curve.IsCircle():
                    params = curve.CircleParams
                    circles.append((_mm(params), params[6]*1000))
                else:
                    raise ValueError("unsupported support face boundary")
            if not lines and not circles:
                raise ValueError("missing support face boundary")
            for mouth, pieces in zip(mouths, spans, strict=True):
                origin = advance(mouth, toward, nearest-dot(mouth, toward))
                pieces.extend(trimmed_spans(origin, axis, toward, length, lines, circles,
                                           lambda p: _mm(face.GetClosestPointOn(*(v/1000 for v in p)))))
    return dict(body_count=len(bodies), extreme_mm=nearest, spans_mm=spans)


def _scan(ex, bodies, study):
    from ...locator_discovery import screen

    cache = {}

    def bounds(direction):
        key = tuple(direction)
        if key not in cache:
            if (len(cache)+1)*len(bodies) > 8192:
                raise ValueError("too many solid directions for a single scan")
            cache[key] = [_extreme(ex, body, direction) for body in bodies]
        return cache[key]

    supports = []
    for trial in study["trials"]:
        toward = trial["toward_mate"]
        axis = trial["axis_mate"]
        extrema = bounds(toward)
        result = screen(trial, min(extrema), bounds)
        if "extent_mm" in result:
            result.update(_spans(ex, bodies, trial["mate_points"], axis, toward, extrema, result["extent_mm"]))
        supports.append(result)
    if study["splits"] and len(bodies) != 1:
        raise ValueError("split passage search requires a single-solid neighbor")
    return dict(supports=supports, body_count=len(bodies),
                mate_walls=_walls(ex, bodies[0]) if study["splits"] else [])


def measure(adapter, path, member, request, *, base, study=None):
    if path.suffix.lower() != ".sldprt" or adapter.sw.GetOpenDocumentByName(str(path)) is not None:
        raise ValueError("expected a closed SolidWorks part")
    sha = _sha256(path)
    if sha != member.sha256:
        raise ValueError("native part digest mismatch")
    with adapter._close_opened_documents(), adapter._native_document(
            path, configuration=member.configuration, readonly=True, close_after=True) as ex:
        cfg = ex.model.ConfigurationManager.ActiveConfiguration.Name
        if cfg != member.configuration:
            raise ValueError("active part configuration mismatch")
        solids = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
        if not solids or (base and len(solids) != 1):
            raise ValueError("require a single-solid base and a solid neighbor")
        bodies = [ex._qi(raw, "Body2") for raw in solids]
        if base:
            data = _walls(ex, bodies[0])
        elif study is not None:
            data = _scan(ex, bodies, study)
        else:
            data = _support(ex, bodies, request)
    return dict(configuration=cfg, sha256=sha, data=data)
