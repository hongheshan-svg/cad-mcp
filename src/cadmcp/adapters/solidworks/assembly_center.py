"""Optional assembly center readback in the active document frame."""
import math


def assembly_center(model, prop, info):
    """Never substitute the box center, or silently accept overridden coordinates."""
    config = info.get("configuration")
    result = dict(configuration=config, frame="active_document", production_release=False,
                  status="unavailable", references_verified=False)
    if not config:
        return dict(result, reason="missing_configuration")
    if not math.isfinite(info["mass_kg"]) or info["mass_kg"] <= 0:
        return dict(result, reason="invalid_mass")
    try:
        if model.SelectionManager.GetSelectedObjectCount2(-1) != 0:
            return dict(result, reason="selection_present")
        if prop.UseSystemUnits is not True:
            return dict(result, reason="unknown_units")
        mass_override = prop.OverrideMass
        center_override = prop.OverrideCenterOfMass
        if mass_override is not False or center_override is not False:
            return dict(result, reason="override_or_unknown")
        values = tuple(prop.CenterOfMass)
        if len(values) != 3 or any(type(v) not in (int, float) or not math.isfinite(v*1000) for v in values):
            return dict(result, reason="invalid_coordinates")
        if model.ConfigurationManager.ActiveConfiguration.Name != config:
            return dict(result, reason="configuration_changed")
        if model.SelectionManager.GetSelectedObjectCount2(-1) != 0:
            return dict(result, reason="selection_changed")
    except Exception as exc:
        # An optional COM member can be unavailable on older versions. Keep
        # independent inspect evidence, but never fabricate a center.
        return dict(result, reason="read_error", error_type=type(exc).__name__)
    return dict(result, status="observed", xyz_mm=[float(v)*1000 for v in values])
