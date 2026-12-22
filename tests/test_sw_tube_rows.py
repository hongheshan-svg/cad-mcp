"""Equal-pitch tube drawing rows survive reopening only while every hole still matches."""
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.adapters.native import NativeOp
from cadmcp.adapters.solidworks.compile import SW_VIEW
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.adapters.solidworks.hole_note_print import replay_tube_notes
from cadmcp.adapters.solidworks.tube_drawing import MARKER, verify_saved
from cadmcp.detailing import FACE_N3
from test_sw_tube_drawing import drawing
from test_sw_tube_ops import args, tube


def compiled(face="front", horizontal=False):
    spec = tube()
    pocket, row, _ = spec.features
    row.face = face
    row.size = 4.2
    row.positions = [(x, 120) for x in (-10, 0, 10)] if horizontal else [(5, z) for z in (100, 700, 1300)]
    spec.features = [pocket, row]
    _, _, ops = drawing(spec)
    pitch, = [a for a in args(ops, "overall_dimension") if a.get("pitch")]
    recipe, = args(ops, "record_tube_rows")
    return pitch, recipe["recipe"]


@pytest.mark.parametrize("face", ["front", "back", "left", "right"])
def test_horizontal_row_uses_projected_order_and_model_entry_side(face):
    pitch, recipe = compiled(face, horizontal=True)
    axis = 0 if face in ("left", "right") else 1
    normal = FACE_N3[face]
    a, b = pitch["tube_rims"]
    assert a["axis"] == b["axis"] == list(normal)
    assert a["center_mm"][axis] == b["center_mm"][axis] == normal[axis]*25
    sign = -1 if face in ("back", "left") else 1
    assert [rim["center_mm"][1-axis] for rim in (a, b)] == [-10*sign, 10*sign]
    assert len(recipe["rows"]["Near"]["centers"]) == 3


def edge(point, axis, radius=2.1):
    curve = SimpleNamespace(IsCircle=lambda: True, CircleParams=[*(x/1000 for x in point), *axis, radius/1000])
    return SimpleNamespace(GetCurve=lambda: curve)


def native(face="front"):
    pitch, recipe = compiled(face)
    normal = FACE_N3[face]
    pts = recipe["rows"]["Near"]["centers"]
    outer = [edge(p, normal) for p in pts]
    inner = [edge([x-4*n for x, n in zip(p, normal)], [-n for n in normal]) for p in pts]
    edges = [*outer, *inner, edge([20, 20, 1550], [0, 0, 1], 5)]
    witnesses = [outer[-1], outer[0]]
    ann = SimpleNamespace(GetAttachedEntityTypes=lambda: (1, 1), GetAttachedEntities3=lambda: witnesses,
                          IsDangling=lambda: False)
    display = SimpleNamespace(Type2=12, GetAnnotation=lambda: ann,
                              GetText=lambda k: pitch["prefix"] if k == 1 else pitch["suffix"])
    props = {}
    manager = SimpleNamespace(GetNames=lambda: list(props), Get6=lambda k, _: (2, props[k], props[k], True, False))
    configuration = SimpleNamespace(Name="As built")
    doc = SimpleNamespace(GetBodies2=lambda *_: [SimpleNamespace(GetEdges=lambda: edges)],
                          GetPathName=lambda: str(Path.cwd() / "Tube.SLDPRT"),
                          ConfigurationManager=SimpleNamespace(ActiveConfiguration=configuration))
    views = {}
    for role in dict.fromkeys(("front", "top", face)):
        name, angle = SW_VIEW[role]
        views[role] = SimpleNamespace(GetOrientationName=lambda name=name: name, Angle=math.radians(angle),
                                      ReferencedDocument=doc, ReferencedConfiguration=configuration.Name,
                                      GetDisplayDimensions=lambda: [display])
    view = views[face]
    ex = SwExecutor.__new__(SwExecutor)
    ex.model = SimpleNamespace(Extension=SimpleNamespace(CustomPropertyManager=lambda _: manager),
                               GetViews=lambda: [[object(), *views.values()]])
    ex.readback = {}
    ex._qi = lambda obj, _: obj
    ex._k = lambda _, fallback: fallback
    ex._native_view_dimension = lambda *_: dict(kind="linear", nominal=True, associative=True, value_mm=1200)
    ex.op_set_custom_properties = props.update
    ex.op_record_tube_rows(recipe)
    assert verify_saved(ex) == recipe["notes"]
    return SimpleNamespace(ex=ex, props=props, display=display, edges=edges, witnesses=witnesses, view=view,
                           recipe=recipe, pitch=pitch, views=views, doc=doc, manager=manager)


