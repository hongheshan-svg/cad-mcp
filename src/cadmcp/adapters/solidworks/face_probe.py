"""Read closest trimmed planar boundaries on a closed, single-solid native part."""
import math

from ...errors import CHECKS_NOT_PASSED, CadError


def _hits(ex, request):
    part = ex._qi(ex.model, "PartDoc")
    solids = part.GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(solids) != 1:
        raise ValueError("one solid is required")
    body = ex._qi(solids[0], "Body2")
    faces = []
    for raw in body.GetFaces() or ():
        face = ex._qi(raw, "Face2")
        surface = ex._qi(face.GetSurface(), "Surface")
        if not surface.IsPlane():
            continue
        params = surface.PlaneParams
        axis, n = params[:3], request.normal
        cross = [axis[i-2]*n[i-1]-axis[i-1]*n[i-2] for i in range(3)]
        if abs(math.hypot(*axis)-1.) <= 1e-8 and math.hypot(*cross) < 1e-8:
            faces.append((face, params[3:6], axis, []))

    result = []
    for sample in request.samples:
        point = [v/1000 for v in sample.center_mm]
        matches = []
        for face, base, axis, edges in faces:
            if abs(sum(a*(x-y) for a, x, y in zip(axis, point, base, strict=True))) > 1e-8:
                continue
            hit = face.GetClosestPointOn(*point)
            if hit and math.dist(point, hit[:3]) <= 1e-8:
                if not edges:
                    edges.extend(ex._qi(e, "Edge") for e in face.GetEdges() or ())
                matches.append(edges)
        if len(matches) != 1 or not matches[0]:
            result.append(None)
            continue
        hits = [edge.GetClosestPointOn(*point) for edge in matches[0]]
        if any(not h or len(h) < 3 or not all(map(math.isfinite, h[:3])) for h in hits):
            result.append(None)
            continue
        nearest = min(hits, key=lambda h: math.dist(h[:3], point))
        result.append([v*1000 for v in nearest[:3]])
    return result


def measure(adapter, path, request):
    if path.suffix.lower() != ".sldprt" or adapter.sw.GetOpenDocumentByName(str(path)) is not None:
        raise CadError(CHECKS_NOT_PASSED, "a closed native part is required")
    with adapter._close_opened_documents(), adapter._native_document(
        path, configuration=request.configuration, readonly=True, close_after=True
    ) as ex:
        if ex.model.ConfigurationManager.ActiveConfiguration.Name != request.configuration:
            raise CadError(CHECKS_NOT_PASSED, "unexpected active configuration")
        return _hits(ex, request)
