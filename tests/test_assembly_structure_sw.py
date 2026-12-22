from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.solidworks.structure import read_drawing_views, read_loaded_structure


def test_derived_view_has_its_own_configuration(tmp_path):
    model = tmp_path / "Plate.SLDPRT"
    doc = Obj(GetPathName=lambda: str(model), GetConfigurationNames=lambda: ["machined", "welded"],
              GetSaveFlag=lambda: False)
    front = Obj(Name="front", ReferencedDocument=doc, ReferencedConfiguration="machined")
    cut = Obj(Name="A-A", ReferencedDocument=doc, ReferencedConfiguration="welded")
    drawing = Obj(GetSheetNames=lambda: ["page"], GetSaveFlag=lambda: False,
                  GetViews=lambda: [[Obj(GetName2=lambda: "page"), front, cut]])
    ex = Obj(model=drawing, _qi=lambda obj, interface: obj)
    result = read_drawing_views(ex, model, set())
    assert [v["configuration"] for v in result["views"]] == ["machined", "welded"]
    cut.ReferencedConfiguration = "missing"
    with pytest.raises(ValueError, match="missing configuration"):
        read_drawing_views(ex, model, set())
    cut.ReferencedDocument = None
    with pytest.raises(ValueError, match="missing referenced model"):
        read_drawing_views(ex, model, set())


def survey(tmp_path):
    root = tmp_path / "Base.SLDASM"
    leaf = tmp_path / "Plug.SLDPRT"
    body = Obj(GetSaveFlag=lambda: False, GetPathName=lambda: str(leaf))
    c = Obj(Name2="Plug-1", ReferencedConfiguration="A", IsSuppressed=lambda: False,
            GetSuppression2=lambda: 2, GetModelDoc2=lambda: body, GetPathName=lambda: str(leaf),
            Transform2=Obj(ArrayData=[0., 1., 0., -1., 0., 0., 0., 0., 1., .03, -.005, 0., 1.]))
    off = Obj(Name2="Plug-2", GetSuppression2=lambda: 0, IsSuppressed=lambda: True)
    model = Obj(GetLightWeightComponentCount=lambda: 0, GetPathName=lambda: str(root),
                GetSaveFlag=lambda: False, GetComponents=lambda top: [] if top else [c, off],
                ConfigurationManager=Obj(ActiveConfiguration=Obj(Name="A")))
    ex = Obj(model=model, _qi=lambda obj, interface: obj)
    return ex, root, leaf, c, body


def test_survey_places_temporary_bodies_in_root_and_converts_mm(tmp_path, monkeypatch):
    from cadmcp.adapters.solidworks import interference_check, plate

    ex, root, leaf, c, _ = survey(tmp_path)
    c.IsHidden = lambda _: True
    monkeypatch.setattr(interference_check, "component_solids", lambda ex, comp: [1, 2] if comp is c else [])
    monkeypatch.setattr(interference_check, "placed_solid", lambda ex, comp, body: body + 1)
    monkeypatch.setattr(plate, "_exact_box", lambda ex, solid: [-.04, 0, .03, .01, .02, solid/10])
    assert "part_bounds_mm" not in read_loaded_structure(ex, root, {leaf})
    result = read_loaded_structure(ex, root, {leaf}, solid_bounds=True)
    assert result["part_bounds_mm"] == {"Plug-1": [[-40, 0, 30, 10, 20, 200], [-40, 0, 30, 10, 20, 300]]}
    monkeypatch.setattr(plate, "_exact_box", lambda ex, solid: [0] * 6)
    with pytest.raises(ValueError, match="invalid assembly bounds"):
        read_loaded_structure(ex, root, {leaf}, solid_bounds=True)


def test_sw_readback_uses_loaded_model_config_and_mm(tmp_path):
    ex, root, leaf, c, body = survey(tmp_path)
    result = read_loaded_structure(ex, root, {leaf})
    assert result["native"][0]["path"] == [] and result["suppressed"] == [["Plug-2"]]
    row, = result["locations"]
    assert row["path"] == ["Plug-1"] and row["definition"] == f"{leaf}|A"
    assert row["matrix_mm"] == [[0, -1, 0, 30], [1, 0, 0, -5], [0, 0, 1, 0], [0, 0, 0, 1]]


@pytest.mark.parametrize("failure", ["root", "dirty", "redirect", "outside", "unresolved", "suppression",
                                      "scaled", "mirror", "orphan", "duplicate", "config"])
def test_sw_readback_rejects_incomplete_evidence(tmp_path, failure):
    ex, root, leaf, c, body = survey(tmp_path)
    allowed = {leaf}
    if failure == "root":
        ex.model.GetSaveFlag = lambda: True
    elif failure == "dirty":
        body.GetSaveFlag = lambda: True
    elif failure == "redirect":
        body.GetPathName = lambda: str(tmp_path / "outside.SLDPRT")
    elif failure == "outside":
        allowed.clear()
    elif failure == "unresolved":
        c.GetSuppression2 = lambda: 1
    elif failure == "suppression":
        c.IsSuppressed = lambda: True
    elif failure == "scaled":
        c.Transform2.ArrayData[12] = .01
    elif failure == "mirror":
        c.Transform2.ArrayData[8] = -1
    elif failure == "orphan":
        c.Name2 = "Parent/Plug"
    elif failure == "duplicate":
        ex.model.GetComponents = lambda top: [c, c]
    elif failure == "config":
        c.ReferencedConfiguration = ""
    with pytest.raises(ValueError):
        read_loaded_structure(ex, root, allowed)


def test_referenced_only_reports_dirty_subassembly_and_never_accepts_dirty_parts(tmp_path):
    ex, root, leaf, c, body = survey(tmp_path)
    body.GetSaveFlag = lambda: True
    with pytest.raises(ValueError, match="unsaved reference"):
        read_loaded_structure(ex, root, {leaf}, referenced=ex.model)
    sub = tmp_path / "Module.SLDASM"
    c.GetPathName = body.GetPathName = lambda: str(sub)
    with pytest.raises(ValueError, match="unsaved reference"):
        read_loaded_structure(ex, root, {sub})
    loaded = read_loaded_structure(ex, root, {sub}, referenced=ex.model)
    assert loaded["subassembly_save_flags"] == [[c.Name2]]
    with pytest.raises(ValueError, match="unexpected component"):
        read_loaded_structure(ex, root, {leaf}, referenced=ex.model)