@pytest.mark.parametrize("face", ["front", "back", "left", "right"])
def test_refresh_rechecks_unlabelled_middle_hole_on_each_wall(face):
    data = native(face)
    data.ex.readback.clear()  # a later export has no in-memory generation evidence
    assert verify_saved(data.ex) == data.recipe["notes"]
    for index in (1, 4):
        data.edges[index].GetCurve().CircleParams[2] += .001
    # Unchanged end-to-end distance and pitch text, but middle hole moved 1 mm.
    with pytest.raises(OpFailed, match="tube wall rim"):
        data.ex.op_verify_plate_drawing()


@pytest.mark.parametrize("fault", ["lost", "metadata", "missing", "extra", "diameter", "inner", "view", "witness", "text"])
def test_saved_tube_requires_native_holes_and_associative_pitch(fault):
    data = native("back")
    if fault == "lost":
        data.props.clear()
    else:
        data.ex.readback.clear()
    if fault == "metadata":
        data.props[MARKER] = "{}"
    elif fault == "missing":
        data.edges.pop(1)
    elif fault == "extra":
        data.edges.append(edge((5, 25, 400), [0, 1, 0]))
    elif fault == "diameter":
        data.edges[1].GetCurve().CircleParams[-1] += .0005
    elif fault == "inner":
        data.edges[4].GetCurve().CircleParams[1] += .001
    elif fault == "view":
        data.view.Angle = 0
    elif fault == "witness":
        data.witnesses[1] = data.edges[3]
    elif fault == "text":
        data.pitch["prefix"] = "3×400(="
    with pytest.raises(OpFailed):
        verify_saved(data.ex)


def test_later_pdf_export_rebinds_renamed_note_but_rejects_the_inner_edge():
    data = native()
    data.ex.readback.clear()
    notes = verify_saved(data.ex)
    note, = notes
    row = dict(view="V_new", view_role=note["role"], name="N_new", text=note["text"], printed=note["text"],
               fragments=[dict(text=note["text"])], status="verified", layout_status="clear",
               leader_attached=True, leader_circle=deepcopy(note["rim"]))
    replay_tube_notes(notes, [row])
    row["leader_circle"]["center_mm"][1] += 4
    with pytest.raises(OpFailed, match="planned entry"):
        replay_tube_notes(notes, [row])


def test_pitch_execution_selects_both_physical_entries_in_order():
    data = native("left")
    ex, view = data.ex, data.view
    ex.views = {"left": view}
    view.Name = "V"
    selected, measured = [], []
    ex.model.ActivateView = lambda name: name == "V"
    ex.model.ClearSelection2 = lambda *_: selected.clear()
    ex.model.SelectionManager = SimpleNamespace(
        GetSelectedObjectCount2=lambda *_: len(selected), GetSelectedObjectType3=lambda *_: 1,
        GetSelectedObject6=lambda index, _: selected[index-1])
    view.SelectEntity = lambda entity, append: append == bool(selected) and (selected.append(entity) or True)
    data.display.GetDimension2 = lambda _: SimpleNamespace(FullName="D1@V@Tube")
    ex.model.AddVerticalDimension2 = lambda *_: measured.extend(selected) or data.display
    ex._set_dimension_affixes = lambda *_: None
    assert ex.op_overall_dimension(**data.pitch)["value_mm"] == 1200
    assert measured == [data.edges[0], data.edges[2]] and not selected


