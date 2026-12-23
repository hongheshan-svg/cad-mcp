"""Regression coverage for untyped objects returned by real SolidWorks COM arrays."""
import math
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.adapters.solidworks.plate import _cylindrical_faces
from cadmcp.adapters.solidworks.shaft import _cylinders


@pytest.mark.parametrize("holes_via", ["cut", "wizard"])
def test_clearance_hole_callout_anchors_to_the_projected_rim(holes_via):
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part

    part = resolve_part(PartSpec.model_validate({
        "name": "Fixture", "part_no": "FX-201", "title": "Sensor mount", "material": "AL6061",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 84, "height": 62}, "thickness": 9},
        "features": [{"feature": "hole", "name": "BaseBolts", "type": "clearance", "size": "M5",
                      "depth": "through", "positions": [[-33, 22], [33, 22]]}],
    }))
    plan = plan_part_drawing(DrawingSpec(model="Fixture", projection="third_angle"), part)
    callout, = [dim for dim in plan.dims if dim.kind == "callout" and dim.ref == "BaseBolts"]
    op, = [op for op in compile_drawing(plan, "Fixture.SLDPRT", holes_via=holes_via)
           if op.op in {"leader_note", "through_hole_diameter"} and op.args["ref"] == "BaseBolts"]
    anchor = callout.extra["label"]["anchor"]
    scale = next(view.scale for view in plan.views if view.type == callout.view)
    assert op.args["anchor"] == pytest.approx([anchor[0], anchor[1] + 2.75 * scale])
    if holes_via == "cut":
        assert op.op == "through_hole_diameter" and op.args["diameter"] == 5.5 and op.args["prefix"] == "2×"
    else:
        assert op.op == "leader_note" and "2×" in op.args["text"] and "5.5 通" in op.args["text"]


@pytest.mark.parametrize("insertion", [(True,), (False, True), (False, False)])
def test_reference_axis_resolves_new_feature_after_boolean_insert(insertion):
    feature = SimpleNamespace(Name="Axis1", GetTypeName2=lambda: "RefAxis")
    results = iter(insertion)
    planes = []
    model = SimpleNamespace(Extension=SimpleNamespace(SelectByRay=lambda *_: True),
                            ClearSelection2=lambda *_: None, InsertAxis2=lambda _: next(results),
                            FeatureByPositionReverse=lambda _: feature)
    ex = SimpleNamespace(model=model, c=SimpleNamespace(swSelFACES=2), features={}, readback={},
                         _close_sketch=lambda: None, _main_axis=lambda _: 2, _qi=lambda obj, _: obj,
                         _make_offset_plane=lambda axis, *_: planes.append(axis) or
                         SimpleNamespace(Select2=lambda *_: True))

    if not insertion[-1]:
        with pytest.raises(OpFailed, match="InsertAxis2 failed"):
            SwExecutor.op_ref_axis(ex, "AX_Main", (0., 0., 0.), (0., 0., 1.))
        assert not ex.features
    else:
        SwExecutor.op_ref_axis(ex, "AX_Main", (0., 0., 0.), (0., 0., 1.))
        assert (feature.Name, ex.features["AX_Main"], ex.readback["named_refs"]) == ("AX_Main", feature, ["AX_Main"])
    assert planes == ([0, 1] if len(insertion) > 1 else [])


def test_sw_offset_rectangle_disables_snapping_while_placing_center():
    manager = SimpleNamespace(AddToDB=False)
    ex = SimpleNamespace(model=SimpleNamespace(SketchManager=manager), sketch_ctx={"face": "bottom"},
                         _sk=lambda xy: tuple(value * .001 for value in xy))

    def create_rectangle(left, top, z, right, bottom, corner_z):
        assert manager.AddToDB
        assert (left, top, z, right, bottom, corner_z) == pytest.approx((-.0355, .014, 0., .0355, -.0135, 0.))
        return [1, 2, 3, 4]

    manager.CreateCornerRectangle = create_rectangle
    assert SwExecutor.op_sketch_center_rectangle(ex, "Relief", (0., .25), 71., 27.5) == {"segments": 4}
    assert manager.AddToDB is False


def test_sheet_weight_shrinks_only_until_its_extent_fits_one_line(monkeypatch):
    from cadmcp.adapters.solidworks import sheet_format

    style = SimpleNamespace(CharHeight=.0023)
    changed = []
    annotation = SimpleNamespace(GetTextFormat=lambda _: style)
    note = SimpleNamespace(
        PropertyLinkedText='$PRP:"Weight"',
        GetText=lambda: "0.125 kg",
        GetAnnotation=lambda: annotation,
        GetExtent=lambda: (0., 0., 0., .01, .00534 if style.CharHeight > .002 else .00234, 0.),
    )
    drawing = SimpleNamespace(
        EditTemplate=lambda: None, EditSheet=lambda: None, GraphicsRedraw2=lambda: None,
        GetFirstView=lambda: SimpleNamespace(GetFirstNote=lambda: note),
    )

    def set_font(ex, target, height):
        assert target is annotation
        changed.append(height)
        style.CharHeight = height

    monkeypatch.setattr(sheet_format, "set_font", set_font)
    result = sheet_format.fit_weight(SimpleNamespace(model=drawing), "0.125 kg")

    assert changed == pytest.approx([.0022, .0020])
    assert result == {"text": "0.125 kg", "height_mm": 2., "text_extent_height_mm": 2.34}


def test_s45c_uses_its_own_native_material_card_and_nominal_density():
    from xml.etree import ElementTree

    from cadmcp.adapters.solidworks.adapter import DEFAULT_MATERIAL_MAP
    from cadmcp.learn.textmine import normalize_material
    from cadmcp.materials import density

    catalog, name = DEFAULT_MATERIAL_MAP["S45C"]
    card = ElementTree.parse(catalog).find(f".//material[@name='{name}']")
    assert card is not None and name == normalize_material("S45C") == "S45C"
    assert normalize_material("45#") == "45#"
    value = card.find("physicalproperties/DENS")
    assert value is not None and float(value.get("value")) == density("S45C") == 7850


