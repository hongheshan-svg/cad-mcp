from types import SimpleNamespace

import pytest

from cadmcp.hex_trial import compare_import
from test_fastener_step import source


def test_reverse_volume_conflict_is_not_a_match(monkeypatch):
    from cadmcp.learn import step_pair

    monkeypatch.setattr(step_pair, "_volume", lambda shape: 100.)
    monkeypatch.setattr(step_pair, "_common", lambda a, b: 100. if a == "source" else 100.003)
    check = compare_import("source", "back")
    assert not check["matched"]
    assert check["reverse_common_mm3"] == 100.003 and check["common_mm3"] == 100.


def test_import_restores_preferences_even_when_import_fails(tmp_path):
    from cadmcp.adapters.solidworks.step_part import _direct_import

    template = tmp_path/"template.prtdot"
    template.touch()
    prefs = {1: True, 2: "original", 3: True}

    def set_template(key, value):
        prefs[key] = value
        return True

    app = SimpleNamespace(GetUserPreferenceToggle=prefs.get, SetUserPreferenceToggle=prefs.__setitem__,
                          GetUserPreferenceStringValue=prefs.get, SetUserPreferenceStringValue=set_template,
                          _app=SimpleNamespace(CommandInProgress=True), GetDocumentCount=lambda: 0)
    constants = SimpleNamespace(swMultiCAD_Enable3DInterconnect=1, swDefaultTemplatePart=2,
                                swAlwaysUseDefaultTemplates=3)
    adapter = SimpleNamespace(sw=app, constants=constants, templates={"part": str(template)})
    with pytest.raises(ValueError, match="import error"):
        with _direct_import(adapter):
            assert not prefs[1] and prefs[2] == str(template)
            raise ValueError("import error")
    assert prefs[1] and prefs[2] == "original" and app._app.CommandInProgress