@pytest.mark.parametrize("fault", ["other_end_part", "other_front_part", "different_config", "inactive", "switched",
                                   "missing_top", "missing_configuration", "linked", "unresolved", "formula"])
def test_all_tube_views_must_share_the_saved_configuration_and_literal_recipe(fault):
    data = native("back")
    ex, views = data.ex, data.views
    raw = data.props[MARKER]
    assert json.loads(raw)["configuration"] == "As built" and "SLDPRT" not in raw
    ex.readback.clear()
    del ex._tube_source  # emulate inspecting a staged drawing in a later session
    if fault in ("other_end_part", "other_front_part"):
        other = deepcopy(data.doc)
        other.GetPathName = lambda: str(Path.cwd() / "another" / "Tube.SLDPRT")
        views["top" if fault == "other_end_part" else "front"].ReferencedDocument = other
    elif fault == "different_config":
        views["front"].ReferencedConfiguration = "Other"
    elif fault == "inactive":
        data.doc.ConfigurationManager.ActiveConfiguration.Name = "Other"
    elif fault == "switched":
        data.doc.ConfigurationManager.ActiveConfiguration.Name = "Other"
        for view in views.values():
            view.ReferencedConfiguration = "Other"
    elif fault == "missing_top":
        del views["top"]
    elif fault == "missing_configuration":
        views["top"].ReferencedConfiguration = ""
    else:
        data.manager.Get6 = lambda *_: (2, "$PRP:Other" if fault == "formula" else raw, raw,
                                       fault != "unresolved", fault == "linked")
    with pytest.raises(OpFailed):
        verify_saved(ex)


def test_previous_tube_rows_without_configuration_still_require_the_same_active_part():
    data = native("back")
    data.props[MARKER] = json.dumps(data.recipe)
    data.ex.readback.clear()
    del data.ex._tube_source
    data.doc.GetPathName = lambda: str(Path.cwd() / "staged" / "Tube.SLDPRT")
    assert verify_saved(data.ex) == data.recipe["notes"]
    data.views["back"].ReferencedConfiguration = "Other"
    with pytest.raises(OpFailed, match="configuration"):
        verify_saved(data.ex)


def test_all_views_silently_retargeted_during_save_are_rejected():
    data = native()
    data.doc.GetPathName = lambda: str(Path.cwd() / "other" / "Tube.SLDPRT")
    with pytest.raises(OpFailed, match="same saved part"):
        verify_saved(data.ex)


@pytest.mark.parametrize("fault", [None, "missing", "truncated", "switched", "pdf"])
def test_refreshed_tube_must_reopen_and_fail_closed_even_when_pdf_is_deferred(fault, tmp_path):
    data = native("back")
    ex = data.ex
    ex.log = []
    ex.readback.clear()
    ex.saved_path = tmp_path / "Tube.SLDDRW"
    ex.c = SimpleNamespace(swSaveAsOptions_Silent=1)
    ex.sw = SimpleNamespace(GetOpenDocumentByName=lambda _: None)
    ex.model.Save3 = lambda *_: (True, 0, 0)
    original = ex.model
    opened = []

    def reopen(source, readonly):
        assert ex.model is None and readonly and source == str(ex.saved_path)
        opened.append(source)
        ex.model = original
        if fault == "missing":
            data.props.clear()
        elif fault == "truncated":
            data.props[MARKER] = data.props[MARKER][:-1]
        elif fault == "switched":
            data.doc.ConfigurationManager.ActiveConfiguration.Name = "Stale"

    def failed_export(**kwargs):
        raise OpFailed("tube wall note changed in PDF")

    ex.op_close_document = lambda: setattr(ex, "model", None)
    ex.op_open_document = reopen
    ex.op_export = failed_export
    verify_saved(ex)
    ops = [NativeOp("save_document")]
    if fault == "pdf":
        ops.append(NativeOp("export", {"format": "pdf"}))
    outcome = ex.run(ops, tmp_path, "refreshed")
    assert opened == [str(ex.saved_path)]
    assert outcome["status"] == ("errors" if fault else "ok")
    if fault:
        assert outcome["log"][-1]["error"].startswith("OpFailed:")