def test_custom_material_failure_restores_the_material_search_locations(tmp_path):
    from cadmcp.adapters.native import NativeOp

    catalog = tmp_path / "workshop.sldmat"
    catalog.touch()
    previous = str(tmp_path / "existing")
    history = [previous]
    ex = SwExecutor.__new__(SwExecutor)
    ex.c = SimpleNamespace(swFileLocationsMaterialDatabases=28)
    ex.sw = SimpleNamespace(GetUserPreferenceStringValue=lambda _: history[-1],
                             SetUserPreferenceStringValue=lambda _, value: history.append(value) or True)
    ex.model = SimpleNamespace(SetMaterialPropertyName2=lambda *_: None,
                               GetMaterialPropertyName2=lambda *_: ("", ""))
    ex.material_map = {"S45C": (str(catalog), "S45C")}
    ex.log = []
    ex.op_save_as = lambda **_: pytest.fail("a part with a failed material binding was saved")

    result = ex.run([NativeOp("set_material", {"database": "company_materials", "name": "S45C"}),
                     NativeOp("save_as", {"name": "coupon", "ext": ".SLDPRT"})], tmp_path, "material")

    assert result["status"] == "errors" and "not found" in result["log"][0]["error"]
    assert history == [previous, f"{previous};{tmp_path}", previous]


def test_explicit_part_density_drives_a_native_material_card_and_mass_check():
    from cadmcp.adapters.solidworks.compile import compile_part
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part

    spec = PartSpec.model_validate({
        "name": "Plate", "part_no": "PL-1", "title": "Plate", "material": "S45C", "material_density_kg_m3": 7777,
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 60, "height": 40}, "thickness": 8},
    })
    part = resolve_part(spec)
    assert part.density == 7777 and part.mass_kg == pytest.approx(.1493184)
    operations = compile_part(spec, part)
    material, = [operation.args for operation in operations if operation.op == "set_material"]
    measurement, = [operation.args for operation in operations if operation.op == "measure_mass"]
    assert material["name"] == "S45C" and material["density_kg_m3"] == 7777
    assert measurement["expect_material"] == "S45C" and measurement["expect_density_kg_m3"] == 7777


def test_explicit_native_density_uses_distinct_material_cards_and_restores_preferences(tmp_path):
    from xml.etree import ElementTree

    ex = SwExecutor.__new__(SwExecutor)
    ex.out_dir = tmp_path
    ex.c = SimpleNamespace(swFileLocationsMaterialDatabases=28)
    locations, catalogs = [""], []
    ex.sw = SimpleNamespace(GetUserPreferenceStringValue=lambda _: locations[-1],
                            SetUserPreferenceStringValue=lambda _, value: locations.append(value) or True)

    def apply_material(_, file, name):
        catalog = Path(file)
        assert locations[-1] == str(catalog.parent)
        density = ElementTree.parse(catalog).find(f".//material[@name='{name}']/physicalproperties/DENS")
        catalogs.append((catalog, float(density.get("value"))))

    ex.model = SimpleNamespace(SetMaterialPropertyName2=apply_material,
                               GetMaterialPropertyName2=lambda *_: ("S45C", catalogs[-1][0].stem))

    for value in (7777, 7666):
        assert ex.op_set_material("", "S45C", density_kg_m3=value) == {"material": "S45C"}

    assert catalogs[0][0].name != catalogs[1][0].name
    assert [value for _, value in catalogs] == [7777, 7666]
    assert locations[-1] == "" and not any(path.exists() for path, _ in catalogs)


def test_native_density_reads_the_material_mass_before_the_volume_and_geometry(monkeypatch):
    from cadmcp.adapters.solidworks import plate

    queries = []

    class MassProperties:
        @property
        def Mass(self):
            queries.append("mass")
            return .1493184

        @property
        def Volume(self):
            queries.append("volume")
            return .0000192

    def get_box(_):
        queries.append("geometry")
        return (0, 0, 0, .06, .04, .008)

    ex = SwExecutor.__new__(SwExecutor)
    ex.saved_path = Path("Plate.SLDPRT")
    ex.model = SimpleNamespace(
        GetTitle=lambda: "Plate.SLDPRT",
        Extension=SimpleNamespace(CreateMassProperty=MassProperties),
        GetPartBox=get_box,
        GetMaterialPropertyName2=lambda *_: ("S45C", "Material Database"),
        FirstFeature=lambda: None,
    )
    ex._qi = lambda obj, _: obj
    ex.op_verify_shaft = lambda: {}
    monkeypatch.setattr(plate, "read", lambda *_args, **_kwargs: {})

    native = ex.read_native_document()

    assert queries == ["mass", "volume", "geometry"]
    assert native["mass_kg"] == pytest.approx(.1493184)
    assert native["density_kg_m3"] == pytest.approx(7777)


def test_assembly_outline_picks_follow_visible_profile_at_actual_view_scale():
    from cadmcp.adapters.solidworks.assembly_drawing import _outline_pick_candidates

    # The plan's center-line picks miss the displayed forms at both extremes.
    lines = [[(50.,57.), (50.,61.), (54.,65.)], [(76.,65.), (80.,69.), (80.,73.)]]
    segments = [segment for line in lines for segment in zip(line, line[1:])]
    planned = [(50.,65.),(80.,65.)]
    left, right = _outline_pick_candidates(segments, .5, 0, 60., planned)
    assert left[0] == (50.,61.) and right[0] == (80.,69.)
    assert _outline_pick_candidates(segments, .5, 0, 56., planned) == ((), ())


def test_assembly_span_uses_outer_arcs_and_requires_both_selected_occurrences():
    from cadmcp.adapters.solidworks.assembly_drawing import _try_outline_arcs

    conditions = {1:1, 2:1}
    def edge(name):
        occurrence = SimpleNamespace(Name2=name, GetPathName=lambda: "D:/test/handle.SLDPRT",
                                     ReferencedConfiguration="Default")
        return SimpleNamespace(GetComponent=lambda: occurrence)

    dim = SimpleNamespace(GetArcEndCondition=conditions.get,
                          SetArcEndCondition=lambda index, condition: conditions.__setitem__(index, condition) or 0)
    annotation = SimpleNamespace(GetAttachedEntityTypes=lambda: (1,1))
    display = SimpleNamespace(GetAnnotation=lambda: annotation, GetDimension2=lambda _: dim)
    ex = SimpleNamespace(_qi=lambda obj, _: obj, _k=lambda _, default: default, pythoncom=SimpleNamespace(),
                         _native_view_dimension=lambda *_: {"kind":"linear", "nominal":True,
                              "value_mm":184. if tuple(conditions.values()) == (3,3) else 174.},
                         _native_annotation_targets=lambda _: (edge("Handle-1"),edge("Handle-2")))
    owners = [(name,"D:/test/handle.SLDPRT","Default") for name in ("Handle-1","Handle-2")]
    assert _try_outline_arcs(ex, object(), display, 184., owners)
    assert not _try_outline_arcs(ex, object(), display, 184., [owners[0], owners[0]])


