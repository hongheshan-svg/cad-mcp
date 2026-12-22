"""Read full circular boundaries from a saved cylindrical screw model."""

from ...errors import CadError, CHECKS_NOT_PASSED
from ...screw_rims import Arc, reconstruct_faces


def _arc(ex, edge, curve):
    x, y, z, nx, ny, nz, radius = curve.CircleParams
    params = ex._qi(edge.GetCurveParams3(), "CurveParamData")
    start, end = params.UMinValue, params.UMaxValue
    length = curve.GetLength3(start, end)
    samples = []
    for u in (start, (start+end)/2, end):
        point = edge.Evaluate2(u, 0)
        if not point or len(point) < 3:
            raise ValueError("missing circular edge samples")
        samples.append(tuple(v*1000 for v in point[:3]))
    return Arc((x*1000, y*1000, z*1000), (nx, ny, nz), radius*1000, length*1000, tuple(samples))


def _faces(ex):
    bodies = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise ValueError("expected one screw solid")
    patches = []
    count = 0
    for raw in ex._qi(bodies[0], "Body2").GetFaces() or ():
        face = ex._qi(raw, "Face2")
        arcs = []
        for item in face.GetEdges() or ():
            edge = ex._qi(item, "Edge")
            curve = ex._qi(edge.GetCurve(), "Curve")
            if curve is not None and curve.IsCircle():
                count += 1
                if count > 512:
                    raise ValueError("excessive screw arcs")
                arcs.append(_arc(ex, edge, curve))
        if arcs:
            surface = ex._qi(face.GetSurface(), "Surface")
            kind = next((k for k in ("plane", "cylinder", "torus", "cone")
                         if getattr(surface, "Is" + k.title())()), None)
            patches.append((kind, face.GetArea()*1e6, arcs))
    return reconstruct_faces(patches)


def measure(adapter, path, configuration):
    adapter.require_cold_external_references({path})
    with adapter._close_opened_documents(), adapter._native_document(
            path, configuration=configuration, readonly=True, close_after=True) as ex:
        active = ex.model.ConfigurationManager.ActiveConfiguration.Name
        configs = ex.model.GetConfigurationNames() or ()
        if (not active or active not in configs or (configuration is None and len(configs) != 1)
                or (configuration is not None and configuration != active)):
            raise CadError(CHECKS_NOT_PASSED, "specify the exact screw configuration")
        try:
            return dict(configuration=active, faces=_faces(ex))
        except ValueError as exc:
            raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
