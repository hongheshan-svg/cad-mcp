"""Translate a checked STEP solid to a self-contained SW part in an isolated directory."""
from contextlib import contextmanager
from pathlib import Path

from ...native_bom import BOM_PROPERTIES, property_key
from .bom import _properties
from .executor import OpFailed


@contextmanager
def _direct_import(adapter):
    app = adapter.sw
    key = adapter.constants.swMultiCAD_Enable3DInterconnect
    template = adapter.constants.swDefaultTemplatePart
    previous = app.GetUserPreferenceToggle(key)
    old_part = app.GetUserPreferenceStringValue(template)
    part = adapter.templates.get("part")
    if not part or not Path(part).is_file() or not app.GetUserPreferenceToggle(adapter.constants.swAlwaysUseDefaultTemplates):
        raise OpFailed("STEP import requires an available default part template and silent template selection")
    if app.GetDocumentCount():
        raise OpFailed("finish open documents before a direct STEP import")
    prior = app._app.CommandInProgress
    try:
        app._app.CommandInProgress = False
        if previous:
            app.SetUserPreferenceToggle(key, False)
        if old_part != str(part):
            app.SetUserPreferenceStringValue(template, str(part))
        if Path(app.GetUserPreferenceStringValue(template)) != Path(part):
            raise OpFailed("cannot select part template")
        if app.GetUserPreferenceToggle(key):
            raise OpFailed("linked STEP import is not supported")
        yield
    finally:
        try:
            if old_part != str(part):
                app.SetUserPreferenceStringValue(template, old_part)
            if app.GetUserPreferenceStringValue(template) != old_part:
                raise OpFailed("failed to restore part template")
        finally:
            try:
                if previous:
                    app.SetUserPreferenceToggle(key, previous)
                if app.GetUserPreferenceToggle(key) != previous:
                    raise OpFailed("failed to restore 3D Interconnect")
            finally:
                app._app.CommandInProgress = prior


def _verify_import_properties(model, properties):
    """Check the saved literals and what a BOM will see in the active configuration."""
    configuration = model.ConfigurationManager.ActiveConfiguration.Name
    if not configuration:
        raise OpFailed("imported part has no active configuration")
    for scope in ("", configuration):
        manager = model.Extension.CustomPropertyManager(scope)
        names = {name.casefold(): name for name in manager.GetNames() or ()}
        for key, expected in properties.items():
            name = names.get(key.casefold())
            if name is None:
                if scope:
                    continue
                raise OpFailed(f"saved imported part is missing property {key}")
            _, raw, value, evaluated, linked = manager.Get6(name, False)
            if (raw != str(expected) or value != raw or linked
                    or (not evaluated and raw.startswith(('"', '$')))):
                raise OpFailed(f"saved imported part property {key} differs in {scope or 'document'}")
    # Templates may shadow canonical properties with localized aliases.
    effective = _properties(model, configuration)
    for name, expected in properties.items():
        key = property_key(name)
        if key in BOM_PROPERTIES and (key not in effective or effective[key][1] != str(expected)):
            raise OpFailed(f"saved imported part BOM property {name} differs in {configuration}")


def import_step_part(adapter, source, dest, properties):
    if dest.exists() or dest.parent != source.parent or dest.stem != source.stem:
        raise OpFailed("expected a fresh part path beside the matching STEP")
    app = adapter.sw
    with _direct_import(adapter):
        loaded = app.LoadFile4(str(source), "B", None, 0)
        model, *errors = loaded if isinstance(loaded, tuple) else (loaded,)
        if model is None:
            raise OpFailed(f"STEP import failed: {errors}")
        model = app.bind_interface("IModelDoc2", model)
        if app.GetDocumentCount() != 1 or model.GetType() != adapter.constants.swDocPART:
            raise OpFailed("unexpected STEP import document set")
        try:
            if any(errors):
                raise OpFailed(f"STEP import reported errors: {errors}")
            ex = adapter._executor()
            ex.model, ex.out_dir = model, dest.parent
            bodies = ex._qi(model, "PartDoc").GetBodies2(adapter.constants.swSolidBody, False) or ()
            if len(bodies) != 1:
                raise OpFailed("STEP import requires exactly one solid body")
            ex.op_set_material("company_materials", properties["Material"])
            ex.op_set_custom_properties(properties)
            ex.op_save_as(dest.stem, dest.suffix)
            if Path(model.GetPathName()).resolve() != dest.resolve() or model.GetSaveFlag():
                raise OpFailed("imported part did not save cleanly")
        finally:
            # Only the part returned by this import may be unloaded.
            app.CloseDoc(model.GetTitle())
        if app.GetDocumentCount():
            raise OpFailed("imported part is still open")
    with adapter._native_document(dest, close_after=True) as saved:
        _verify_import_properties(saved.model, properties)
    if app.GetDocumentCount():
        raise OpFailed("reopened STEP part is still open")
