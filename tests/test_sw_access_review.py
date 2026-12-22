"""Detached import, editable hole controls and saved STEP checks. No desktop calls."""
import hashlib
import json
import math
from types import SimpleNamespace

import pytest

pytest.importorskip("OCP")

from cadmcp.adapters.solidworks import access_review as review
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.learn.arc_mate import _vertical
from cadmcp.learn.port_body import _cut
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _read, _write_step


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture(scope="module")
def plate():
    stock = _box(-50, 50, -32, 32, 9, 29)
    centers = [[x, y] for x in (-21, 21) for y in (-14, 14)]
    revised = stock
    for center in centers:
        revised = _cut(revised, _vertical(center, 5, 6, 32))
    source, expected = _write_step(stock), _write_step(revised)
    return source, expected, dict(source_sha256=_digest(source), expected_sha256=_digest(expected),
                                  centers_mm=centers, diameter_mm=10, part_no="备件 P-2", title="圆孔试板",
                                  material="待核", revision="A")


def _plan(plate):
    source, expected, spec = plate
    return json.loads(json.dumps(review.compile_access_review(source, expected, **spec), allow_nan=False))


def test_access_plan_uses_real_top_and_separate_through_cuts(plate):
    plan = _plan(plate)
    assert plan["status"] == "offline_replayed" and plan["difference"]["same_solid"]
    assert not (plan["executed"] or plan["production_release"] or plan["material_verified"])
    assert plan["ignored_loose_shells"] == 0 and plan["change"]["removed"]["count"] == 4
    assert plan["change"]["removed"]["volume_mm3"] == pytest.approx(4*math.pi*25*20)
    args = {row["op"]: row["args"] for row in plan["operations"]}
    assert "set_material" not in args and args["set_custom_properties"]["properties"]["Material"] == "待核"
    assert args["sketch_on_face"]["plane_coord"] == 29 and args["sketch_on_face"]["verify_entry"]
    assert args["hole_sketch_dimensions"]["datum_uv"] == [-55, -37]
    assert args["sketch_circles"]["points"][0] == [-21, -14, 29]
    assert args["extrude_cut"]["end"] == "through_all"


def test_access_rejects_same_volume_different_pattern_and_partial_holes(plate):
    raw, expected, spec = plate
    with pytest.raises(ValueError, match="digest"):
        review.compile_access_review(raw+b" ", expected, **spec)
    with pytest.raises(ValueError, match="differs"):
        review.compile_access_review(raw, expected, **dict(spec, centers_mm=[[x+1, y] for x, y in spec["centers_mm"]]))
    with pytest.raises(ValueError, match="full-height"):
        review.compile_access_review(raw, expected, **dict(spec, centers_mm=[[49, 0]]))
    for invalid in ([[0, 0], [0, 10]], [[True, 5]], [[float("nan"), 0]], []):
        with pytest.raises(ValueError, match="centers"):
            review.compile_access_review(raw, expected, **dict(spec, centers_mm=invalid))


def test_access_strips_source_shell_only(plate):
    from OCP.BRep import BRep_Builder
    from OCP.TopAbs import TopAbs_SHELL
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS_Compound

    raw, expected, spec = plate

    def extra(data):
        builder, compound = BRep_Builder(), TopoDS_Compound()
        builder.MakeCompound(compound)
        builder.Add(compound, _read(data))
        builder.Add(compound, TopExp_Explorer(_box(-1, 1, -1, 1, 35, 40), TopAbs_SHELL).Current())
        return _write_step(compound)

    source = extra(raw)
    plan, clean, *_ = review._compile(source, expected, **dict(spec, source_sha256=_digest(source)))
    assert plan["ignored_loose_shells"] == 1 and plan["source_difference"]["same_solid"]
    assert _digest(clean) != _digest(source)
    bad = extra(expected)
    with pytest.raises(ValueError, match="solid|transfer"):
        review.compile_access_review(raw, bad, **dict(spec, expected_sha256=_digest(bad)))


