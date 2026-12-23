"""Replay the native feature and bind its two principal views to the same saved arc."""
import math
from pathlib import Path



def verify_bend_review(ex, model, centers, scale, targets, expected_notes):
    """Read live views both before save and after reopen, without stale COM handles."""
    from ...pdf_delivery import match_native_notes
    from .executor import MM, SW_ZH_CN_VIEWS, OpFailed, drawing_dimension_id, sheet_projection

    match_native_notes(expected_notes, ex.drawing_technical_notes())
    if sheet_projection(ex.model.GetCurrentSheet().GetProperties2()) != "first_angle":
        raise OpFailed("bend projection changed")
    bindings = ex.readback.get("overall_dimension_bindings", {})
    seen = {}
    view = ex.model.GetFirstView().GetNextView()
    while view is not None:
        orientation = view.GetOrientationName()
        role = next((k for k in centers if orientation in ("*"+k.title(), SW_ZH_CN_VIEWS.get("*"+k.title(), ""))), None)
        if (not role or role in seen or not orientation or view.ReferencedDocument is None
                or Path(view.ReferencedDocument.GetPathName()).resolve() != (ex.out_dir/model).resolve()
                or not math.isclose(view.ScaleDecimal, scale, abs_tol=1e-6)
                or not math.isclose(math.remainder(view.Angle, math.tau), 0., abs_tol=1e-6)):
            raise OpFailed("unexpected bend view orientation, scale or source")
        x, y, u, v = (float(t)/MM for t in view.GetOutline())
        if (not (15 <= x < u <= 245 and 55 <= y < v <= 283)
                or math.dist([(x+u)/2, (y+v)/2], centers[role]) > .35):
            raise OpFailed("bend view left its planned area")
        seen[role] = [x, y, u, v]
        rows = ex._native_view_dimensions(view)
        for target in targets:
            if target["view"] != role:
                continue
            identity = bindings.get(target["ref"], {})
            matches = [r for r in rows if r["kind"] == "linear" and r["associative"] and r["nominal"]
                       and math.isclose(r["value_mm"], target["value"], abs_tol=.001)
                       and identity.get("id") and drawing_dimension_id(r["name"]) == identity["id"]
                       and identity.get("view") == view.Name and identity.get("role") == role]
            if len(matches) != 1:
                raise OpFailed("missing or changed bend extent "+target["ref"])
            rows.remove(matches[0])
        if rows:
            raise OpFailed("extra bend dimensions")
        view = view.GetNextView()
    if seen.keys() != centers.keys() or seen["right"][2] >= seen["front"][0]:
        raise OpFailed("incomplete or overlapping bend views")
    return dict(outlines=seen, verified=len(targets))