def test_assembly_span_selection_unwraps_a_drawing_component_with_missing_component_members():
    from cadmcp.adapters.solidworks.assembly_drawing import _selected_occurrence

    class NativeError(Exception):
        pass

    class DrawingComponent:
        Component = SimpleNamespace(Name2="Frame-2", GetPathName=lambda: "D:/test/frame.SLDPRT",
                                    ReferencedConfiguration="Alt")

        @property
        def Name2(self):
            raise NativeError("member not found")

    manager = SimpleNamespace(GetSelectedObjectsComponent4=lambda *_: DrawingComponent())
    ex = SimpleNamespace(model=SimpleNamespace(SelectionManager=manager), _qi=lambda obj, _: obj,
                         pythoncom=SimpleNamespace(com_error=NativeError))
    assert _selected_occurrence(ex, 1) == ("Frame-2", "D:/test/frame.SLDPRT", "Alt")


@pytest.mark.parametrize("failed", [False, True])
def test_inspection_keeps_model_directory_unchanged_and_retains_failure_diagnostics(tmp_path, monkeypatch, failed):
    from cadmcp.adapters.solidworks import adapter
    from cadmcp.errors import CadError

    model = tmp_path / "work" / "plate.SLDPRT"
    model.parent.mkdir()
    model.write_bytes(b"saved native model")
    existing = model.with_suffix(".inspect.oplog.json")
    existing.write_bytes(b"existing diagnostic")
    before = {path.name: path.read_bytes() for path in model.parent.iterdir()}
    log_dir = tmp_path / "diagnostics"
    log_dir.mkdir()
    monkeypatch.setattr(adapter, "mkdtemp", lambda **_: str(log_dir))

    def run(operations, output, name):
        assert operations[0].args["path"] == str(model)
        assert Path(output) != model.parent
        (output / f"{name}.oplog.json").write_text("native failure" if failed else "ok", encoding="utf-8")
        return {"status": "errors" if failed else "ok"}

    executor = SimpleNamespace(run=run, readback={"inspect": [{"kind": "part", "variables": []}]})
    native = adapter.SolidWorksAdapter.__new__(adapter.SolidWorksAdapter)
    monkeypatch.setattr(native, "_executor", lambda: executor)
    monkeypatch.setattr(native, "_close_opened_documents", nullcontext)
    if failed:
        with pytest.raises(CadError, match="inspect plate.SLDPRT failed") as rejected:
            native.inspect(model)
        assert str(log_dir / "plate.inspect.oplog.json") in rejected.value.hint
        assert (log_dir / "plate.inspect.oplog.json").read_text(encoding="utf-8") == "native failure"
    else:
        assert native.inspect(model) == {"kind": "part", "variables": []}
        assert not log_dir.exists()
    assert {path.name: path.read_bytes() for path in model.parent.iterdir()} == before


@pytest.mark.parametrize("file_type, external, auxiliary", [(2, 0, 0), (1, 1, 0), (1, 0, 1)])
def test_standalone_learning_does_not_read_a_referenced_or_nonpart_model(
    tmp_path, monkeypatch, file_type, external, auxiliary,
):
    from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
    from cadmcp.errors import CadError

    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    adapter.constants = SimpleNamespace(swDocPART=1)
    adapter._builds = 0
    model = SimpleNamespace(GetType=lambda: file_type,
                            Extension=SimpleNamespace(ListExternalFileReferencesCount=lambda: external),
                            ListAuxiliaryExternalFileReferencesCount=lambda: auxiliary)
    readback = {"inspect": [{"kind": "part"}]}
    ex = SimpleNamespace(model=model, readback=readback,
                         op_inspect=lambda: pytest.fail("part with unresolved eligibility was measured"))
    monkeypatch.setattr(adapter, "_recycle_if_needed", lambda: None)
    monkeypatch.setattr(adapter, "_close_opened_documents", nullcontext)
    monkeypatch.setattr(adapter, "_native_document", lambda *args, **kwargs: nullcontext(ex))

    with pytest.raises(CadError, match="original reference directory"):
        adapter.learn_survey(tmp_path / "part.SLDPRT", require_standalone_part=True)


@pytest.mark.parametrize("has_saved_parts", [True, False])
def test_empty_assembly_learning_checks_saved_references(tmp_path, monkeypatch, has_saved_parts):
    from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
    from cadmcp.errors import CadError

    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    path = tmp_path / "assembly.SLDASM"
    readback = {"inspect": [{"kind": "assembly", "components": []}]}
    ex = SimpleNamespace(saved_path=path, readback=readback, op_inspect=lambda: None,
                         native_references=lambda *, active_only: ([], []))
    deps = ("Part", str(tmp_path / "part.SLDPRT")) if has_saved_parts else ()
    adapter.sw = SimpleNamespace(GetDocumentDependencies2=lambda *_: deps)
    monkeypatch.setattr(adapter, "_recycle_if_needed", lambda: None)
    monkeypatch.setattr(adapter, "_close_opened_documents", nullcontext)
    monkeypatch.setattr(adapter, "_native_document", lambda *args, **kwargs: nullcontext(ex))
    monkeypatch.setattr(adapter, "_read_native_document", lambda _, *, assembly_references: {"kind": "assembly"})

    if has_saved_parts:
        with pytest.raises(CadError, match="saved references but no readable assembly occurrences"):
            adapter.learn_survey(path)
    else:
        _, native, _, errors = adapter.learn_survey(path)
        assert not errors and native["verified_empty_assembly"] is True


def test_view_dimension_iterator_keeps_zero_ordinates_and_forwards_properties(monkeypatch):
    from cadmcp.adapters.solidworks import adapter

    target = SimpleNamespace(name="hole", GetNext5=lambda: None)
    origin = SimpleNamespace(name="zero", GetNext5=lambda: target)
    raw = SimpleNamespace(GetFirstDisplayDimension5=lambda: origin, GetDisplayDimensions=lambda: [target])
    monkeypatch.setattr(adapter, "_bind_interface", lambda library, name, value: value)
    monkeypatch.setattr(adapter, "_AnnotatedDispatch", lambda library, name, value: value)
    view = adapter._ViewDispatch(None, raw)
    assert [dim.name for dim in view.GetDisplayDimensions()] == ["zero", "hole"]
    view.ScaleDecimal = .5
    assert raw.ScaleDecimal == .5


