"""A single constant-section bend from XY into negative Z about an offset -X axis."""
from __future__ import annotations

import math



def _measures_match(bend, bounds, volume):
    return (len(bounds) == len(bend["bounds_mm"]) == 6
            and all(math.isclose(v, w, abs_tol=1e-5, rel_tol=0) for v, w in zip(bounds, bend["bounds_mm"]))
            and math.isclose(volume, bend["volume_mm3"], abs_tol=1e-6, rel_tol=1e-7))


def select_axis(ex, sketch, bend):
    """FeatureRevolve2 requires the profile at mark 0 and its axis at mark 4."""
    from .executor import MM, OpFailed

    profile = ex._qi(ex.features[sketch].GetSpecificFeature2(), "Sketch")
    axes = [seg for item in profile.GetSketchSegments() or ()
            if (seg := ex._qi(item, "SketchSegment")).ConstructionGeometry]
    if len(axes) != 1 or axes[0].GetType() != ex._k("swSketchLINE", 0):
        raise OpFailed(f"{sketch}: expected one construction line as bend axis")
    line = ex._qi(axes[0], "SketchLine")
    for raw, xyz in zip((line.GetStartPoint2(), line.GetEndPoint2()), bend["axis_mm"], strict=True):
        vertex = ex._qi(raw, "SketchPoint")
        point = ex.math.CreatePoint([v*MM for v in xyz]).MultiplyTransform(profile.ModelToSketchTransform)
        if not math.dist((vertex.X, vertex.Y, vertex.Z), point.ArrayData) <= 1e-8:
            raise OpFailed(f"{sketch}: reversed or displaced bend axis")
    manager = ex.model.SelectionManager
    data = manager.CreateSelectData()
    data.Mark = 4
    if (not axes[0].Select4(True, data) or manager.GetSelectedObjectCount2(4) != 1
            or manager.GetSelectedObjectCount2(0) != 1):
        raise OpFailed(f"{sketch}: could not select the bend axis and profile")


def measure_bend(ex, bend):
    """Check the actual material side, angular extent and volume before saving."""
    from .executor import MM, OpFailed
    from .plate import _exact_box

    solids = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(solids) != 1:
        raise OpFailed("Expected a single revolved bend body")
    body = ex._qi(solids[0], "Body2")
    bounds = [v/MM for v in _exact_box(ex, body)]
    volume = body.GetMassProperties(1.)[3]*1e9
    if not _measures_match(bend, bounds, volume):
        raise OpFailed("SolidWorks bend axis, direction, extent or volume differs from the planned sweep")
    return dict(bounds_mm=bounds, volume_mm3=volume)
