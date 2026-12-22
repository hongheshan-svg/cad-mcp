"""Sample one closed workspace part without changing the desktop configuration."""
from ...changeset import _sha256
from ...errors import CHECKS_NOT_PASSED, CadError


def measure(adapter, path, configuration, probe):
    path = path.resolve(strict=True)
    if path.suffix.lower() != ".sldprt" or adapter.sw.GetOpenDocumentByName(str(path)) is not None:
        raise CadError(CHECKS_NOT_PASSED, "expected a closed SolidWorks part")
    digest = _sha256(path)
    centers = [[v/1000 for v in p] for p in probe.centers()]
    walls = []
    boundary = set()
    with adapter._close_opened_documents(), adapter._native_document(
            path, configuration=configuration, readonly=True, close_after=True) as ex:
        active = ex.model.ConfigurationManager.ActiveConfiguration.Name
        configs = list(ex.model.GetConfigurationNames() or ())
        if not active or active not in configs or (configuration is None and len(configs) != 1) or (
                configuration is not None and active != configuration):
            raise CadError(CHECKS_NOT_PASSED, "specify the exact active configuration")
        solids = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
        if len(solids) != 1:
            raise CadError(CHECKS_NOT_PASSED, "expected one solid for socket measurement")
        body = ex._qi(solids[0], "Body2")
        mouth = [q/1000 for q in probe.mouth_mm]
        for item in body.GetFaces():
            face = ex._qi(item, "Face2")
            hits = [tuple(float(q)*1000 for q in face.GetClosestPointOn(*point)[:3])
                    for point in (mouth, *centers)]
            boundary.update(hits)
            if ex._qi(face.GetSurface(), "Surface").IsPlane():
                walls.append(dict(normal=list(face.Normal), hits_mm=hits[1:]))
            for raw_edge in face.GetEdges() or ():
                edge = ex._qi(raw_edge, "Edge")
                for vertex in (edge.GetStartVertex(), edge.GetEndVertex()):
                    if vertex is not None:
                        boundary.add(tuple(float(q)*1000 for q in ex._qi(vertex, "Vertex").GetPoint()))
    return dict(configuration=active, configurations=configs, sha256=digest, walls=walls,
                boundary_points=sorted(boundary))
