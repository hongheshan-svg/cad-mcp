"""Localize discrepancies within a STEP body. Samples cannot certify equivalence."""
import math


def sample_trims(body):
    """Compare edge curves to their same-parameter representations on incident faces."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.TopAbs import TopAbs_FACE, TopAbs_EDGE
    from OCP.TopoDS import TopoDS
    from .fastener_step import _walk

    count = skipped = 0
    peak = None
    for index, raw in enumerate(_walk(body, TopAbs_FACE), 1):
        face = TopoDS.Face(raw)
        kind = BRepAdaptor_Surface(face).GetType().name.removeprefix("GeomAbs_")
        for n, item in enumerate(_walk(face, TopAbs_EDGE), 1):
            edge = TopoDS.Edge(item)
            if count+skipped >= 2048:
                raise ValueError("trim diagnostic budget exceeded")
            if BRep_Tool.Degenerated_s(edge) or not BRep_Tool.SameParameter_s(edge):
                skipped += 1
                continue
            curve = BRepAdaptor_Curve(edge)
            on_face = BRepAdaptor_Curve(edge, face)
            first, last = curve.FirstParameter(), curve.LastParameter()
            if not BRep_Tool.SameRange_s(edge) or not math.isfinite(last-first) or first >= last:
                skipped += 1
                continue
            count += 1
            for i in range(33):
                t = first+(last-first)*i/32
                point, other = curve.Value(t), on_face.Value(t)
                gap = point.Distance(other)
                if not math.isfinite(gap):
                    raise ValueError("nonfinite edge residual")
                if peak is None or gap > peak["gap_mm"]:
                    peak = dict(gap_mm=gap, surface=kind, face_index=index, edge_in_face=n,
                                curve=curve.GetType().name.removeprefix("GeomAbs_"),
                                edge_point_mm=list(point.Coord()), face_point_mm=list(other.Coord()),
                                edge_tolerance_mm=BRep_Tool.Tolerance_s(edge))
    return dict(samples_per_use=33, edge_uses=count, skipped=skipped, peak_sample=peak,
                scope="within_body_only")