def test_view_dispatch_binds_callable_or_already_resolved_base_view(monkeypatch):
    from cadmcp.adapters.solidworks import adapter

    class ParentView:
        _oleobj_ = object()
        Name = "Front"

        def __call__(self):
            pytest.fail("already resolved COM view was called as a method")

    parent = ParentView()
    monkeypatch.setattr(adapter, "_bind_interface", lambda library, name, value: value)
    for member in (parent, lambda: parent):
        view = adapter._ViewDispatch(None, SimpleNamespace(GetBaseView=member))
        assert view.GetBaseView().Name == "Front"
    independent = adapter._ViewDispatch(None, SimpleNamespace(GetBaseView=None))
    assert independent.GetBaseView() is None


@pytest.mark.parametrize("attachment_types", [(1, 24), None])
def test_virtual_bend_does_not_request_a_part_entity_for_its_drawing_segment(tmp_path, attachment_types):
    ex = SwExecutor.__new__(SwExecutor)
    ex.c = SimpleNamespace(swSelEXTSKETCHSEGS=24)
    ex.pythoncom = SimpleNamespace()
    drawing_extension = object()
    ex.model = SimpleNamespace(Extension=drawing_extension)
    inspected = []

    class NativeApplication:
        def supports_interface(self, name, entity):
            inspected.append((name, entity))
            return entity == "bend"

    ex.sw = NativeApplication()
    queried = []

    def corresponding(entity):
        queried.append(entity)
        return "model-edge"

    part = tmp_path / "tray.SLDPRT"
    part_extension = SimpleNamespace(GetCorresponding2=corresponding)
    view = SimpleNamespace(IsFlatPatternView=lambda: True,
                           ReferencedDocument=SimpleNamespace(GetPathName=lambda: str(part), Extension=part_extension))
    ex._persistent_annotation_id = lambda extension, entity: "ab" if extension is part_extension else None
    annotation = SimpleNamespace(GetAttachedEntityTypes=lambda: attachment_types)
    edge, bend = ex._annotation_target_ids(view, ["edge", "bend"], annotation)
    assert "tray.SLDPRT" in edge and bend is None
    assert queried == ["edge"]
    assert inspected == ([] if attachment_types else [("ISketchSegment", "edge"), ("ISketchSegment", "bend")])


def test_bom_balloon_allows_edge_motion_but_rejects_a_manual_drag():
    from cadmcp.adapters.solidworks.plate_drawing import _note_position

    note = SimpleNamespace(IsBomBalloon=lambda: True, GetBalloonStyle=lambda: 1, GetBalloonSize=lambda: 0,
                           GetArrowHeadAtIndex=lambda _: (.036, .2085 + state.shift, .025, 1., 0., 0., .004, .001, 1.))
    ex = SimpleNamespace(_native_annotation_targets=lambda _: [object()])
    state = SimpleNamespace(position=(.076, .2225, .025), shift=0., dangling=False)
    annotation = SimpleNamespace(GetPosition=lambda: state.position, IsDangling=lambda: state.dangling,
                                 GetLeaderCount=lambda: 1, GetLeaderStyle=lambda: 6149,
                                 GetLeaderPointsAtIndex=lambda _: (.074 - state.shift / 32, .219 + state.shift, .025,
                                                                   .036, .2085 + state.shift, .025))
    before = _note_position(ex, note, annotation, resizing=True)
    state.position, state.shift = (.076, .2265, .025), .004
    assert _note_position(ex, note, annotation, resizing=True) == before
    assert _note_position(ex, note, annotation, resizing=False) == state.position

    state.position = (.077, .2265, .025)
    assert _note_position(ex, note, annotation, resizing=True) != before
    state.dangling = True
    assert _note_position(ex, note, annotation, resizing=True) == state.position


def test_revision_pdf_font_fallback_only_changes_affected_chinese_cells():
    from cadmcp.adapters.solidworks.revision import set_localized_cell_fonts

    cells = [[("说明", "Century Gothic"), ("A", "Century Gothic"), ("签名", "黑体")],
             [("隐藏字段", "Century Gothic"), ("", "Century Gothic"), ("备注", "Century Gothic")]]
    changes = []
    table = SimpleNamespace(TotalRowCount=2, TotalColumnCount=3, RowHidden=lambda row: row == 1,
                            ColumnHidden=lambda _: False, DisplayedText2=lambda row, col, _: cells[row][col][0],
                            GetCellTextFormat=lambda row, col: SimpleNamespace(TypeFaceName=cells[row][col][1]),
                            SetCellTextFormat=lambda row, col, use_doc, fmt: changes.append(
                                (row, col, use_doc, fmt.TypeFaceName)) or True)
    set_localized_cell_fonts(SimpleNamespace(_qi=lambda value, _: value), table)
    assert changes == [(0, 0, False, "宋体")]


def test_display_dimension_writes_parentheses_to_native_object(monkeypatch):
    from cadmcp.adapters.solidworks import adapter

    target = SimpleNamespace(ShowParenthesis=False)
    monkeypatch.setattr(adapter, "_bind_interface", lambda library, name, value: value)
    display = adapter._AnnotatedDispatch(None, "IDisplayDimension", target)
    display.ShowParenthesis = True
    assert target.ShowParenthesis is True
    assert adapter._AnnotatedDispatch(None, "IDisplayDimension", target).ShowParenthesis is True


def test_drawing_rejects_landscape_template_for_portrait_plan():
    sheet = SimpleNamespace(GetProperties2=lambda: (6., 12., 1., 1., 1., .297, .21, 1.), SetScale=lambda *_: None)
    model = SimpleNamespace(GetCurrentSheet=lambda: sheet)
    ex = SwExecutor.__new__(SwExecutor)
    ex.sw = SimpleNamespace(NewDocument=lambda *_: model)
    ex.c = SimpleNamespace(swDwgPapersUserDefined=12)
    ex.templates = {"drawing_A4": "gb_a4.drwdot"}
    ex.op_set_units = lambda *_: None
    with pytest.raises(OpFailed, match="297 x 210 mm.*210 x 297 mm.*sheet_format_A4"):
        ex.op_new_drawing("A4", "", 210, 297, 1, "first_angle")


def test_native_sheet_size_initializes_required_inout_doubles(monkeypatch):
    from cadmcp.adapters.solidworks import adapter

    def size(width, height):
        assert type(width) is float and width == 0.
        assert type(height) is float and height == 0.
        return 7, .210, .297

    raw = SimpleNamespace(GetSize=size)
    monkeypatch.setattr(adapter, "_bind_interface", lambda library, name, value: value)
    sheet = adapter._SheetDispatch(None, raw)
    assert sheet.GetSize() == (7, .210, .297)
    assert sheet.GetSize(0., 0.) == (7, .210, .297)