@pytest.mark.parametrize("fault", [None, "fallback", "configuration", "middle", "metadata", "replaced",
                                   "during_check", "fallback_replaced", "null_notes", "no_callouts_middle"])
def test_tube_pdf_publish_rechecks_the_part_and_inspected_bytes(tmp_path, monkeypatch, fault):
    from cadmcp.pdf_delivery import HoleNotePrintError

    data = native("back")
    ex = data.ex
    if fault in ("null_notes", "no_callouts_middle"):
        ex.readback.clear()
        data.recipe["notes"] = None if fault == "null_notes" else []
        data.props[MARKER] = json.dumps(data.recipe)
    ex.saved_path = tmp_path / "Tube.SLDDRW"
    ex.c = SimpleNamespace(swSaveAsOptions_Silent=1, swSaveAsOptions_Copy=2)
    dest = tmp_path / "Tube.pdf"
    dest.write_bytes(b"prior PDF")
    printed = b"%PDF-1.7\ndirect\n%%EOF\n"
    retry = b"%PDF-1.7\nretry\n%%EOF\n"
    stale = b"%PDF-1.7\nstale\n%%EOF\n"
    outputs = []

    def save(path, *_):
        outputs.append(Path(path))
        outputs[-1].write_bytes(printed)
        if fault == "configuration":
            data.doc.ConfigurationManager.ActiveConfiguration.Name = "Other"
        elif fault in ("middle", "no_callouts_middle"):
            data.edges[1].GetCurve().CircleParams[2] += .001
        elif fault == "metadata":
            data.props.clear()
        return 0

    def check(path, notes):
        if not notes:
            return []
        note, = notes
        if fault in ("fallback", "fallback_replaced") and path == outputs[-1]:
            raise HoleNotePrintError([dict(page=1, view="V", name="N", status="missing")])
        if fault in ("during_check", "fallback_replaced"):
            path.write_bytes(stale)
        return [dict(view="V", view_role=note["role"], name="N", text=note["text"], printed=note["text"],
                     fragments=[dict(text=note["text"])], status="verified", layout_status="clear",
                     leader_attached=True, leader_circle=deepcopy(note["rim"]))]

    def technical():
        if fault == "replaced":
            outputs[-1].write_bytes(stale)
        return ()

    ex.model.SaveAs3 = save
    ex._print_drawing_pdf = lambda path: path.write_bytes(retry)
    ex.drawing_technical_notes = technical
    ex.drawing_title_metadata_cells = ex.drawing_title_treatment_cells = lambda: ()
    ex.drawing_shaft_bore_depths = ex.drawing_pocket_floor_finishes = lambda: ()
    ex._saved_broken_tube_print_plan = lambda: None
    ex.drawing_hole_notes = lambda: data.recipe["notes"]
    monkeypatch.setattr("cadmcp.adapters.solidworks.executor.verify_hole_note_print", check)
    monkeypatch.setattr("cadmcp.adapters.solidworks.section_floor_dimension.read", lambda *a, **kw: [])
    monkeypatch.setattr("cadmcp.adapters.solidworks.shaft_diameter_tolerance.read", lambda *a, **kw: [])
    if fault in (None, "fallback"):
        report = ex.export_copy(dest, "pdf", inspect_notes=True)
        assert dest.read_bytes() == (retry if fault else printed)
        assert report["sha256"] == hashlib.sha256(dest.read_bytes()).hexdigest()
    else:
        with pytest.raises(OpFailed):
            ex.export_copy(dest, "pdf", inspect_notes=True)
        assert dest.read_bytes() == b"prior PDF"
    assert list(tmp_path.iterdir()) == [dest]
