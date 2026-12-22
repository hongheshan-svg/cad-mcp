"""Read only Hole Wizard faces and their parent sketches. All output is in part space."""
from __future__ import annotations

import math

from .hole_faces import _drill_rim, _trim


def _sketch(ex, parent):
    sketch = ex._qi(parent.GetSpecificFeature2(), "Sketch")
    t = list(sketch.ModelToSketchTransform.ArrayData)
    if len(t) != 16 or not all(map(math.isfinite, t)) or abs(t[12] - 1) > 1e-9:
        raise ValueError("unsupported sketch transform")
    # SW stores the model-to-sketch rotation in row-vector order. Invert it
    # before converting metres to mm, including the sketch translation.
    axes = [t[i:9:3] for i in range(3)]
    if any(abs(sum(a*b for a, b in zip(x, y)) - int(i == j)) > 1e-8
           for i, x in enumerate(axes) for j, y in enumerate(axes)):
        raise ValueError("non-rigid sketch transform")
    points = []
    for point in ex._sketch_points(sketch).values():
        if abs(point.Z) > 1e-9:
            raise ValueError("non-planar point")
        v = [point.X - t[9], point.Y - t[10], point.Z - t[11]]
        points.append([1000 * sum(t[3*i+j]*v[j] for j in range(3)) for i in range(3)])
    return dict(name=parent.Name, normal=axes[2], points=points)


def _wall(ex, face):
    surface = ex._qi(face.GetSurface(), "Surface")
    if not (surface.IsCylinder() and face.FaceInSurfaceSense()):
        raise ValueError("expected an internal cylinder")
    rims = []
    for edge in face.GetEdges() or ():
        rim = _drill_rim(ex, edge)
        if not rim:
            raise ValueError("incomplete circular rim")
        rims.append(rim)
    return dict(rims=rims, area_mm2=face.GetArea()*1e6, diameter_mm=surface.CylinderParams[-1]*2000)


def _tip(ex, face, surface):
    x, y, z, i, j, k, radius, angle = surface.ConeParams
    edges = [ex._qi(e, "Edge") for e in face.GetEdges() or ()]
    rims = [_drill_rim(ex, e) for e in edges]
    trims = [_trim(ex, e) for e in edges] if len(edges) == 2 and not any(rims) else []
    return dict(center_mm=[x*1000, y*1000, z*1000], axis=[i, j, k], radius_mm=radius*1000,
                half_angle_rad=angle, area_mm2=face.GetArea()*1e6, rims=rims, trims=trims)


def read_tap(ex, feature):
    try:
        walls, tips = [], []
        for raw in feature.GetFaces() or ():
            face = ex._qi(raw, "Face2")
            if ex._qi(face.GetFeature(), "Feature").Name != feature.Name:
                raise ValueError("mixed feature ownership")
            body = ex._qi(face.GetBody(), "Body2").Name
            surface = ex._qi(face.GetSurface(), "Surface")
            if surface.IsCone() and face.FaceInSurfaceSense():
                tips.append(dict(_tip(ex, face, surface), body=body))
            else:
                walls.append(dict(_wall(ex, face), body=body))
        if walls or tips:
            # Names are scoped to this active part and configuration, never
            # identifiers to carry across revisions or infer from feature names.
            solids = ex._qi(ex.model, "PartDoc").GetBodies2(0, False) or ()
            names = [ex._qi(s, "Body2").Name for s in solids]
            if any(not f["body"] or names.count(f["body"]) != 1 for f in walls + tips):
                raise ValueError("missing or ambiguous solid ownership")
        # GetParents returns untyped dispatches. Bind IFeature first so zero-argument
        # methods are not invoked as properties by the dynamic wrapper.
        parents = (ex._qi(raw, "Feature") for raw in feature.GetParents() or ())
        sketches = [_sketch(ex, parent) for parent in parents if parent.GetTypeName2() == "ProfileFeature"]
        return dict(status="read", walls=walls, sketches=sketches, tips=tips)
    except Exception as exc:  # noqa: BLE001 — never return a partially measured group
        return dict(status="unverified", error_type=type(exc).__name__)
