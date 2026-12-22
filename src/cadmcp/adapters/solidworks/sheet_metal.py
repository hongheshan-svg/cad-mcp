"""Export a single-body sheet-metal flat pattern through SolidWorks."""
import math
from pathlib import Path

from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from ..dxf import inspect_flat_dxf, read_ascii_dxf

FLAT_GEOMETRY = 1 << 0
BEND_LINES = 1 << 2
MERGE_COPLANAR_FACES = 1 << 4
FLAT_CONFIGURATION_SUFFIX = "SM-FLAT-PATTERN"
CUT_CONFIGURATION_PROPERTY = "CADMCP_CutConfiguration"


def save_flat_configuration(executor):
    """Prepare a derived flat configuration in a newly generated sheet-metal part."""
    from .executor import OpFailed
    from .plate import _exact_box

    part = executor.model
    manager = executor._qi(part.ConfigurationManager, "ConfigurationManager")
    folded = manager.ActiveConfiguration.Name
    name = folded + FLAT_CONFIGURATION_SUFFIX
    feature = part.FirstFeature()
    while feature is not None and feature.GetTypeName2() != "FlatPattern":
        feature = feature.GetNextFeature()
    if feature is None or not feature.IsSuppressed():
        raise OpFailed("the new sheet-metal part must have a suppressed Flat-Pattern feature")
    name_of_feature = feature.Name
    body, = part.GetBodies2(executor._k("swSolidBody", 0), False)
    folded_box = _exact_box(executor, executor._qi(body, "Body2"))
    try:
        configuration = manager.AddConfiguration2(name, "", "", 0, folded, "", True)
        if configuration is None:
            raise OpFailed(f"could not create the sheet-metal configuration {name}")
        part.ShowConfiguration2(name)
        if manager.ActiveConfiguration.Name != name:
            raise OpFailed(f"could not activate the sheet-metal configuration {name}")
        feature = executor._qi(part.FeatureByName(name_of_feature), "Feature")
        ok = feature.SetSuppression2(executor._k("swUnSuppressFeature", 1),
                                     executor._k("swThisConfiguration", 1), None)
        rebuilt = part.ForceRebuild3(False)
        body, = part.GetBodies2(executor._k("swSolidBody", 0), False)
        flat_box = _exact_box(executor, executor._qi(body, "Body2"))
        if not ok or not rebuilt or all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(folded_box, flat_box, strict=True)):
            raise OpFailed(f"could not flatten {name}: suppression change={ok}, rebuild={rebuilt}, box={flat_box}")
    finally:
        if manager.ActiveConfiguration.Name != folded and not part.ShowConfiguration2(folded):
            raise OpFailed(f"could not restore the folded configuration {folded}")
    body, = part.GetBodies2(executor._k("swSolidBody", 0), False)
    returned_box = _exact_box(executor, executor._qi(body, "Body2"))
    if not all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(folded_box, returned_box, strict=True)):
        raise OpFailed("the original configuration did not stay folded")
    return {"folded": folded, "flat": name}


def keep_finish_in_formed_configuration(ex, feature, flat_box, thickness):
    from .executor import OpFailed
    from .plate import _exact_box

    model = ex.model
    manager = ex._qi(model.ConfigurationManager, "ConfigurationManager")
    configurations = ex.readback["sheet_metal_configurations"]
    formed, flat = configurations["folded"], configurations["flat"]
    try:
        model.ShowConfiguration2(flat)
        if manager.ActiveConfiguration.Name != flat:
            raise OpFailed("could not activate the tray's cutting configuration")
        finish = model.FeatureByName(feature)
        if not finish.IsSuppressed():
            model.ClearSelection2(True)
            if not finish.Select2(False, 0) or not model.EditSuppress2():
                raise OpFailed(f"could not suppress {feature} in the cutting configuration")
        if not model.ForceRebuild3(False) or not finish.IsSuppressed():
            raise OpFailed("the tray did not unfold without the forming finish")
        part = ex._qi(model, "PartDoc")
        raw, = part.GetBodies2(ex._k("swSolidBody", 0), False)
        box = _exact_box(ex, ex._qi(raw, "Body2"))
        spans = sorted((box[i + 3] - box[i]) * 1000 for i in range(3))
        x0, x1, y0, y1 = flat_box
        if any(abs(a-b) > .001 for a, b in zip(spans, sorted((x1-x0, y1-y0, thickness)), strict=True)):
            raise OpFailed(f"the tray unfolded to an unexpected size: {spans}")
    finally:
        model.ShowConfiguration2(formed)
        if manager.ActiveConfiguration.Name != formed or model.FeatureByName(feature).IsSuppressed():
            raise OpFailed(f"could not restore {feature} in the formed configuration")
    ex.op_set_custom_properties({CUT_CONFIGURATION_PROPERTY: flat})
    return {"formed": formed, "flat": flat, "flat_extents_mm": spans}