def test_table_array_binds_table_annotation_and_keeps_property_writes(monkeypatch):
    from cadmcp.adapters.solidworks import adapter

    annotation = Untyped("Annotation", SimpleNamespace(GetPosition=lambda: (.3, .05, 0.)))
    raw = SimpleNamespace(Type=2, GetAnnotation=lambda: annotation, TextFormat="original")
    table = Untyped("TableAnnotation", raw)
    view = SimpleNamespace(GetTableAnnotations=lambda: [table])
    monkeypatch.setattr(adapter, "_bind_interface", lambda library, name, value: bind(value, name[1:]))
    native, = adapter._ViewDispatch(None, view).GetTableAnnotations()
    assert native.Type == 2 and native.GetAnnotation().GetPosition() == (.3, .05, 0.)
    native.TextFormat = "updated"
    assert raw.TextFormat == "updated"


def test_plate_revision_recognizes_localized_native_view_orientations():
    from cadmcp.adapters.solidworks.plate_drawing import legacy_views
    from cadmcp.adapters.solidworks.compile import SW_VIEW

    views = [SimpleNamespace(Name="Top", GetOrientationName=lambda: "*前视", Angle=0.),
             SimpleNamespace(Name="Front", GetOrientationName=lambda: "*下视", Angle=0.),
             SimpleNamespace(Name="Iso", GetOrientationName=lambda: "*等轴测", Angle=0.)]
    sheet = [SimpleNamespace(), *views]
    ex = SimpleNamespace(model=SimpleNamespace(GetViews=lambda: [sheet]), _qi=lambda obj, _: obj)
    assert {key: value.Name for key, value in legacy_views(ex, SW_VIEW).items()} == {"top": "Top", "front": "Front", "iso": "Iso"}