def test_access_changed_plan_busy_directory_and_locked_desktop_never_attach(plate, tmp_path, monkeypatch):
    monkeypatch.setattr(review, "SolidWorksAdapter", lambda *a, **k: pytest.fail("attached"))
    monkeypatch.setattr(review, "_desktop_lock_state", lambda pid: "locked")
    plan = _plan(plate)
    args = (plan, *plate[:2], {"pid": 12}, tmp_path, {})
    with pytest.raises(ValueError, match="unlocked"):
        review.execute_access_review(*args)
    with pytest.raises(ValueError, match="plan changed"):
        review.execute_access_review(*args[:-1], {"spec_sha256": "0"*64})
    plan["operations"][5]["args"]["end"] = "blind"
    with pytest.raises(ValueError, match="plan changed"):
        review.execute_access_review(*args)
    (tmp_path / "user.txt").write_bytes(b"original")
    with pytest.raises(ValueError, match="fresh"):
        review.execute_access_review(*args)
    assert (tmp_path / "user.txt").read_bytes() == b"original"


@pytest.mark.parametrize("import_error", [0, 8])
def test_access_detached_import_restores_preferences_without_closing_dirty_part(tmp_path, import_error):
    template = tmp_path / "part.prtdot"
    template.write_bytes(b"template")
    source = tmp_path / "stock.step"
    source.write_bytes(b"detached")
    imported = []
    preferences = {"interconnect": True, "default": True}
    constants = SimpleNamespace(swDefaultTemplatePart="template", swAlwaysUseDefaultTemplates="default",
                                swMultiCAD_Enable3DInterconnect="interconnect", swDocPART=1)

    def load(filename, options, settings, errors):
        assert (filename, options, settings, errors) == (str(source), "B", None, 0)
        assert not preferences["interconnect"]
        imported.append(SimpleNamespace(GetType=lambda: 1, GetSaveFlag=lambda: True))
        return imported[0], import_error

    app = SimpleNamespace(
        _app=SimpleNamespace(CommandInProgress=False), GetDocumentCount=lambda: len(imported),
        GetUserPreferenceStringValue=lambda key: str(template), LoadFile4=load,
        GetUserPreferenceToggle=preferences.get, SetUserPreferenceToggle=preferences.__setitem__,
        bind_interface=lambda key, model: model)
    adapter = SimpleNamespace(sw=app, templates={}, constants=constants, revision="32.1")
    ex = SimpleNamespace()
    if import_error:
        with pytest.raises(ValueError, match="import failed"):
            review._import(adapter, ex, source)
    else:
        review._import(adapter, ex, source)
        assert ex.model is imported[0]
    assert preferences["interconnect"] and len(imported) == 1 and imported[0].GetSaveFlag()