def _layered_configuration(executor):
    """Prefer existing site mappings and legacy exports for parts without a saved flat configuration."""
    model = executor.model
    configurations = getattr(model, "GetConfigurationNames", None)
    if not callable(configurations) or not isinstance(names := configurations(), (tuple, list)):
        return None
    mapping = getattr(executor.sw, "GetUserPreferenceToggle", None)
    if not callable(mapping) or mapping(executor._k("swDxfMapping", 8)):
        return None
    active = executor._qi(model.ConfigurationManager, "ConfigurationManager").ActiveConfiguration.Name
    folded = active.removesuffix(FLAT_CONFIGURATION_SUFFIX)
    flat = folded + FLAT_CONFIGURATION_SUFFIX
    return (folded, flat) if folded in names and flat in names else None


def export_flat_pattern(executor, output: Path) -> None:
    part = executor._qi(executor.model, "PartDoc")
    try:
        bodies = part.GetBodies2(executor._k("swSolidBody", 0), False) or ()
        if len(bodies) != 1 or not executor._qi(bodies[0], "Body2").IsSheetMetal():
            raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks flat-pattern DXF needs a single native sheet-metal body")
        alignment = executor.win32.VARIANT(executor.pythoncom.VT_ARRAY | executor.pythoncom.VT_R8, [0.0] * 12)
        cut_config = _cut_configuration(executor.model)

        def export(options):
            previous = executor.model.ConfigurationManager.ActiveConfiguration.Name if cut_config else None
            try:
                if previous and previous != cut_config:
                    executor.model.ShowConfiguration2(cut_config)
                    if executor.model.ConfigurationManager.ActiveConfiguration.Name != cut_config:
                        raise ValueError(f"could not activate the cutting configuration {cut_config}")
                if not part.ExportToDWG2(str(output.resolve()), executor.model.GetPathName(),
                                         executor._k("swExportToDWG_ExportSheetMetal", 1), True, alignment, False, False,
                                         options, None):
                    raise ValueError("ExportToDWG2 did not produce a flat pattern")
            finally:
                if previous and executor.model.ConfigurationManager.ActiveConfiguration.Name != previous:
                    executor.model.ShowConfiguration2(previous)
                    if executor.model.ConfigurationManager.ActiveConfiguration.Name != previous:
                        raise ValueError(f"could not restore the original configuration {previous}")

        config = _layered_configuration(executor)
        options = FLAT_GEOMETRY | MERGE_COPLANAR_FACES
        if config:
            from .sheet_metal_dxf import CUT_TYPES, export_with_bend_layers

            staged = output.with_name("cadmcp-layered.dxf" if output.name == "layered.dxf" else "layered.dxf")
            try:
                # ExportToDWG2 can disconnect SolidWorks on an interrupted bend. Use the saved
                # flat view and independently verify its contour and bend segments in that case.
                if export_with_bend_layers(executor, *config, staged, interrupted_only=True):
                    inspect_flat_dxf(staged)
                    staged.replace(output)
                else:
                    export(options)
                    inspect_flat_dxf(output)
                    units, geometry = read_ascii_dxf(output)
                    if units == 4 and all(kind in CUT_TYPES and fields.get("8", ["0"]) == ["0"] for kind, fields in geometry):
                        export_with_bend_layers(executor, *config, staged, geometry)
                        staged.replace(output)
                    else:
                        export(options | BEND_LINES)
            finally:
                staged.unlink(missing_ok=True)
        else:
            export(options | BEND_LINES)
        inspect_flat_dxf(output)
    except CadError:
        raise
    except Exception as exc:
        raise CadError(NATIVE_ERROR, f"SolidWorks flat-pattern DXF export failed for {output.name}: {exc}") from exc


def _cut_configuration(model):
    extension = getattr(model, "Extension", None)
    manager = extension.CustomPropertyManager("") if extension is not None else None
    if manager is None or CUT_CONFIGURATION_PROPERTY not in (manager.GetNames() or ()):
        return None
    configuration = manager.Get6(CUT_CONFIGURATION_PROPERTY, False)[2]
    if (not configuration or not configuration.endswith(FLAT_CONFIGURATION_SUFFIX)
            or configuration not in (model.GetConfigurationNames() or ())):
        raise ValueError("the saved cut configuration is missing")
    return configuration