@pytest.mark.parametrize("resizing", [False, True])
def test_plate_snapshot_keeps_precision_and_resize_dimension_attachments(monkeypatch, resizing):
    from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
    from cadmcp.adapters.solidworks import plate_drawing
    from cadmcp.annotation_refs import precision_annotations

    rows = [{"kind": kind, "id": kind} for kind in ("gtol", "datum", "surface_finish")]
    def readback(*, include_dimension_targets=False):
        dimension = {"name": "RD2@Front", "value_mm": 8}
        if include_dimension_targets:
            dimension["attachment_targets"] = ["top-edge", "bottom-edge"]
        return {"kind": "drawing", "dimensions": [dimension]}

    properties = SimpleNamespace(Get6=lambda *_: (0, "", "0.085 kg"))
    model = SimpleNamespace(Extension=SimpleNamespace(CustomPropertyManager=lambda _: properties))
    ex = SimpleNamespace(read_native_document=readback, model=model,
                         drawing_annotation_references=lambda *, precision_only: rows if precision_only else [])
    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    monkeypatch.setattr(adapter, "_close_opened_documents", lambda: nullcontext())
    monkeypatch.setattr(adapter, "_native_document", lambda _: nullcontext(ex))
    monkeypatch.setattr(plate_drawing, "assembly_drawing_content", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(plate_drawing, "thickness_layout", lambda *_: {})
    snapshot = adapter.capture_plate_dependent(None, resizing=resizing)
    assert snapshot.report["tolerance_frames"] == rows[:1]
    assert precision_annotations(snapshot.report) == rows
    assert ("attachment_targets" in snapshot.report["dimensions"][0]) is resizing


def test_resize_text_offset_follows_native_witness_midpoint_and_rejects_drag():
    from cadmcp.adapters.solidworks.plate_drawing import _dimension_text_position

    state = {"depth": .008, "position": (.026, .2005, 0.)}
    origin = SimpleNamespace(ArrayData=(-.04, 0., 0.))
    dimension = SimpleNamespace()
    display = SimpleNamespace(GetDimension2=lambda _: dimension)
    annotation = SimpleNamespace(GetPosition=lambda: state["position"])
    transform = object()
    view = SimpleNamespace(ModelToViewTransform=transform)

    def point(coords):
        def project(value):
            assert value is transform
            return SimpleNamespace(ArrayData=(coords[0] + .076, coords[2] + .1965, 0.))
        return SimpleNamespace(MultiplyTransform=project)

    ex = SimpleNamespace(_qi=lambda obj, _: obj, math=SimpleNamespace(CreatePoint=point))
    row = {"kind": "linear", "associative": True}

    def read():
        dimension.ReferencePoints = (origin, SimpleNamespace(ArrayData=(-.04, 0., state["depth"])))
        return _dimension_text_position(ex, view, display, row, annotation, resizing=True)

    baseline = read()
    state.update(depth=.012, position=(.026, .2025, 0.))
    assert read() == baseline
    state["position"] = (.027, .2025, 0.)
    assert read() != baseline
    state["position"] = (.026, .2035, 0.)
    assert read() != baseline
    assert _dimension_text_position(ex, view, display, row, annotation, resizing=False) == state["position"]
    del dimension.ReferencePoints
    assert _dimension_text_position(ex, view, display, row, annotation, resizing=True) == state["position"]


@pytest.mark.parametrize("conversion", ["ok", "unsupported", "failure", "unchanged"])
def test_modern_gtol_converts_new_legacy_frame_and_verifies_format(conversion):
    from cadmcp.adapters.solidworks.gtol import write_frame

    state = {"format": 1, "count": 0, "xml": "", "seeded": False}

    def convert():
        assert state["seeded"], "SW must receive persistent native values before format conversion"
        state["format"] = 2 if conversion == "ok" else 1
        return 1 if conversion == "failure" else 0

    def add_frame():
        state["count"] = 1
        return True

    def set_xml(xml):
        state["xml"] = xml
        return True

    def seed_values(index, value, secondary, *datums):
        assert index == 1 and value == "0.01" and secondary == "" and datums == ("", "", "")
        state["seeded"] = True
        return True

    frame = SimpleNamespace(SetSymbolXml=set_xml, GetSymbolXml=lambda: state["xml"])
    gtol = SimpleNamespace(GetFormat=lambda: state["format"], CanConvertFormat=lambda: conversion != "unsupported",
                           ConvertFormat=convert, GetFrameCount=lambda: state["count"], AddFrame=add_frame,
                           SetFrameSymbols2=lambda *_: None, SetFrameValues2=seed_values,
                           GetFrame=lambda _: frame)
    if conversion == "ok":
        assert write_frame(gtol, "flatness", "0.01", False, [], modern=True)["symbol"] == "IGTOL-FLAT"
    else:
        with pytest.raises(ValueError, match="could not convert"):
            write_frame(gtol, "flatness", "0.01", False, [], modern=True)
        assert not state["xml"]


def test_native_gtol_empty_datum_slots_do_not_hide_missing_or_wrong_datums():
    from decimal import Decimal
    from cadmcp.adapters.solidworks.gtol import read_frame

    def frame(datums):
        xml = ('<GtolFrame><ToleranceSymbol>IGTOL-POSI</ToleranceSymbol><ToleranceRangeInfo>'
               '<PrimaryToleranceValue>0.05</PrimaryToleranceValue><PrimaryRangeSymbol>phi</PrimaryRangeSymbol>'
               '</ToleranceRangeInfo>' + datums + '<DatumCompartment></DatumCompartment></GtolFrame>')
        return SimpleNamespace(GetFrame=lambda _: SimpleNamespace(GetSymbolXml=lambda: xml))

    assert read_frame(frame(''), modern=True) == ('IGTOL-POSI', Decimal('.05'), True, [])
    xml = '<DatumCompartment><DatumDetail><DatumLetter>A</DatumLetter></DatumDetail></DatumCompartment>'
    assert read_frame(frame(xml), modern=True)[3] == ['A']
    broken = '<DatumCompartment><DatumDetail><DatumLetter></DatumLetter></DatumDetail></DatumCompartment>'
    with pytest.raises(ValueError, match='expected one datum'):
        read_frame(frame(broken), modern=True)


class Untyped:
    def __init__(self, interface, value):
        self.interface, self.value = interface, value


def bind(value, interface):
    if isinstance(value, Untyped):
        assert interface == value.interface
        return value.value
    return value


def cylinder(x=0):
    radius, depth = .0035, .008
    edges = [Untyped("Edge", SimpleNamespace(GetCurve=lambda z=z: Untyped("Curve", SimpleNamespace(
        IsCircle=lambda: True, CircleParams=(x, 0, z, 0, 0, 1, radius))))) for z in (0, depth)]
    surface = Untyped("Surface", SimpleNamespace(IsPlane=lambda: False, IsCylinder=lambda: True,
                                                CylinderParams=(x, 0, 0, 0, 0, 1, radius)))
    owner = Untyped("Feature", SimpleNamespace(Name="Mount"))
    return Untyped("Face2", SimpleNamespace(GetSurface=lambda: surface, GetFeature=lambda: owner,
                                            GetEdges=lambda: edges, GetArea=lambda: 2 * math.pi * radius * depth))


def test_plate_reads_hole_geometry_from_untyped_com_faces():
    feature = SimpleNamespace(GetFaces=lambda: [cylinder(.025)])
    rows = list(_cylindrical_faces(SimpleNamespace(_qi=bind), feature, "Mount"))
    assert len(rows) == 1
    center, span, diameter, area = rows[0]
    assert center == pytest.approx([25, 0])
    assert span == pytest.approx([0, 8])
    assert diameter == pytest.approx(7)
    assert area == pytest.approx(math.pi * 7 * 8)


def test_shaft_reads_cylinders_from_untyped_com_bodies():
    body = Untyped("Body2", SimpleNamespace(GetFaces=lambda: [cylinder()]))
    part = Untyped("PartDoc", SimpleNamespace(GetBodies2=lambda *_: [body]))
    ex = SimpleNamespace(_qi=bind, _k=lambda _, fallback: fallback)
    rows = _cylinders(ex, part)
    assert len(rows) == 1 and rows[0] == pytest.approx((0, 8, 7))


@pytest.mark.parametrize("accept_localized", [True, False])
def test_material_mapping_retries_localized_name_and_rejects_unchanged_material(accept_localized):
    requested = []
    state = {"material": "wrong previous material"}

    def assign(_, database, material):
        requested.append(material)
        if accept_localized and material == "AISI 1045 钢，冷拔":
            state["material"] = material

    ex = SwExecutor.__new__(SwExecutor)
    ex.material_map = {"45#": ("SOLIDWORKS Materials", "AISI 1045 Steel, cold drawn")}
    ex.model = SimpleNamespace(SetMaterialPropertyName2=assign,
                               GetMaterialPropertyName2=lambda *_: (state["material"], "SOLIDWORKS Materials"))
    if accept_localized:
        assert ex.op_set_material("unused", "45#") == {"material": "AISI 1045 钢，冷拔"}
    else:
        with pytest.raises(OpFailed, match="not found"):
            ex.op_set_material("unused", "45#")
    assert requested == ["AISI 1045 Steel, cold drawn", "AISI 1045 钢，冷拔"]


@pytest.mark.parametrize("has_top", [True, False])
@pytest.mark.parametrize("hits_floor", [True, False])
def test_counterbore_selects_the_requested_plane_when_ray_passes_through_hole(has_top, hits_floor):
    selected, inserted = [], []

    def face(label, z):
        return SimpleNamespace(Normal=(0, 0, 1), GetBox=lambda: (-.04, -.025, z, .04, .025, z),
                               GetSurface=lambda: SimpleNamespace(IsPlane=lambda: True),
                               Select4=lambda *_: selected.append(label) or True)

    faces = [face("pocket_floor", .006), *([face("top", .008)] if has_top else [])]
    opposite = face("opposite", .008)
    opposite.Normal = (0, 0, -1)
    faces.insert(1, opposite)
    model = SimpleNamespace(ClearSelection2=lambda *_: None, Extension=SimpleNamespace(SelectByRay=lambda *_: hits_floor),
                            SelectionManager=SimpleNamespace(GetSelectedObject6=lambda *_: faces[0]),
                            GetBodies2=lambda *_: [SimpleNamespace(GetFaces=lambda: faces)],
                            SketchManager=SimpleNamespace(InsertSketch=lambda *_: inserted.append(True)))
    ex = SwExecutor.__new__(SwExecutor)
    ex.model, ex.c = model, SimpleNamespace(swSelFACES=2)
    ex._qi, ex._k = bind, lambda _, fallback: fallback
    ex._close_sketch = lambda: None
    ex._name_active_sketch = lambda name: {"sketch": name}
    args = ("SK_CB", "top", [25, 0, 8.5], [0, 0, -1], [-40, 40, -25, 25, 0, 8], 8)
    if has_top:
        assert ex.op_sketch_on_face(*args, verify_entry=True) == {"sketch": "SK_CB"}
        assert selected == ["top"] and inserted == [True]
    else:
        with pytest.raises(OpFailed, match="found no face for top"):
            ex.op_sketch_on_face(*args, verify_entry=True)
        assert selected == inserted == []


def test_breakout_profile_transforms_sheet_points_to_rotated_view_sketch():
    lines = []
    selected = []
    transform = object()

    def point(coords):
        def multiply(value):
            assert value is transform
            return SimpleNamespace(ArrayData=(.095 - coords[0], .2185 - coords[1], 0.))
        return SimpleNamespace(MultiplyTransform=multiply)

    def line(*coords):
        lines.append(coords)
        return SimpleNamespace(Select4=lambda *_: selected.append(True))

    ex = SwExecutor.__new__(SwExecutor)
    ex.views = {"front": SimpleNamespace(Name="Front", GetSketch=lambda: SimpleNamespace(ModelToSketchTransform=transform))}
    ex.model = SimpleNamespace(ActivateView=lambda *_: None, ClearSelection2=lambda *_: None,
                               SketchManager=SimpleNamespace(CreateLine=line),
                               CreateBreakOutSection=lambda depth: abs(depth - .018) < 1e-12)
    ex.math, ex._qi, ex.readback = SimpleNamespace(CreatePoint=point), bind, {}
    result = ex.op_broken_out_section("front", "", [[39, 185.5], [151, 185.5], [151, 251.5], [39, 251.5]], 18)
    assert result == {"segments": 4, "depth_mm": 18}
    assert lines[0] == pytest.approx((.056, .033, 0, -.056, .033, 0))
    assert lines[-1] == pytest.approx((.056, -.033, 0, .056, .033, 0))
    assert len(selected) == 4


def test_native_centerline_binds_untyped_axis_annotation_and_sketch_arrays():
    from cadmcp.adapters.solidworks.shaft_drawing import _work_axis

    annotation = Untyped("Annotation", SimpleNamespace())
    axis = Untyped("CenterLine", SimpleNamespace(GetAnnotation=lambda: annotation))
    segment = Untyped("SketchSegment", SimpleNamespace(GetLength=lambda: .086))
    sketch = Untyped("Sketch", SimpleNamespace(GetSketchSegments=lambda: [segment]))
    view = SimpleNamespace(GetCenterLines=lambda: [axis], GetCenterLineSketch=lambda: sketch, ScaleDecimal=1.)
    ex = SimpleNamespace(_qi=bind, _native_annotation_visible=lambda _: True,
                         _native_annotation_targets=lambda _: ["upper_wall", "lower_wall"])
    result = _work_axis(ex, view, 82.)
    assert result["associative"] and result["line_length_mm"] == pytest.approx(86.)


def test_projected_hole_pitch_rejects_the_same_span_at_the_wrong_height(monkeypatch):
    from cadmcp.adapters.solidworks import part_drawing_geometry as geometry

    # The side view projects along model X, with -Y to the right.
    monkeypatch.setattr(geometry, "project_model_points_mm",
                        lambda ex, view, points: [(100 - y * view.ScaleDecimal, 60 + z * view.ScaleDecimal)
                                                   for _, y, z in points])
    ex = SimpleNamespace(_qi=lambda obj, _: obj)
    view = SimpleNamespace(ScaleDecimal=1 / 3)
    dim = SimpleNamespace(ReferencePoints=[SimpleNamespace(ArrayData=(0., y, .010)) for y in (-.025, .025)])
    display = SimpleNamespace(GetDimension2=lambda _: dim)
    rims = [((-6., y, 10.), 2.75, None) for y in (-25., 25.)]
    assert geometry.projected_hole_pitch(ex, view, display, 50., rims) == [[-25., 10.], [25., 10.]]
    for point in dim.ReferencePoints:
        x, y, _ = point.ArrayData
        point.ArrayData = (x, y, .011)
    assert geometry.projected_hole_pitch(ex, view, display, 50., rims) is None


def test_slot_spacing_rejects_the_same_number_between_different_mark_arms(monkeypatch):
    from cadmcp.adapters.solidworks import slot_grid

    monkeypatch.setattr(slot_grid, "project_model_points_mm", lambda _ex, _view, points: [p[:2] for p in points])
    def arm(x, y):
        a = SimpleNamespace(X=x, Y=y - .005, Z=0.)
        b = SimpleNamespace(X=x, Y=y + .005, Z=0.)
        return SimpleNamespace(GetStartPoint2=lambda: a, GetEndPoint2=lambda: b)

    native = {"name": "RD1@Top@Test.Drawing", "kind": "linear", "value_mm": 28., "associative": True, "nominal": True}
    ex = SimpleNamespace(_qi=lambda obj, _: obj, _native_view_dimension=lambda *_: native,
                         _native_annotation_targets=lambda annotation: annotation)
    view = SimpleNamespace(Name="Top")
    display = SimpleNamespace(GetAnnotation=lambda: [arm(-.014, .015), arm(.014, .015)])
    item = {"ref": "Slots.spacing_x", "value": 28., "points": [(-14., 15., 12.), (14., 15., 12.)]}
    assert slot_grid._verify_spacing(ex, view, display, item)["value_mm"] == 28.
    display.GetAnnotation = lambda: [arm(-.014, -.015), arm(.014, -.015)]
    with pytest.raises(OpFailed, match="planned slot centers"):
        slot_grid._verify_spacing(ex, view, display, item)


def test_face_note_rejects_a_leader_retargeted_on_the_same_face(monkeypatch):
    from cadmcp.adapters.solidworks import face_notes

    monkeypatch.setattr(face_notes, "_transform_point", lambda _ex, _transform, point: point)
    point = [.040, .010, .002]
    face = SimpleNamespace(Normal=(0., 0., 1.), GetClosestPointOn=lambda *p: p)
    annotation = SimpleNamespace(GetLeaderCount=lambda: 1, GetLeaderStyle=lambda: 3,
                                 GetLeaderPointsAtIndex=lambda _: (0., 0., 0., *point))
    note = SimpleNamespace(GetAnnotation=lambda: annotation, GetText=lambda: "此面避免划伤")
    view = SimpleNamespace(Name="Isometric", ModelToViewTransform=SimpleNamespace(Inverse=lambda: None))
    ex = SimpleNamespace(_qi=lambda obj, _: obj, _k=lambda _, fallback: fallback,
                         _native_annotation_targets=lambda _: [face], _annotation_entity_types=lambda _: [2],
                         _native_annotation_visible=lambda _: True)
    binding = {"ref": "face_note_1", "id": "Note1", "point": [40., 10., 2.], "text": "此面避免划伤", "style": 3}
    assert face_notes._read_note(ex, view, note, binding)["tip_mm"] == binding["point"]
    point[0] += .001
    with pytest.raises(OpFailed, match="tip moved off its planned model point"):
        face_notes._read_note(ex, view, note, binding)


@pytest.mark.parametrize("failure", [None, "obstructed", "attachment_changed"])
def test_plate_tolerance_frame_clears_the_rebuilt_outline_with_the_same_attachment(monkeypatch, failure):
    from cadmcp.adapters.solidworks import gtol
    from cadmcp.adapters.solidworks.table_layout import PageSpace

    position = [0.108, 0.2165, 0.0]
    attachment = [0.054, 0.0, 0.016]

    def project(_ex, _view, model):
        return model[0] + 0.053, model[2] + 0.1965, 0.

    def set_position(*value):
        position[:] = value
        if failure == "attachment_changed":
            attachment[0] += 0.001
        return True

    def leader(_index):
        x, y, z = position
        return x, y - 0.0035, z, *project(None, None, attachment)

    def line(index):
        x, y, z = position
        ends = [(x, y, z), (x + .018, y, z), (x + .018, y - .007, z), (x, y - .007, z)]
        return (0., *ends[index], *ends[(index + 1) % 4]) if index < 4 else (0., *leader(0))

    native = SimpleNamespace(GetLineCount=lambda: 5, GetLineAtIndex=line, GetAttachPos=lambda: tuple(attachment))
    frame = SimpleNamespace(Visible=1, GetType=lambda: 5, GetName=lambda: "parallelism", GetSpecificAnnotation=lambda: native,
                            GetLeaderCount=lambda: 1, GetLeaderPointsAtIndex=leader, GetPosition=lambda: tuple(position),
                            SetPosition2=set_position, IsDangling=lambda: False)
    view = SimpleNamespace(Name="Front", GetAnnotations=lambda: (frame,))
    ex = SimpleNamespace(_k=lambda _name, default: default, _qi=lambda obj, _iface: obj,
                         model=SimpleNamespace(ActivateView=lambda name: name == "Front"),
                         _native_annotation_visible=lambda _: True, _native_annotation_targets=lambda _: (object(),))
    obstacle = ((.100, .214, .133, .223),) if failure == "obstructed" else ()
    monkeypatch.setattr(gtol, "read_sheet_space", lambda *_, **__: PageSpace(.420, .297, obstacle))
    monkeypatch.setattr(gtol, "_project", project)

    def refresh():
        return gtol.clear_plate_borders(ex, (view,), {"front": view}, [-40, 40, -25, 25, 0, 16])

    if failure:
        with pytest.raises(OpFailed, match="no clear space" if failure == "obstructed" else "plate attachment"):
            refresh()
    else:
        moved, = refresh()
        assert moved["clearance_mm"] == 2
        assert moved["frame_mm"] == pytest.approx([108, 214.5, 126, 221.5])
        assert attachment == [0.054, 0.0, 0.016]
        assert refresh() == []


def test_revision_can_use_the_space_above_a_shorter_native_title_grid(monkeypatch):
    from cadmcp.adapters.solidworks import table_layout

    sheet = SimpleNamespace(GetSize=lambda: (0, .297, .210))
    drawing = SimpleNamespace(GetCurrentSheet=lambda: sheet)
    executor = SimpleNamespace(model=drawing, _qi=lambda obj, _: obj)
    sheet_view = SimpleNamespace(GetFirstNote=lambda: None, GetTableAnnotations=lambda: ())
    view = SimpleNamespace(Name="Top", GetOutline=lambda: (.110, .086, .280, .198),
                           GetFirstNote=lambda: None, GetTableAnnotations=lambda: ())
    monkeypatch.setattr(table_layout, "_sheet_format_lines",
                        lambda *_: [(.135, .040, .287, .040), (.135, .010, .135, .040)])
    box = (.120, .045, .282, .077)
    space = table_layout.read(executor, (sheet_view, view), include_frame=True)
    assert space.place(box[:2], .162, .032, label="revision table") == pytest.approx(box)
    assert not space.contains((.120, .038, .282, .070))
    fallback = table_layout.read(executor, (sheet_view, view))
    assert not fallback.contains(box)


def test_table_space_keeps_a_general_surface_finish_clear():
    from cadmcp.adapters.solidworks import table_layout

    mark = SimpleNamespace(GetNext=lambda: None, GetText=lambda _: "其余", GetAnnotation=lambda: object(),
                           GetLineCount=lambda: 2, GetLineAtIndex=lambda i: (
                               0., .250, .098, 0., .248 if i == 0 else .254, .102 if i == 0 else .106, 0.),
                           GetTextCount=lambda: 1, GetTextPositionAtIndex=lambda _: (.241, .098, 0.),
                           GetTextHeightAtIndex=lambda _: .00255, GetTextAtIndex=lambda _: "其余")
    sheet = SimpleNamespace(GetSize=lambda: (0, .297, .210))
    drawing = SimpleNamespace(GetCurrentSheet=lambda: sheet)
    executor = SimpleNamespace(model=drawing, _qi=lambda obj, _: obj,
                               _k=lambda _, default: default, _native_annotation_visible=lambda _: True)
    view = SimpleNamespace(GetFirstSFSymbol=lambda: mark, GetFirstNote=lambda: None, GetTableAnnotations=lambda: ())
    space = table_layout.read(executor, (view,))
    assert not space.contains((.230, .090, .275, .109))
    x, y, _, _ = space.place((.230, .090), .045, .019, label="revision table")
    assert space.contains((x, y, x + .045, y + .019))


def test_grade_missing_from_solidworks_uses_the_platform_density(tmp_path):
    """SW 自带材料库没有 POM：按平台的密度建一个，不报错，也不用换成别的材料。"""
    from xml.etree import ElementTree

    ex = SwExecutor.__new__(SwExecutor)
    ex.out_dir, ex.material_map = tmp_path, {}
    ex.c = SimpleNamespace(swFileLocationsMaterialDatabases=28)
    ex.sw = SimpleNamespace(GetUserPreferenceStringValue=lambda _: "", SetUserPreferenceStringValue=lambda *_: True)
    applied = []

    def apply_material(_, database, name):
        if database.endswith(".sldmat"):
            card = ElementTree.parse(database).find(f".//material[@name='{name}']/physicalproperties/DENS")
            applied.append((name, float(card.get("value"))))

    ex.model = SimpleNamespace(SetMaterialPropertyName2=apply_material,
                               GetMaterialPropertyName2=lambda *_: (applied[-1][0], "x") if applied else ("", ""))
    assert ex.op_set_material("company_materials", "POM") == {"material": "POM"} and applied == [("POM", 1410)]
    applied.clear()
    with pytest.raises(OpFailed, match="not found"):
        ex.op_set_material("company_materials", "没有的牌号")