def _desktop(plate, monkeypatch, fault):
    from cadmcp.adapters.solidworks import access_drawing

    raw, expected, spec = plate
    identity = dict(pid=11, started="start", revision="32.1")
    props = {}
    manager = SimpleNamespace(GetNames=lambda: list(props),
                              Get6=lambda key, cached: (2, props[key], props[key], True, False))
    cut = SimpleNamespace(IsSuppressed=lambda: False, Name="AccessHoles", GetErrorCode2=lambda: (0, False))
    dimensions = {"Hole1Diameter": 10}
    for i, (x, y) in enumerate(spec["centers_mm"], 1):
        dimensions.update({f"Hole{i}U": x+55, f"Hole{i}V": y+37})

    def parameter(name):
        d = dimensions[name.split("@")[0]]
        if ex.readonly and fault == "dimension" and name.startswith("Hole3V"):
            d += 1
        return SimpleNamespace(SystemValue=d/1000, FullName=name, DrivenState=2)

    model = SimpleNamespace(
        ConfigurationManager=SimpleNamespace(ActiveConfiguration=SimpleNamespace(Name="Main")),
        Extension=SimpleNamespace(CustomPropertyManager=lambda scope: manager, ListExternalFileReferencesCount=lambda: 0),
        ListAuxiliaryExternalFileReferencesCount=lambda: 0, GetTitle=lambda: "Test",
        GetPathName=lambda: str(ex.saved_path or ""), GetSaveFlag=lambda: ex.readonly and fault == "dirty",
        IsOpenedReadOnly=lambda: ex.readonly, FeatureByName=lambda name: cut, Parameter=parameter,
        GetBodies2=lambda kind, visible: [1] if not kind or fault == "sheet" else [])
    monkeypatch.setattr(review, "_exact_box", lambda *_: [-.05, -.032, .009, .05, .032, .029])

    def cylinders(*_):
        for i, (x, y) in enumerate(spec["centers_mm"]):
            if ex.readonly and fault == "wall" and i == 2:
                x += 1
            for _ in range(2):
                yield [x, y], [9, 29], 10, math.pi*100

    monkeypatch.setattr(review, "_cylindrical_faces", cylinders)

    def run(ops, out, label):
        for op in ops:
            if op.op == "set_custom_properties":
                props.update(op.args["properties"])
            if op.op == "save_as":
                ex.saved_path = out / (op.args["name"]+op.args["ext"])
                ex.saved_path.write_bytes(b"native")
        return dict(status="ok")

    def reopen(path, readonly, configuration):
        assert readonly and configuration == "Main" and ex.model is None
        ex.model, ex.readonly = model, True

    def export(path, fmt):
        assert fmt == "step"
        path.write_bytes(raw if not ex.readonly or fault == "old" else expected)
        if ex.readonly and fault == "substitute":
            ex.saved_path.write_bytes(b"changed")

    ex = SimpleNamespace(run=run, model=None, saved_path=None, readonly=False, sheet=None,
                         export_copy=export, op_open_document=reopen, op_verify_port_body=lambda **a: a,
                         _qi=lambda doc, kind: doc, _k=lambda key, default: default)
    closed = []
    def documents():
        if not ex.model:
            return {}
        return {path: model for path in (ex.saved_path, ex.sheet) if path}

    def draw(adapter, ex, plan, part, drawing, pdf, guard, result):
        assert ex.model is model and ex.readonly and ex.saved_path == part
        drawing.write_bytes(b"fake drawing")
        pdf.write_bytes(b"fake print")
        ex.sheet = drawing
        result.update(drawing_sha256=_digest(drawing.read_bytes()), pdf_sha256=_digest(pdf.read_bytes()))

    monkeypatch.setattr(access_drawing, "draw", draw)
    adapter = SimpleNamespace(
        _executor=lambda: ex, project_connection_identity=lambda: identity, project_host_identity=lambda: identity,
        _open_documents=documents,
        unload_generated=lambda paths: closed.extend(paths),
        sw=SimpleNamespace(CommandInProgress=False, GetDocumentCount=lambda: len(documents()) or int(ex.model is not None)))

    def attach(version, *, recovery_host):
        assert version == "2024" and recovery_host == identity
        return adapter

    monkeypatch.setattr(review, "SolidWorksAdapter", attach)
    monkeypatch.setattr(review, "_import", lambda a, e, path: setattr(e, "model", model))
    monkeypatch.setattr(review, "_desktop_lock_state", lambda pid: "unlocked")
    monkeypatch.setattr(review, "require_headroom", lambda mb: None)
    monkeypatch.setattr(review, "cad_processes", lambda: {11: "sldworks.exe"})
    return identity, closed


@pytest.mark.parametrize(("fault", "error"), [
    ("", None), ("dimension", "dimension"), ("sheet", "sheet bodies"), ("dirty", "isolation"),
    ("wall", "native access wall"), ("old", "differs"), ("substitute", "changed access review file")])
def test_access_single_session_cold_export(plate, monkeypatch, tmp_path, fault, error):
    identity, closed = _desktop(plate, monkeypatch, fault)
    plan, result = _plan(plate), {}
    args = (plan, *plate[:2], identity, tmp_path, result)
    if error:
        with pytest.raises((OpFailed, ValueError), match=error):
            review.execute_access_review(*args)
        assert not result.get("released") and not result.get("executed")
        assert len(closed) == int(fault != "sheet")
    else:
        review.execute_access_review(*args)
        assert result["released"] and result["executed"] and not result["production_release"]
        assert closed == [tmp_path / plan["files"][i] for i in (0, 2, 0)]
        assert len(result["access_readback"]["dimensions"]) == 9
        assert len(result["access_readback"]["holes"]) == 4
        assert result["step_readback"]["sha256"] == _digest(plate[1])
        assert result["import_readback"]["sha256"] == _digest(plate[0])
