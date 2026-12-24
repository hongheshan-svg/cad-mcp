"""用假 COM 对象跑通 SolidWorks 执行器全流程（任意平台）。"""
import json
import math
import shutil
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_pdf import drawing_pdf_bytes, drawing_pdf_pages, drawing_pdf_views
from fake_sw import FakeConstants, FakeMethod, FakeSw, install_fake_win32
from test_core import L_BRACKET, PLATE_PRECISION, SHAFT
from test_workflow import build_station

from release_checks import sign_release, sign_release_with_clear_assemblies
from cadmcp.changeset import _sha256
from cadmcp.gateway import release_gates
from cadmcp.adapters.solidworks.adapter import DEFAULT_MATERIAL_MAP, SolidWorksAdapter
from cadmcp.adapters.base import BuildResult
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.adapters.solidworks.plate import MARKER as PLATE_MARKER
from cadmcp.adapters.solidworks.shaft import BORE_DIM, MARKER
from cadmcp.errors import NATIVE_ERROR, CadError
from cadmcp.gateway.service import CadService, Target
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.plate_revision import HoleMove


def test_sw_ordinate_repair_infers_only_one_complete_circle_from_the_datum(monkeypatch):
    from cadmcp.adapters.solidworks import ordinate_repair
    from cadmcp.edit import ReattachOrdinate

    def circle(x, y, diameter, *, closed=True):
        edge = SimpleNamespace(
            GetCurve=lambda: SimpleNamespace(IsCircle=lambda: True,
                                             CircleParams=(x / 1000, y / 1000, 0, 0, 0, 1, diameter / 2000)),
            GetStartVertex=lambda: None if closed else object(), GetEndVertex=lambda: None)
        return edge

    expected = circle(25.5, 4.5, 7)
    open_arc = circle(25.5, 8.5, 7, closed=False)
    edges = [circle(22, 4.5, 7), circle(25.5, 4.5, 5), expected, open_arc]
    ex = SimpleNamespace(_qi=lambda item, _kind: item, c=SimpleNamespace(swViewEntityType_Edge=1))
    view = SimpleNamespace(Name="Front", ScaleDecimal=1.5, GetVisibleComponents=lambda: [1],
                           GetVisibleEntities2=lambda *_: edges,
                           ReferencedDocument=SimpleNamespace(Extension=SimpleNamespace(GetCorresponding2=lambda raw: raw)))
    monkeypatch.setattr(ordinate_repair, "_transform_point", lambda ex, transform, point: tuple(x * 1.5 for x in point))
    edit = ReattachOrdinate(sheet="Sheet1", view="Front", name="D2", datum="D1", value_mm=15.5, diameter_mm=7)
    datum = (0.015, 0, 0)
    target, center, _ = ordinate_repair._circle_target(ex, view, edit, None, 0, datum)
    assert target is expected and center == pytest.approx((25.5, 4.5, 0))

    edges.append(circle(25.5, 14.5, 7))
    with pytest.raises(OpFailed, match="found 2 at"):
        ordinate_repair._circle_target(ex, view, edit, None, 0, datum)
    specified = edit.model_copy(update={"center_mm": center})
    assert ordinate_repair._circle_target(ex, view, specified, None, 0, datum)[0] is expected

    edges.remove(expected)
    edges.pop()
    with pytest.raises(OpFailed, match="found 0 at"):
        ordinate_repair._circle_target(ex, view, edit, None, 0, datum)


@pytest.fixture
def sw_svc(tmp_path, monkeypatch):
    install_fake_win32()
    # Keep the fake desktop independent of the host's current Windows commit.
    # Memory-pressure tests supply their own samples after fixture creation.
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available",
                        lambda: dict(available_ram_mb=16384, available_commit_mb=16384))
    ad = SolidWorksAdapter.__new__(SolidWorksAdapter)
    ad.version, ad.revision = "2024", "32.1.0"
    ad.ext = {"part": ".SLDPRT", "assembly": ".SLDASM", "drawing": ".SLDDRW"}
    ad.sw, ad.constants = FakeSw(), FakeConstants()
    # The COM stub has no geometry kernel. Supply synthetic outlines from
    # the input drawing, independently of the compiled export instruction.
    compile_ops = ad._drawing_ops
    ad.fake_raster_only = False

    def part_sheet(plan, model_file, model):
        from cadmcp.pdf_delivery import drawing_print_views

        ops = compile_ops(plan, model_file, model)
        if plan.model_kind == "part":
            notes = [(op.args["at"], op.args["text"]) for op in ops if op.op == "note" and op.args.get("at")]
            designer = None
            if plan.title_block.get("designer") == "AI" and not ad.fake_raster_only:
                designer = dict(sheet="Sheet1", page=1, name="Designer", property="DesignedBy",
                                link='$PRP:"DesignedBy"', bounds_mm=[35, 10, 55, 17], native_value="AI", text="AI")
            ad.sw.part_sheets[plan.name.casefold()] = drawing_print_views(plan, check_broken_tube=True), notes, designer
        return ops

    native_cells = SwExecutor.drawing_title_metadata_cells

    def sheet_cells(ex):
        cells = native_cells(ex)
        sheet = ex.sw.part_sheets.get(ex.saved_path.stem.casefold()) if ex.saved_path and isinstance(ex.sw, FakeSw) else None
        return cells or ((sheet[-1],) if sheet and sheet[-1] else ())

    monkeypatch.setattr(ad, "_drawing_ops", part_sheet)
    monkeypatch.setattr(SwExecutor, "drawing_title_metadata_cells", sheet_cells)
    ad.templates, ad.material_map = {}, DEFAULT_MATERIAL_MAP
    ad.library_root, ad.holes_via = str(tmp_path / "lib"), "cut"
    (tmp_path / "lib").mkdir()
    monkeypatch.setattr(SolidWorksAdapter, "file_version", lambda self, p: ("solidworks", "2024"))
    svc = CadService.from_config(None, None, str(tmp_path / "ws"))
    svc.targets["fake-sw"] = Target("fake-sw", ad)
    svc.select_target("fake-sw")
    return svc, ad


def test_pinned_project_material_failure_stops_before_save(sw_svc, monkeypatch, tmp_path):
    from cadmcp.adapters.native import NativeOp

    _, adapter = sw_svc
    adapter._project_pid = 123
    attempted = []

    def missing(self, **kwargs):
        raise OpFailed("missing material")

    monkeypatch.setattr(SwExecutor, "op_set_material", missing)
    monkeypatch.setattr(SwExecutor, "op_save_as", lambda self: attempted.append(True))
    ops = [NativeOp("set_material", {"name": "SUS304", "database": "unmapped"}), NativeOp("save_as", {})]
    with pytest.raises(CadError, match="set_material"):
        adapter._run(ops, tmp_path, "Unassigned")
    assert not attempted


def _oplogs(svc):
    work = next(svc.session.root.glob("work")) if hasattr(svc.session, "root") else None
    return work


def _model_view_args(log, view):
    """oplog 会把超过 300 字符的参数截成字符串（临时路径长时），这里两种形式都能取出 (sw_view, rotate_deg)。"""
    import re
    for op in log:
        if op["op"] != "model_view":
            continue
        args = op["args"]
        if isinstance(args, dict):
            if args["view"] == view:
                return args["sw_view"], args["rotate_deg"]
        elif re.search(rf'"view": "{view}"', args):
            sw_view = re.search(r'"sw_view": "([^"]+)"', args).group(1)
            rotate = float(re.search(r'"rotate_deg": (-?[\d.]+)', args).group(1))
            return sw_view, rotate
    raise AssertionError(f"no model_view for {view}")


def test_sw_drawing_uses_current_measured_mass_on_spec_rebuild(sw_svc, monkeypatch):
    svc, adapter = sw_svc
    build_part = adapter.build_part

    def measured_part(spec, resolved, out_dir):
        result = build_part(spec, resolved, out_dir)
        result.measured["mass_kg"] = {40: 0.12465, 41: 0.1301}[resolved.thickness]
        return result

    monkeypatch.setattr(adapter, "build_part", measured_part)
    svc.change_begin("MeasuredMass")
    part = svc.build(PartSpec.model_validate(L_BRACKET))["name"]
    automatic = svc.build(DrawingSpec(model=part))["name"]
    override = svc.build(DrawingSpec(model=part, name="DeclaredWeight", title_block={"mass": "0.150 kg"}))["name"]
    assert svc.get_model(automatic)["plan"]["title_block"]["mass"] == "0.125 kg"

    updated = svc.set_parameters(part, {"W": 41})

    assert automatic in updated["rebuilt_dependents"]
    assert svc.get_model(automatic)["plan"]["title_block"]["mass"] == "0.130 kg"
    assert "mass" not in svc.get_model(automatic)["spec"]["title_block"]
    assert svc.get_model(override)["plan"]["title_block"]["mass"] == "0.150 kg"


@pytest.mark.parametrize("projection", ["first_angle", "third_angle"])
def test_sw_applies_projection_before_creating_model_views(sw_svc, projection):
    svc, adapter = sw_svc
    # Deliberately start from a template configured for the opposite projection.
    object.__setattr__(adapter.sw, "template_first_angle", projection == "third_angle")
    svc.change_begin("Projection")
    part = svc.build(PartSpec.model_validate(L_BRACKET))
    adapter.sw.calls.clear()
    drawing = svc.build(DrawingSpec(model=part["name"], projection=projection))
    log = json.loads(Path(drawing["regen"]["oplog"]).read_text(encoding="utf-8"))
    assert log[0]["op"] == "new_drawing" and log[0]["result"]["projection"] == projection
    names = [cmd for cmd, _ in adapter.sw.calls]
    assert names.index("SetProperties2") < names.index("CreateDrawViewFromModelView3")
    assert adapter.sw.drawing_first_angle is (projection == "first_angle")
    assert _model_view_args(log, "right")[:2] == ("*Right", -90)


def test_sw_landscape_uses_requested_sheet_and_isometric_scales(sw_svc):
    svc, adapter = sw_svc
    adapter.templates.update(drawing_A4="portrait.drwdot", drawing_A4_landscape="landscape.drwdot")
    svc.change_begin("Landscape")
    part = svc.build(PartSpec.model_validate({
        "name": "PaperPlate", "part_no": "P", "title": "Plate", "material": "AL6061",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 50, "height": 44}, "thickness": 14},
    }))
    drawing = svc.build(DrawingSpec(model=part["name"], sheet="A4", orientation="landscape", scale=1.5,
                                   views=[{"type": v} for v in ("front", "top", "left")] + [{"type": "iso", "scale": 1}]))
    assert drawing["rules"]["passed"], drawing["rules"]["findings"]
    log = json.loads(Path(drawing["regen"]["oplog"]).read_text(encoding="utf-8"))
    assert log[0]["args"] == {"sheet": "A4", "template": "landscape.drwdot", "width": 297, "height": 210,
                              "scale": 1.5, "projection": "first_angle"}
    assert adapter.sw.drawing_paper == (297, 210)
    assert adapter.sw.drawing_scale == (1.5, 1.0)
    assert [v.ScaleDecimal for v in adapter.sw.drawing_views.values()] == [1.5, 1.5, 1.5, 1.0]


def _stub_assembly_print(monkeypatch):
    # FakeSw has no saved view graph. test_sw_assembly_print exercises the
    # actual pre-close, reopened and pre-publication verification together.
    monkeypatch.setattr("cadmcp.adapters.solidworks.assembly_drawing.verify_print_source", lambda *a, **kw: "Default")
    from cadmcp.changeset import _sha256

    def print_proof(ex, path, destination, plan):
        proof = dict(file=str(destination), sha256=_sha256(path))
        if plan.get("assembly_source"):
            proof["assembly_configuration"] = "Default"
        return proof

    monkeypatch.setattr(SwExecutor, "_inspect_print_output", print_proof)


def _station_tap_edges(monkeypatch):
    """Give FakeSw the station's two pilot edges and persist the selected note."""
    from cylinder_station import BASE_PLATE
    from cadmcp.adapters.solidworks.executor import verify_hole_note_print
    from cadmcp.ir.resolve import resolve_part

    post = next(h for h in resolve_part(PartSpec.model_validate(BASE_PLATE)).holes if h.name == "Post")
    edges, checks = [], []
    for inst in post.instances:
        params = (*[c / 1000 for c in inst.xyz], *inst.normal, post.drill / 2000)
        curve = SimpleNamespace(IsCircle=lambda: True, CircleParams=params)
        edges.append(SimpleNamespace(GetCurve=lambda c=curve: c))
    original = FakeMethod.__call__
    selected = view = saved = None

    def call(method, *args):
        nonlocal selected, view, saved
        root, name = method._root, method._name
        if name == "GetEdges" and method._path == "body.GetEdges":
            return edges
        if name == "SelectEntity" and args[0] in edges:
            selected = args[0]
            root.selection.append((None, root.active_view))
            return True
        if name == "ClearSelection2" or name == "SelectByID2":
            selected = None
        if selected is not None and name == "GetSelectedObjectType3":
            return FakeConstants.swSelEDGES
        if selected is not None and name == "GetSelectedObject6":
            return selected
        result = original(method, *args)
        if name == "CreateDrawViewFromModelView3":
            object.__setattr__(result, "GetOrientationName", lambda: args[1])
        if name == "InsertNote" and selected is not None:
            ann, edge, text = result.GetAnnotation(), selected, args[0]
            object.__setattr__(ann, "GetName", lambda: "PostNote")
            object.__setattr__(ann, "Visible", FakeConstants.swAnnotationVisible)
            object.__setattr__(ann, "Layer", "")
            object.__setattr__(ann, "GetAttachedEntityTypes", lambda: (FakeConstants.swSelEDGES,))
            object.__setattr__(ann, "GetAttachedEntities3", lambda: (edge,))
            data = SimpleNamespace(GetTextCount=lambda: 1, GetTextAtIndex=lambda _: text,
                                   GetTextPositionAtIndex=lambda _: ann.position, GetTextHeightAtIndex=lambda _: .003)
            object.__setattr__(ann, "GetDisplayData", lambda: data)
            object.__setattr__(ann, "SetPosition2", lambda *p: object.__setattr__(ann, "position", p))
            note = SimpleNamespace(GetText=lambda: text, GetAnnotation=lambda: ann,
                                   GetUpperRight=lambda: (ann.position[0] + .026, ann.position[1] + .004))
            view = SimpleNamespace(Name=root.active_view.Name, Angle=root.active_view.Angle,
                                   GetOrientationName=root.active_view.GetOrientationName, GetNotes=lambda: [note])
        if name == "SaveAs3" and view and Path(args[0]).suffix.lower() == ".slddrw":
            saved, view = (args[0], view), None
        if name == "OpenDoc6" and saved and args[0] == saved[0]:
            sheet = SimpleNamespace(GetName2=lambda: "Sheet1", GetNotes=lambda: [])
            object.__setattr__(result, "GetViews", lambda: [(sheet, saved[1])])
            object.__setattr__(result, "GetSheetNames", lambda: ["Sheet1"])
        return result

    # The fake PDF is a raster. Supply only the print measurements, leaving
    # the native reader and the post-reopen binding checks in production code.
    def printed(path, notes):
        if len(notes) != 1 or notes[0]["name"] != "PostNote":
            return verify_hole_note_print(path, notes)
        row = dict(notes[0], printed=post.callout, status="verified", layout_status="clear", frame_status="clear")
        checks.append(row)
        return [row]

    monkeypatch.setattr(FakeMethod, "__call__", call)
    monkeypatch.setattr("cadmcp.adapters.solidworks.executor.verify_hole_note_print", printed)
    return checks


def test_sw_executor_station(sw_svc, tmp_path, monkeypatch):
    svc, ad = sw_svc
    _stub_assembly_print(monkeypatch)
    checks = _station_tap_edges(monkeypatch)
    diameter_op = SwExecutor.op_through_hole_diameter

    def inspect_station_diameter(ex, **args):
        # The fake tracks only the last sketched diameter. The mounting plate has
        # both the screw pattern and a separate pilot hole in the same view.
        if args["ref"] != "Cyl_Screw":
            return diameter_op(ex, **args)
        previous = ad.sw.hole_diameter
        object.__setattr__(ad.sw, "hole_diameter", 0.0066)
        try:
            return diameter_op(ex, **args)
        finally:
            object.__setattr__(ad.sw, "hole_diameter", previous)

    monkeypatch.setattr(SwExecutor, "op_through_hole_diameter", inspect_station_diameter)
    build_station(svc)
    post, = checks
    assert post["planned_ref"] == "Post" and post["planned_text"] == "2×M8-6H 通"
    assert post["planned_rim"]["center_mm"] == post["leader_circle"]["center_mm"]
    assert post["leader_circle"]["diameter_mm"] == pytest.approx(6.8)
    logs = list((tmp_path / "ws").rglob("*.oplog.json"))
    assert len(logs) >= 6  # 2 零件 + 1 装配 + 3 图纸
    bad = []
    for lg in logs:
        for r in json.loads(lg.read_text(encoding="utf-8")):
            # 允许已知占位（P1 实现）与假对象无法模拟的库文件；其余失败都是执行器 bug
            if not r["ok"] and "P1" not in r["error"] and "skipped" not in r["error"] \
                    and "hole_wizard" not in r["error"] and "not implemented" not in r["error"] :
                bad.append((lg.name, r["op"], r["error"]))
    assert not bad, bad
    names = [c[0] for c in ad.sw.calls]
    assert "FeatureExtrusion3" in names and "FeatureCut4" in names and "AddOrdinateDimension" in names


def test_sw_native_interference_remeasures_the_requested_assembly(sw_svc, tmp_path):
    _, adapter = sw_svc
    assembly, plate, pad = (tmp_path / name for name in ("fixture.SLDASM", "plate.SLDPRT", "pad.SLDPRT"))
    for path in (assembly, plate, pad):
        path.write_bytes(path.name.encode())
    components = [SimpleNamespace(Name2=name, GetModelDoc2=lambda p=path: SimpleNamespace(
                                      GetPathName=lambda: str(p), GetSaveFlag=lambda: False,
                                      ConfigurationManager=SimpleNamespace(ActiveConfiguration=SimpleNamespace(Name="Default"))),
                                  GetSuppression2=lambda: 2) for name, path in (("base-1", plate), ("frame-1/pad-1", pad))]
    hits, events = [], []
    manager = SimpleNamespace(GetInterferences=lambda: hits, Done=lambda: events.append("done"))
    doc = SimpleNamespace(GetPathName=lambda: str(assembly), GetTitle=lambda: assembly.name,
                          GetLightWeightComponentCount=lambda: 0, GetComponents=lambda top_level: components[:1] if top_level else components,
                          InterferenceDetectionManager=manager)
    resident = {}

    def open_doc(path, kind, options, *_):
        assert path == str(assembly) and kind == adapter.constants.swDocASSEMBLY
        assert options & adapter.constants.swOpenDocOptions_ReadOnly
        resident[assembly.name] = doc
        for child in (plate, pad):
            resident[child.name] = SimpleNamespace(GetPathName=lambda p=child: str(p), GetTitle=lambda p=child: p.name)
        return doc

    def close(title):
        assert title == assembly.name or assembly.name not in resident
        resident.pop(title)

    adapter.sw = SimpleNamespace(OpenDoc6=open_doc, GetMathUtility=lambda: None, GetCurrentWorkingDirectory=lambda: str(tmp_path),
                                 SetCurrentWorkingDirectory=lambda _: True, GetDocuments=lambda: tuple(resident.values()), CloseDoc=close,
                                 GetDocumentDependencies2=lambda *_: [plate.name, str(plate), pad.name, str(pad)])
    assert adapter.measure_interference(assembly)["interferences"] == []
    solid = SimpleNamespace(GetMassProperties=lambda _density: (.001, -.002, .003, 1.23456e-9),
                            GetBodyBox=lambda: (0., -.003, .002, .002, -.001, .004))
    hits.append(SimpleNamespace(Components=components, Volume=1.23456e-9, IsPossibleInterference=False,
                                GetInterferenceBody=solid))
    result = adapter.measure_interference(assembly)
    assert result["file"] == str(assembly) and result["references"] == sorted(map(str, (plate, pad)))
    assert result["interferences"][0]["components"] == ["base-1", "frame-1/pad-1"]
    assert result["interferences"][0]["volume_mm3"] == pytest.approx(1.23456)
    location = result["interferences"][0]["location"]
    assert location["centroid_mm"] == pytest.approx([1., -2., 3.])
    assert location["body_box_mm"] == pytest.approx([0., -3., 2., 2., -1., 4.])
    hits[0].GetInterferenceBody = lambda: solid
    assert adapter.measure_interference(assembly)["interferences"][0]["location"] == location
    solid.GetMassProperties = lambda _density: (.001, -.002, .003, 9e-9)
    assert "location" not in adapter.measure_interference(assembly)["interferences"][0]
    hits[0].IsPossibleInterference = True
    hits[0].GetInterferenceBody = lambda: pytest.fail("attempted to locate an unconfirmed hit")
    moves = []
    for component, path in zip(components, (plate, pad), strict=True):
        component.GetPathName = lambda path=path: str(path)
        component.ReferencedConfiguration = "Default"
        component.Transform2 = SimpleNamespace(ArrayData=[1., 0., 0., 0., 1., 0., 0., 0., 1., 0., 0., 0., 1.])
        temporary = SimpleNamespace(ApplyTransform=lambda transform: moves.append(transform) or True)
        component.GetBodies3 = lambda *_args, temporary=temporary: ((SimpleNamespace(Copy=lambda: temporary),), (0,))

    def measure_pair(_left, _right, coincide, *_outputs):
        assert events == ["done"] * 5 and not coincide
        assert moves == [component.Transform2 for component in components]
        return True, ("left-face",), ("right-face",), (SimpleNamespace(
            GetMassProperties=lambda _density: (.001, -.002, .003, 1.23456e-9), GetBodyBox=solid.GetBodyBox),)

    adapter.sw.GetModeler = lambda: SimpleNamespace(CheckInterferenceBetweenTwoBodies=measure_pair)
    result = adapter.measure_interference(assembly)
    assert result["interferences"] == [] and len(result["unconfirmed_interferences"]) == 1
    recheck = result["unconfirmed_interferences"][0]["solid_recheck"]
    assert recheck["status"] == "positive_volume" and recheck["volume_mm3"] == pytest.approx(1.23456)
    assert [row["file"] for row in recheck["occurrences"]] == [str(plate), str(pad)]
    assert recheck["face_counts"] == [1, 1] and recheck["regions"][0]["body_box_mm"] == location["body_box_mm"]
    hits[0].Volume = float("nan")
    with pytest.raises(CadError, match="invalid interference result"):
        adapter.measure_interference(assembly)
    assert events == ["done"] * 6
    assert not resident
    assert manager.ShowIgnoredInterferences
    assert not (manager.TreatCoincidenceAsInterference or manager.IgnoreHiddenBodies or manager.TreatSubAssembliesAsComponents)
    assert [p.read_bytes() for p in (assembly, plate, pad)] == [p.name.encode() for p in (assembly, plate, pad)]


@pytest.mark.parametrize("visible_in", ["front", "top", None])
def test_sw_array_balloon_selects_the_planned_occurrence_by_transform(sw_svc, monkeypatch, visible_in):
    from cadmcp.adapters.solidworks import assembly_drawing
    from cadmcp.ir import AssemblySpec
    from fake_sw import _DrawingView
    from scripts.win.accept_commercial import fixture

    svc, adapter = sw_svc
    plate, pad, assembly = fixture("sw_balloon", pad_count=2)
    plate["parameters"]["Thickness"] = 12
    assembly["parameters"]["Seat"] = -6
    svc.change_begin("sw_balloon")
    svc.build(PartSpec.model_validate(plate))
    svc.build(PartSpec.model_validate(pad))
    model = svc.build(AssemblySpec.model_validate(assembly))
    base, inner_pad, outer_pad = adapter.sw.assembly_components[model["file"]]
    visible_components = _DrawingView.GetVisibleComponents

    def visible(view):
        return [component for component in visible_components(view)
                if component is not outer_pad.Component or visible_in == "front"]

    def place(ex, views, occurrence, item, preferred, frame_left_mm, *, dimension_zones):
        assert dimension_zones and all(0 < x0 < x1 < 1 and 0 < y0 < y1 < 1
                                       for x0, y0, x1, y1 in dimension_zones)
        assert tuple(preferred) and frame_left_mm == 5.0
        if occurrence != outer_pad.Component.Name2 or visible_in != "top":
            return None
        assert views[0] is ex.views["front"] and views[0] is not ex.views["top"]
        assert item == 2
        ex.views["top"].balloon_components.append(occurrence)
        return {"item": item, "instance": occurrence, "view": ex.views["top"].Name}

    monkeypatch.setattr(_DrawingView, "GetVisibleComponents", visible)
    monkeypatch.setattr(assembly_drawing, "place_balloon_in_visible_view", place)
    _stub_assembly_print(monkeypatch)
    drawing = svc.build(DrawingSpec(model=assembly["name"]))
    log = json.loads(Path(drawing["regen"]["oplog"]).read_text(encoding="utf-8"))
    ops = [entry for entry in log if entry["op"] == "bom_balloons"]
    assert len(ops) == 1 and ops[0]["ok"] == (visible_in is not None)
    if visible_in is None:
        assert "Cannot create BOM balloons for these planned occurrences" in ops[0]["error"]
        return
    assert _model_view_args(log, "left")[:2] == ("*Left", 90)
    populated = [view.balloon_components for view in adapter.sw.drawing_views.values() if view.balloon_components]
    expected = ([base.Component.Name2, outer_pad.Component.Name2],) if visible_in == "front" else (
        [base.Component.Name2], [outer_pad.Component.Name2])
    assert populated == list(expected)
    assert all(inner_pad.Component.Name2 not in components for components in populated)


def test_sw_assembly_snapshot_reads_displayed_bom_and_actual_balloon_occurrence(sw_svc):
    from cadmcp.adapters.solidworks.plate_drawing import assembly_bom, assembly_drawing_content
    from cadmcp.detailing import DrawingPlan
    from cadmcp.drawing_quality import drawing_bom_inventory

    _, adapter = sw_svc
    ex = adapter._executor()
    state = {"quantity": "2", "component": "pad-2", "note": (0.1, 0.05, 0.)}
    marker = SimpleNamespace(GetPosition=lambda: (0.23, 0.08, 0.), Visible=1, Layer="")
    table = SimpleNamespace(Type=2, TotalColumnCount=1, TotalRowCount=2, GetAnnotation=lambda: marker,
                            AnchorType=ex._k("swBOMConfigurationAnchor_TopLeft", 1),
                            GetColumnWidth=lambda _: 0.05, GetRowHeight=lambda _: 0.01,
                            ColumnHidden=lambda _: False, RowHidden=lambda _: False,
                            Text2=lambda *_: "$PRP:Quantity", DisplayedText2=lambda r, *_: state["quantity"] if r == 0 else "数量")
    note_marker = SimpleNamespace(GetPosition=lambda: state["note"], IsDangling=lambda: False,
                                 GetTextFormatCount=lambda: 0)
    note = SimpleNamespace(IsBomBalloon=lambda: False, PropertyLinkedText="Inspect assembled fixture",
                           GetAnnotation=lambda: note_marker, GetNext=lambda: None)
    leader = SimpleNamespace(GetComponent=lambda: SimpleNamespace(Name2=state["component"]))
    balloon_marker = SimpleNamespace(GetPosition=lambda: (0.11, 0.12, 0.), IsDangling=lambda: False,
                                     GetTextFormatCount=lambda: 0, GetAttachedEntities3=lambda: [leader], Visible=1, Layer="")
    balloon = SimpleNamespace(IsBomBalloon=lambda: True, PropertyLinkedText="1", GetText=lambda: "1",
                              GetAnnotation=lambda: balloon_marker, GetNext=lambda: note)
    sheet = SimpleNamespace(Name="Sheet1", GetDisplayDimensions=lambda: (), GetFirstNote=lambda: None,
                             GetTableAnnotations=lambda: [table])
    view = SimpleNamespace(Name="Front", Position=(0.15, 0.12), ScaleDecimal=2., Angle=0., GetDisplayDimensions=lambda: (),
                            GetFirstNote=lambda: balloon, GetTableAnnotations=lambda: ())
    sheets = [[sheet, view]]
    ex.model = SimpleNamespace(GetViews=lambda: sheets, GetSheetNames=lambda: ["Sheet1"])
    plan = DrawingPlan("fixture", "assembly", "A4", (297, 210), 1, "first_angle", [], [], [], {},
                       bom=[{"qty": 2}], balloons=[{"instance": "pad#2"}])

    def inventory():
        return drawing_bom_inventory({"native_bom": assembly_bom(ex, sheets)}, plan, required=True)

    before = inventory()
    assert before == {"tables": [{"view": "Sheet1", "cells": [["2"], ["数量"]]}],
                      "balloons": [{"view": "Front", "item": "1", "occurrences": ["pad-2"]}]}
    layouts = []
    assert assembly_bom(ex, sheets, table_layouts=layouts) == before
    measured, = layouts
    assert measured["page"] == 1 and measured["bounds_mm"] == pytest.approx([230, 60, 280, 80])
    layout = assembly_drawing_content(ex)
    state["component"] = "pad-1"
    assert inventory() != before and assembly_drawing_content(ex) == layout
    state["component"] = ""
    with pytest.raises(ValueError, match="lost an attachment"):
        inventory()
    state["component"] = "pad-2"
    state["quantity"] = "3"
    assert inventory() != before and assembly_drawing_content(ex) == layout
    state["note"] = (0.17, 0.05, 0.)
    assert assembly_drawing_content(ex) != layout
    balloon_marker.Visible = 3
    assert assembly_bom(ex, sheets)["balloons"] == []


def test_sw_unload_checks_loaded_references_by_full_path(sw_svc, tmp_path, monkeypatch):
    _, ad = sw_svc
    order = [tmp_path / name for name in ("fixture.SLDDRW", "fixture.SLDASM", "plate.SLDPRT")]
    independent = tmp_path / "other-folder" / "plate.SLDPRT"
    documents = {path.name: SimpleNamespace(GetPathName=lambda p=path: str(p), GetTitle=lambda p=path: p.name)
                 for path in order}
    documents["independent"] = SimpleNamespace(GetPathName=lambda: str(independent), GetTitle=lambda: "independent")
    closed = []

    def close(title):
        closed.append(title)
        del documents[title]

    ad.sw = SimpleNamespace(GetDocuments=lambda: tuple(documents.values()), CloseDoc=close)
    resolved = []
    original_resolve = Path.resolve

    def resolve(path, *args, **kwargs):
        resolved.append(path)
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    ad.unload_generated(order)
    assert closed == [path.name for path in order] and list(documents) == ["independent"]
    assert sorted(resolved) == sorted([*order, independent])

    documents["requested"] = SimpleNamespace(GetPathName=lambda: str(order[-1]), GetTitle=lambda: "plate.SLDPRT")
    documents["independent"].GetTitle = lambda: "plate.sldprt"
    with pytest.raises(CadError, match="unique document title"):
        ad.unload_generated([order[-1]])
    assert set(documents) == {"independent", "requested"}


def test_sw_retarget_replaces_the_path_saved_in_the_closed_document(sw_svc, tmp_path):
    _, ad = sw_svc
    drawing = tmp_path / "copy" / "fixture.SLDDRW"
    saved = tmp_path / "original" / "fixture.SLDASM"
    copied = drawing.with_suffix(".SLDASM")
    replacements = []

    def dependencies(path, traverse, search, read_only_info):
        assert path == str(drawing) and not traverse and not read_only_info
        return ["fixture.SLDASM", str(copied if search else saved)]

    def replace(owner, old, new):
        replacements.append((owner, old, new))
        return True

    ad.sw = SimpleNamespace(GetDocumentDependencies2=dependencies, ReplaceReferencedDocument=replace)
    assert ad.references(drawing) == [str(copied)]
    assert ad.retarget(drawing, {"fixture.sldasm": copied}) == 1
    assert replacements == [(str(drawing), str(saved), str(copied))]


def _write_native_references(path, *refs):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(list(map(str, refs))), encoding="utf-8")
    return path


def _native_references(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _reference_com(replace_allowed):
    def dependencies(owner, traverse, search, read_only_info):
        assert not traverse and not read_only_info
        return [field for ref in _native_references(Path(owner)) for field in (Path(ref).name, ref)]

    def replace(owner, old, new):
        owner = Path(owner)
        if replace_allowed(owner):
            refs = _native_references(owner)
            assert old in refs
            _write_native_references(owner, *(new if ref == old else ref for ref in refs))
        return True

    return SimpleNamespace(GetDocuments=lambda: (), GetDocumentDependencies2=dependencies,
                           ReplaceReferencedDocument=replace, CloseAllDocuments=lambda _include_unsaved: None)


def test_sw_default_reviews_new_assembly_before_drawing_and_reports_changed_inputs(sw_svc, monkeypatch):
    from cadmcp.native_bom import NativeBomOccurrence

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    regen = {"status": "ok", "errors": [], "warnings": []}
    monkeypatch.setattr(adapter, "build_part",
                        lambda spec, _resolved, out: BuildResult(_write_native_references(out / f"{spec.name}.SLDPRT"), regen))
    svc.change_begin("NewAssembly")
    part = svc.build(PartSpec(name="Plate", part_no="PL", title="Plate", material="AL6061",
                              base={"type": "extrude", "profile": {"shape": "rect", "width": 60, "height": 30}, "thickness": 8}))
    plate = Path(part["file"])
    monkeypatch.setattr(adapter, "build_assembly",
                        lambda spec, _resolved, out, _files: BuildResult(
                            _write_native_references(out / f"{spec.name}.SLDASM", plate), regen))
    assembly = svc.build(AssemblySpec(name="Machine", part_no="MC", title="Machine",
                                      components=[{"id": "plate", "source": "part:Plate"}]))
    master = Path(assembly["file"])

    calls = []

    def measure(path, preload):
        assert path == master and not preload
        calls.append(path)
        return {"file": str(master), "references": [str(plate)], "interferences": []}

    row = NativeBomOccurrence(plate, "part", "Plate-1", "Default", {"partno": "PL"})
    root = NativeBomOccurrence(master, "assembly", "", "Production", {"partno": "MC"}, children=(row,))
    monkeypatch.setattr(adapter, "measure_edit_interference", measure)
    monkeypatch.setattr(adapter, "read_assembly_bom", lambda *_: root)

    first = svc.prepare_review()
    assert first["missing_assembly_drawings"] == [{"name": "Machine", "part_no": "MC", "file": str(master)}]
    reviewed, = json.loads(Path(first["evidence"]).read_text(encoding="utf-8"))["assemblies"]
    assert reviewed["interference"]["status"] == "verified" and reviewed["interference"]["count"] == 0
    bom, = reviewed["boms"]
    assert bom["status"] == "verified" and bom["configuration"] == "Production"
    assert (Path(first["report"]).parent / bom["workbook"]).is_file()

    plate.write_bytes(plate.read_bytes() + b"\n")
    stale = svc.prepare_review()
    reviewed, = json.loads(Path(stale["evidence"]).read_text(encoding="utf-8"))["assemblies"]
    assert reviewed["interference"]["status"] == "failed" and "Plate has changed" in reviewed["interference"]["error"]["message"]
    assert reviewed["boms"] == [reviewed["interference"]] and calls == [master]


@pytest.mark.parametrize(("repair", "fault"),
                         [(repair, fault) for repair in ("ordinate", "bom_balloon") for fault in (None, "cold_readback", "pdf")]
                         + [("bom_balloon", "frame"), ("ordinate", "printed_value")])
def test_sw_drawing_repair_preflight_and_atomic_drawing_delivery(sw_svc, tmp_path, monkeypatch, fault, repair):
    from fake_pdf import draw_bom_pdf

    from cadmcp.adapters.base import DrawingReferenceReadback
    from cadmcp.changeset import _sha256

    svc, adapter = sw_svc
    source = tmp_path / "source"
    part = _write_native_references(source / ("seat.SLDPRT" if repair == "ordinate" else "seat.SLDASM"))
    drawing = _write_native_references(source / "seat.SLDDRW", part)
    svc.policy.read_allow.append(source)
    adapter.sw = _reference_com(lambda _: True)
    svc.change_begin("Ordinate", sources=[str(source)])
    path = svc._session().work / drawing.name
    output = path.with_suffix(".pdf")
    output.write_bytes(b"previous review")
    before = path.read_bytes()
    commands = {
        "ordinate": {"op": "reattach_ordinate", "sheet": "Sheet1", "view": "Front", "name": "D2", "datum": "D1",
                     "value_mm": 15.5, "center_mm": [5., 4.5, -3.5], "diameter_mm": 7.},
        "bom_balloon": {"op": "rebuild_bom_balloon", "sheet": "Sheet1", "view": "Front", "name": "Note23",
                        "position_mm": [25.5, 117] if fault == "frame" else [108, 130]},
    }
    command = commands[repair]
    if fault == "frame":
        command["mode"] = "move"
    receipt = f"{repair}_repairs"
    previewed = {**command, "reference": str(path.parent / part.name)}
    checked = ({**previewed, "measured_mm": 15.5, "attached": True} if repair == "ordinate"
               else {**previewed, "saved_name": "Note24", "saved_position_mm": command["position_mm"]})
    monkeypatch.setattr(adapter, "inspect", lambda file: {"kind": "drawing"})
    monkeypatch.setattr(adapter, f"preview_{receipt}", lambda file, edits: [previewed])
    monkeypatch.setattr(adapter, "drawing_pdf_sheets", lambda file: ((297., 210.),))
    monkeypatch.setattr(svc, "_external_users", lambda *_: pytest.fail("repair scanned unrelated project folders"))

    def apply(file, edits):
        assert file == path and len(edits) == 1
        if repair == "bom_balloon":
            assert edits[0].mode == command.get("mode", "rebuild")
        file.write_bytes(before + b"\n")
        if fault == "cold_readback":
            raise CadError(NATIVE_ERROR, "saved drawing attachment differs")
        return {"regen": {"status": "ok"}, "after": {"kind": "drawing"}, "native_file": str(file),
                "saved_edit_verification": {"sha256": _sha256(file), receipt: [checked]}}

    def export(adapter_, drawing_, pdf, preload, inputs, *, expected_sheets):
        assert (adapter_, drawing_, pdf, expected_sheets) == (adapter, path, output, ((297., 210.),))
        assert path.read_bytes() == before + b"\n"
        pdf.write_bytes(b"updated review")
        if fault == "pdf":
            raise ValueError("failed figure inspection")
        return {"page_count": 1}

    monkeypatch.setattr(adapter, "apply_edits", apply)
    if fault == "printed_value":
        monkeypatch.setattr("cadmcp.gateway.service.inspect_ordinate_repair_print", lambda pdf, _repairs: [
            {"page": 1, "name": "D2", "expected": "15.5", "printed": "15.6", "status": "mismatch"}])
    if fault == "frame":
        def export_frame(file, out, preload, refs):
            assert file == path and file.read_bytes() == before + b"\n"
            assert refs[file] == {file.parent / part.name}
            draw_bom_pdf(out, inner_frame=True, balloon_center=(26, 115), balloon_labels=("4",))
            graph = DrawingReferenceReadback(refs, {})
            graph.circular_bom_balloons = ({"page": 1, "sheet": "Sheet1", "view": "Front", "name": "Note24",
                                           "item": "4", "position_mm": checked["saved_position_mm"]},)
            return out, graph

        monkeypatch.setattr(adapter, "export_working_pdf", export_frame)
    else:
        monkeypatch.setattr(svc, "_export_work_pdf", export)
    dry = svc.edit_existing(path.name, [command], dry_run=True)
    assert dry["ok"] and not dry["applied"] and dry[receipt] == [previewed]
    assert path.read_bytes() == before and output.read_bytes() == b"previous review"
    if fault:
        with pytest.raises(CadError, match="rolled back") as rejected:
            svc.edit_existing(path.name, [command])
        assert path.read_bytes() == before and output.read_bytes() == b"previous review"
        if fault == "frame":
            page, = rejected.value.details["balloon_frame_print_checks"]
            assert page["balloons"][0]["clearance_mm"] == -1.5
        if fault == "printed_value":
            check, = rejected.value.details["ordinate_print_checks"]
            assert check["printed"] == "15.6"
    else:
        result = svc.edit_existing(path.name, [command])
        assert result["applied"] and result["saved_edit_verification"][receipt] == [checked]
        assert result["drawing_repair_pdf"]["exports"] == [str(output)]
        assert result["refreshed"] == [result["drawing_repair_pdf"]]
        assert output.read_bytes() == b"updated review"
        svc.rollback(result["rollback_to"])
        assert path.read_bytes() == before and output.read_bytes() == b"previous review"
    assert _native_references(drawing) == [str(part)]


def test_sw_sequential_ordinate_repairs_keep_the_previous_pdf_check(sw_svc, tmp_path, monkeypatch):
    from contextlib import closing

    import pypdfium2 as pdfium
    from fake_pdf import add_pdf_balloon_text

    from cadmcp.changeset import _sha256
    from cadmcp.pdf_delivery import MM_PER_POINT

    svc, adapter = sw_svc
    source = tmp_path / "source"
    part = _write_native_references(source / "seat.SLDPRT")
    drawing = _write_native_references(source / "seat.SLDDRW", part)
    svc.policy.read_allow.append(source)
    adapter.sw = _reference_com(lambda _: True)
    svc.change_begin("TwoRepairs", sources=[str(drawing)], include_references=True)
    work = svc._session().work
    path = work / drawing.name
    working_part, = work.rglob(part.name)
    sheets = ((297, 210), (297, 210))
    edits = [{"op": "reattach_ordinate", "sheet": f"Sheet{page}", "view": "Front", "name": "D2", "datum": "D1",
              "value_mm": value, "diameter_mm": 7} for page, value in enumerate((15.5, 22.0), start=1)]
    reports = {edit["sheet"]: {**edit, "print_nominal": {"page": page, "text": f"{edit['value_mm']:.1f}",
                                                       "anchor_mm": [40, 50], "angle_rad": 0, "height_mm": 3.5}}
               for page, edit in enumerate(edits, start=1)}
    monkeypatch.setattr(adapter, "inspect", lambda _: {"kind": "drawing"})
    monkeypatch.setattr(adapter, "preview_ordinate_repairs", lambda _, commands: [
        {**reports[edit.sheet], "reference": str(working_part)} for edit in commands])
    monkeypatch.setattr(adapter, "drawing_pdf_sheets", lambda _: sheets)

    def apply(file, commands):
        with file.open("ab") as stream:
            stream.write(b"\n")
        checked = [{**reports[edit.sheet], "measured_mm": edit.value_mm, "attached": True} for edit in commands]
        return {"regen": {"status": "ok"}, "after": {"kind": "drawing"}, "native_file": str(file),
                "saved_edit_verification": {"sha256": _sha256(file), "ordinate_repairs": checked}}

    def export(file, dest, preload, refs):
        assert file == path and refs[file] == {working_part}
        paper = drawing_pdf_pages(*((sheet, False) for sheet in sheets))
        with closing(pdfium.PdfDocument(paper)) as document:
            for page, text in enumerate(("15.6" if corrupt_earlier else "15.5", "22.0")):
                with closing(document[page]) as sheet:
                    center = (40 + len(text) * 8 * .28 * MM_PER_POINT, 50 + 8 * .34 * MM_PER_POINT)
                    add_pdf_balloon_text(sheet, text, center)
                    sheet.gen_content()
            document.save(dest)
        return dest, refs

    monkeypatch.setattr(adapter, "apply_edits", apply)
    monkeypatch.setattr(adapter, "export_working_pdf", export)
    corrupt_earlier = False
    first = svc.edit_existing(path.name, [edits[0]])
    output = path.with_suffix(".pdf")
    approved = (path.read_bytes(), output.read_bytes())
    assert [check["page"] for check in first["drawing_repair_pdf"]["pdf_inspection"]["ordinate_print_checks"]] == [1]
    corrupt_earlier = True
    with pytest.raises(CadError, match="rolled back.*Sheet1.*15.6"):
        svc.edit_existing(path.name, [edits[1]])
    assert (path.read_bytes(), output.read_bytes()) == approved
    assert len(svc._session().edits) == 1

    corrupt_earlier = False
    second = svc.edit_existing(path.name, [edits[1]])
    checks = second["drawing_repair_pdf"]["pdf_inspection"]["ordinate_print_checks"]
    assert [(row["page"], row["name"], row["printed"], row["status"]) for row in checks] == [
        (1, "D2", "15.5", "verified"), (2, "D2", "22.0", "verified")]
    monkeypatch.setattr(adapter, "read_cold_native", lambda file, refs: {
        "source": "cad", "kind": "drawing", "file": str(file), "references": list(map(str, refs)),
        "dangling": 0, "dangling_annotations": []})
    verify = svc.prepare_review()
    row, = json.loads(Path(verify["evidence"]).read_text(encoding="utf-8"))["drawings"]
    assert row["pdf"]["ordinate_print_checks"] == checks
    assert '001.pdf#page=2">Sheet2 D2 印字 22.0' in Path(verify["report"]).read_text(encoding="utf-8")

    session = svc._session()
    session.restored_native_pdfs[path.name] = second["drawing_repair_pdf"]
    session.edits.clear()
    session.source_paths.clear()
    reopened = svc.prepare_review()
    row, = json.loads(Path(reopened["evidence"]).read_text(encoding="utf-8"))["drawings"]
    assert row["pdf"]["ordinate_print_checks"] == checks

    corrupt_earlier = True
    approved = (path.read_bytes(), output.read_bytes())
    verify = svc.prepare_review()
    row, = json.loads(Path(verify["evidence"]).read_text(encoding="utf-8"))["drawings"]
    assert row["pdf"]["status"] == "failed" and "15.6" in row["pdf"]["error"]["message"]
    assert (path.read_bytes(), output.read_bytes()) == approved


def test_sw_move_bom_balloon_keeps_its_native_name_and_attachment(sw_svc, monkeypatch):
    from cadmcp.adapters.solidworks import bom_balloon_repair

    _, adapter = sw_svc
    ex = adapter._executor()
    position = [.022, .1701, 0.]
    tip = (.036, .1806, 0.)
    owner = SimpleNamespace(Name2="cylinder-1", GetPathName=lambda: "cylinder.SLDPRT", ReferencedConfiguration="Default")
    entity = SimpleNamespace(GetComponent=lambda: owner)

    def move_annotation(*values):
        position[:] = values
        return True

    annotation = SimpleNamespace(Visible=1, Layer="", GetName=lambda: "Note24", GetPosition=lambda: position,
                                 SetPosition2=move_annotation, IsDangling=lambda: False,
                                 GetAttachedEntities3=lambda: [entity], GetAttachedEntityTypes=lambda: [1],
                                 GetLeaderCount=lambda: 1, GetLeaderPointsAtIndex=lambda _: (*position, *tip))
    note = SimpleNamespace(IsBomBalloon=lambda: True, IsStackedBalloon=lambda: False, GetText=lambda: "4",
                           GetBalloonStyle=lambda: adapter.constants.swBS_Circular, GetBalloonSize=lambda: 0,
                           GetAnnotation=lambda: annotation, GetNext=lambda: None)
    view = SimpleNamespace(Name="Front", GetFirstNote=lambda: note)
    sheet = SimpleNamespace(GetName2=lambda: "Sheet1", GetName=lambda: "Sheet1")
    ex.model = SimpleNamespace(GetSheetNames=lambda: ["Sheet1"], GetViews=lambda: [(sheet, view)],
                               GetCurrentSheet=lambda: sheet, ActivateSheet=lambda _: True,
                               ForceRebuild3=lambda _: True, ClearSelection2=lambda _: None)
    monkeypatch.setattr(bom_balloon_repair, "_protected", lambda *_: ("unchanged",))
    location, = bom_balloon_repair.locations(ex, ex.model, circular_only=True)
    assert location["native_tip_mm"] == pytest.approx([36., 180.6])
    annotation.GetLeaderCount = lambda: 2
    bent, = bom_balloon_repair.locations(ex, ex.model, circular_only=True)
    assert "native_tip_mm" not in bent
    annotation.GetLeaderCount = lambda: 1
    row = {"mode": "move", "sheet": "Sheet1", "view": "Front", "name": "Note24", "item": "4",
           "instance": owner.Name2, "reference": owner.GetPathName(), "configuration": owner.ReferencedConfiguration,
           "size": 0, "entity_type": 1, "tip_mm": [36., 180.6], "position_mm": [39., 170.1]}
    measurements, original = bom_balloon_repair.apply(ex, [row])
    verified, = bom_balloon_repair.verify(ex, measurements, original)
    assert verified["saved_name"] == row["name"]
    assert verified["saved_tip_mm"] == pytest.approx(row["tip_mm"])
    assert verified["saved_position_mm"] == pytest.approx(row["position_mm"])


def test_sw_atomic_parameter_change_rolls_back_native_files_and_rejects_unregistered_dependents(sw_svc, monkeypatch):
    from scripts.win.accept_commercial import fixture

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    svc.change_begin("SwAtomicParameters")
    session = svc._session()
    regen = {"status": "ok", "errors": [], "warnings": []}
    fault = False

    def build_part(spec, resolved, work):
        native = _write_native_references(work / f"{spec.name}.SLDPRT")
        with native.open("a", encoding="utf-8") as data:
            data.write(" " * int(resolved.thickness))
        return BuildResult(native, regen)

    def build_drawing(plan, source, work, model):
        native = _write_native_references(work / f"{plan.name}.SLDDRW", source)
        pdf = native.with_suffix(".pdf")
        pdf.write_bytes(drawing_pdf_bytes(tuple(plan.sheet_size), title=f"Thickness {model.thickness:g}"))
        if fault:
            raise CadError(NATIVE_ERROR, "SolidWorks could not finish updating its drawing")
        return BuildResult(native, regen)

    monkeypatch.setattr(adapter, "build_part", build_part)
    monkeypatch.setattr(adapter, "build_drawing", build_drawing)
    part = svc.build(PartSpec.model_validate(fixture("swatomic")[0]))
    drawing = svc.build(DrawingSpec(model=part["name"]))
    snapshot = {path: path.read_bytes() for path in session.work.rglob("*") if path.is_file()}
    unmanaged = _write_native_references(session.work / "manual.SLDDRW", part["file"])
    with pytest.raises(CadError, match="native and registered dependencies differ"):
        svc.set_parameters(part["name"], {"Thickness": 12}, atomic=True)
    assert session.checkpoints == ["begin"] and unmanaged.exists()
    unmanaged.unlink()

    fault = True
    with pytest.raises(CadError, match="could not finish updating its drawing"):
        svc.set_parameters(part["name"], {"Thickness": 12}, atomic=True)
    assert {path: path.read_bytes() for path in snapshot} == snapshot
    assert svc.get_model(part["name"])["spec"]["parameters"]["Thickness"] == 8
    assert not svc.get_model(drawing["name"]).get("needs_rebuild")

    fault = False
    changed = svc.set_parameters(part["name"], {"Thickness": 12}, atomic=True)
    assert changed["applied"] and changed["rebuilt_dependents"] == [drawing["name"]]
    assert Path(part["file"]).read_bytes() != snapshot[Path(part["file"])]
    assert [row["text"] for row in svc.get_model(drawing["name"])["dimensions"] if row["ref"] == "overall_z"] == ["12"]


@pytest.mark.parametrize("fault", ["collision", "missing_component", "omitted_component", "unconfirmed", "placeholder"])
def test_sw_project_parameter_gate_checks_rebuilt_solids_before_committing(sw_svc, monkeypatch, fault):
    from cadmcp.changeset import _sha256
    from scripts.win.accept_commercial import fixture

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    svc.change_begin("SwProjectInterference")
    session = svc._session()
    regen = {"status": "ok", "errors": [], "warnings": []}
    failure = None

    def build_part(spec, resolved, work):
        native = _write_native_references(work / f"{spec.name}.SLDPRT")
        with native.open("a", encoding="utf-8") as data:
            data.write(" " * int(resolved.thickness))
        return BuildResult(native, regen)

    def build_assembly(spec, resolved, work, files):
        inputs = [path for key, path in files.items() if failure != "omitted_component" or key != "pad"]
        native = _write_native_references(work / f"{spec.name}.SLDASM", *inputs)
        return BuildResult(native, regen)

    def build_drawing(plan, source, work, model):
        native = _write_native_references(work / f"{plan.name}.SLDDRW", source)
        native.with_suffix(".pdf").write_bytes(drawing_pdf_bytes(tuple(plan.sheet_size), title=f"Bottom Z {model.bbox.zmin:g}"))
        return BuildResult(native, regen)

    plate, pad, assembly = fixture("gate")
    for name, implementation in (("build_part", build_part), ("build_assembly", build_assembly), ("build_drawing", build_drawing)):
        monkeypatch.setattr(adapter, name, implementation)
    for spec in (plate, pad):
        svc.build(PartSpec.model_validate(spec))
    assembly_path = Path(svc.build(AssemblySpec.model_validate(assembly))["file"])
    drawing_path = Path(svc.build(DrawingSpec(model=assembly["name"]))["file"])
    original_models = {name: svc.get_model(name) for name in svc._models()}
    snapshot = {path: path.read_bytes() for path in session.work.iterdir() if path.is_file()}
    measurements = []

    def measure(path, preload):
        pdf = drawing_path.with_suffix(".pdf")
        assert path == assembly_path and not preload and pdf.read_bytes() != snapshot[pdf]
        measurements.append(path)
        refs = _native_references(path)
        hit = {"components": ["base", "pad"], "volume_mm3": 720}
        return {"file": str(path), "references": refs[:-1] if failure == "missing_component" else refs,
                "interferences": [hit] if failure == "collision" else [],
                **({"unconfirmed_interferences": [hit]} if failure == "unconfirmed" else {}),
                **({"placeholder_instances": ["pad"]} if failure == "placeholder" else {})}

    monkeypatch.setattr(adapter, "measure_edit_interference", measure)
    updates = {plate["name"]: {"Thickness": 12}, assembly["name"]: {"Seat": -4}}
    preview = svc.set_project_parameters(updates, require_clear_assemblies=True, dry_run=True)
    assert preview["planned_interference_checks"] == [assembly["name"]] and not measurements
    failure = fault
    reasons = {"collision": "has native interference", "missing_component": "used unexpected native files",
               "omitted_component": "used unexpected native files", "unconfirmed": "unconfirmed native interference",
               "placeholder": "contains placeholder components"}
    with pytest.raises(CadError, match=reasons[fault]):
        svc.set_project_parameters(updates, require_clear_assemblies=True)
    assert snapshot == {path: path.read_bytes() for path in session.work.iterdir() if path.is_file()}
    assert original_models == {name: svc.get_model(name) for name in svc._models()}
    assert session.history()[-1]["op"] == "rollback"

    failure = None
    updates[assembly["name"]]["Seat"] = -6
    result = svc.set_project_parameters(updates, require_clear_assemblies=True)
    proof = result["assembly_verification"][assembly["name"]]
    assert proof["method"] == "exact" and proof["count"] == 0
    assert proof["native_sha256"] == {str(path): _sha256(path) for path in (assembly_path, *map(Path, _native_references(assembly_path)))}
    assert measurements == [assembly_path, assembly_path]
    assert session.history()[-1]["result"]["assembly_verification"] == result["assembly_verification"]


@pytest.mark.parametrize("fault", ["missing_view", "missing_reference", "changed_native", "unbound_dimension"])
def test_sw_project_parameter_pdf_gate_rolls_back_all_drawings(sw_svc, monkeypatch, fault):
    from cadmcp.changeset import _sha256
    from cadmcp.drawing_quality import planned_drawing_lengths
    from scripts.win.accept_commercial import fixture

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    svc.change_begin("SwProjectPdfs")
    work = svc._session().work
    regen = {"status": "ok", "errors": [], "warnings": []}
    plans = {}
    exports = []
    measurements = []

    def build_part(spec, resolved, work):
        native = _write_native_references(work / f"{spec.name}.SLDPRT")
        with native.open("a", encoding="utf-8") as data:
            data.write(" " * int(resolved.thickness))
        return BuildResult(native, regen)

    def build_drawing(plan, source, work, model):
        native = _write_native_references(work / f"{plan.name}.SLDDRW", source)
        native.with_suffix(".pdf").write_bytes(drawing_pdf_bytes(tuple(plan.sheet_size), title="unverified output"))
        plans[native] = plan
        return BuildResult(native, regen)

    monkeypatch.setattr(adapter, "build_part", build_part)
    monkeypatch.setattr(adapter, "build_drawing", build_drawing)
    part = svc.build(PartSpec.model_validate(fixture("BatchedPdfs")[0]))
    drawings = [svc.build(DrawingSpec(model=part["name"], name=name)) for name in ("Process", "Review")]
    names = [record["name"] for record in drawings]
    last = Path(drawings[-1]["file"])
    source = Path(part["file"])
    snapshots = {path: path.read_bytes() for path in work.iterdir() if path.is_file()}
    fail = True

    def export(drawing, output, preload, references):
        assert not preload and references == {drawing: {source}}
        exports.append(drawing)
        plan = plans[drawing]
        views = [{"type": view.type, "origin_on_sheet": view.origin_on_sheet, "size_mm": view.size_mm} for view in plan.views]
        problem = fault if fail and drawing == last else None
        output.write_bytes(drawing_pdf_views(tuple(plan.sheet_size), views, omit="iso" if problem == "missing_view" else None))
        if problem == "changed_native":
            source.write_bytes(b"modified while exporting")
        return output, {} if problem == "missing_reference" else references

    def layout(drawing, references):
        assert references == {source}
        plan = plans[drawing]
        return {"sheet_size_mm": list(plan.sheet_size), "projection": plan.projection,
                "views": [{"name": view.type, "outline_mm": [10, 10, 40, 40]} for view in plan.views]}

    def read_lengths(drawing, references):
        assert references == {source}
        measurements.append(drawing)
        plan = plans[drawing]
        lose_binding = fault == "unbound_dimension" and fail and drawing == last
        return {"kind": "drawing", "source": "cad", "file": str(drawing), "references": [str(source)],
                "view_count": len(plan.views), "dimensions": [
                    {"name": "Dunbound" if lose_binding and ref == "overall_z" else ref,
                     "view": dim["view"], "kind": "linear", "value_mm": dim["value_mm"], "associative": True, "nominal": True}
                    for ref, dim in planned_drawing_lengths(plan).items()]}

    monkeypatch.setattr(adapter, "export_working_pdf", export)
    monkeypatch.setattr(adapter, "read_published_drawing_layout", layout)
    monkeypatch.setattr(adapter, "read_cold_native", read_lengths)
    updates = {part["name"]: {"Thickness": 16}}
    gates = {"verify_drawing_pdfs": True, "verify_drawing_dimensions": True}
    preview = svc.set_project_parameters(updates, **gates, dry_run=True)
    assert preview["planned_pdf_checks"] == preview["planned_dimension_checks"] == names
    assert not exports and not measurements
    reasons = {"missing_view": "failed print validation", "missing_reference": "did not load its complete saved reference graph",
               "changed_native": "native files changed while exporting", "unbound_dimension": "failed native drawing verification"}
    with pytest.raises(CadError, match=reasons[fault]) as rejected:
        svc.set_project_parameters(updates, **gates)
    assert exports == [Path(record["file"]) for record in drawings]
    assert measurements == (exports if fault == "unbound_dimension" else exports[:1])
    if fault == "unbound_dimension":
        assert "unbound native length measurement for overall_z" in rejected.value.hint
    assert {path: path.read_bytes() for path in work.iterdir() if path.is_file()} == snapshots
    assert svc.get_model(part["name"])["spec"]["parameters"]["Thickness"] == 8

    fail = False
    changed = svc.set_project_parameters(updates, **gates)
    assert list(changed["drawing_pdfs"]) == names and changed["applied"]
    for record in drawings:
        name, drawing = record["name"], Path(record["file"])
        pdf = Path(changed["drawing_pdfs"][name])
        evidence = changed["drawing_pdf_inspection"][name]
        assert evidence["drawing_file"] == str(drawing)
        assert evidence["native_sha256"] == {str(path): _sha256(path) for path in (drawing, source)}
        assert evidence["sha256"] == _sha256(pdf)
        assert len(evidence["printed_views"]) == len(plans[drawing].views)
        verified = changed["drawing_dimension_verifications"][name]
        assert verified["native_sha256"] == evidence["native_sha256"]
        assert verified["planned_lengths"]["overall_z"]["value_mm"] == 16
        assert all(row["native_binding"] for row in verified["dimensions"])
    assert svc._session().history()[-1]["result"]["drawing_dimension_verifications"] == changed["drawing_dimension_verifications"]
    if fault == "unbound_dimension":
        count = len(exports)
        lengths_only = svc.set_project_parameters({part["name"]: {"Thickness": 12}}, verify_drawing_dimensions=True)
        assert len(exports) == count and "drawing_pdfs" not in lengths_only
        assert all(row["planned_lengths"]["overall_z"]["value_mm"] == 12
                   for row in lengths_only["drawing_dimension_verifications"].values())


@pytest.mark.parametrize("fault", [None, "override", "wrong_value", "short_count", "projection", "revision", "reference",
                                  "bound_original_missing", "bound_wrong_view", "binding_record_missing",
                                  "visible_dangling", "hidden_dangling", "outside_dangling", "unlocated_dangling"])
def test_sw_review_checks_cold_native_lengths_and_layout(sw_svc, monkeypatch, fault):
    from cadmcp.changeset import _sha256
    from scripts.win.accept_commercial import fixture

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    svc.change_begin("DrawingReview")
    regen = {"status": "ok", "errors": [], "warnings": []}
    monkeypatch.setattr(adapter, "build_part", lambda spec, resolved, work: BuildResult(
        _write_native_references(work / f"{spec.name}.SLDPRT"), regen))
    monkeypatch.setattr(adapter, "build_drawing", lambda plan, source, work, model: BuildResult(
        _write_native_references(work / f"{plan.name}.SLDDRW", source), regen))
    raw = fixture("Review")[0]
    raw["base"]["profile"]["height"] = 80  # Equal planar dimensions must use two native annotations.
    part = svc.build(PartSpec.model_validate(raw))
    built = svc.build(DrawingSpec(model=part["name"]))
    model = svc._get(built["name"])
    source, drawing = Path(part["file"]), model.file
    work = svc._session().work

    views = [{"name": f"View {index}", "outline_mm": [5, 5, 45, 45]} for index in range(len(model.resolved.views))]
    dimensions = [{"name": "D1", "view": "View 1", "kind": "linear", "value_mm": 80, "associative": True, "nominal": True},
                  {"name": "D2", "view": "View 1", "kind": "linear", "value_mm": 80, "associative": True, "nominal": True},
                  {"name": "overall_z@View 2", "view": "View 2", "kind": "linear", "value_mm": 8,
                   "associative": True, "nominal": True}]
    native = {"file": str(drawing), "source": "cad", "kind": "drawing", "references": [str(source)],
              "view_count": len(views), "dimensions": dimensions,
              "note_details": [{"id": "drawing-material", "sheet": 1, "view": "Sheet1",
                                "text": "S45C", "symbolic_text": '$PRP:"Material"'}]}
    if fault in {"visible_dangling", "hidden_dangling", "outside_dangling", "unlocated_dangling"}:
        dangling = {"sheet": "Sheet1", "view": "View 3", "id": "D9", "annotation_type": 4,
                    "visible": fault != "hidden_dangling", "anchor_on_page": fault != "outside_dangling",
                    "position_mm": [122.4, 184.9] if fault != "outside_dangling" else [-12., 184.9]}
        if fault == "unlocated_dangling":
            dangling.update(anchor_on_page=None, position_mm=None)
        native.update(dangling=1, dangling_annotations=[dangling])
    if fault in {"bound_original_missing", "bound_wrong_view", "binding_record_missing"}:
        model.extra["expects_overall_dimensions"] = True
        for row in dimensions:
            row["native_id"] = row["name"]
        native["overall_dimension_bindings"] = {
            dim.ref: {"role": dim.view, "id": row["native_id"], "view": row["view"]}
            for dim, row in zip((dim for dim in model.resolved.dims if dim.ref.startswith("overall_")), dimensions, strict=True)}
        if fault == "bound_original_missing":
            dimensions[0]["name"] = dimensions[0]["native_id"] = "replacement with the same measured value"
        elif fault == "bound_wrong_view":
            dimensions[0]["view"] = "View 2"
        else:
            del native["overall_dimension_bindings"]
    projection = "third_angle" if fault == "projection" else model.resolved.projection
    if fault == "override":
        dimensions[-1]["nominal"] = False
        dimensions.append({**dimensions[0], "name": "unrelated", "value_mm": 8})
    elif fault == "wrong_value":
        dimensions[-1]["value_mm"] = 9
    elif fault == "short_count":
        dimensions.pop(0)
    elif fault == "reference":
        native["references"] = [str(work / "unregistered.SLDPRT")]

    def layout(path, refs):
        assert path == drawing and refs == {source}
        return {"sheet_size_mm": list(model.resolved.sheet_size), "projection": projection, "views": views}

    def read(path, refs):
        assert path == drawing and refs == {source}
        if fault == "revision":
            drawing.write_bytes(b"new revision saved while taking measurements")
        return native

    monkeypatch.setattr(adapter, "read_published_drawing_layout", layout)
    monkeypatch.setattr(adapter, "read_cold_native", read)
    before = {item: item.read_bytes() for item in work.iterdir() if item.is_file()}
    history = svc._session().history()
    if fault == "visible_dangling":
        with pytest.raises(CadError, match="visible dangling drawing annotations") as rejected:
            svc.verify_drawing(model.name)
        assert rejected.value.details == {"dangling": 1, "dangling_annotations": [dangling]}
    elif fault and fault not in {"hidden_dangling", "outside_dangling", "unlocated_dangling"}:
        detail = {"override": "overall_z", "wrong_value": "overall_z", "short_count": "distinct",
                  "projection": "native projection", "reference": "unverified model references",
                  "bound_original_missing": "lost its original", "bound_wrong_view": "lost its original",
                  "binding_record_missing": "lost its saved overall dimension bindings"}
        with pytest.raises(CadError) as rejected:
            svc.verify_drawing(model.name)
        if fault == "revision":
            assert "native files changed" in rejected.value.message
        else:
            assert detail[fault] in rejected.value.hint
    else:
        proof = svc.verify_drawing(model.name)
        assert {row["ref"]: row["measured_mm"] for row in proof["dimensions"]} == {
            "overall_x": 80, "overall_y": 80, "overall_z": 8}
        assert len({row["native_name"] for row in proof["dimensions"]}) == 3
        assert [row["ref"] for row in proof["dimensions"] if row["native_binding"]] == ["overall_z"]
        assert proof["native_sha256"] == {str(file): _sha256(file) for file in (drawing, source)}
        if fault in {"hidden_dangling", "outside_dangling", "unlocated_dangling"}:
            assert proof["dangling"] == 1 and proof["dangling_annotations"] == [dangling]
    if fault != "revision":
        assert {item: item.read_bytes() for item in work.iterdir() if item.is_file()} == before
    assert svc._session().history() == history

    if fault in {None, "visible_dangling", "hidden_dangling", "outside_dangling", "unlocated_dangling", "revision"}:
        def export(path, out, preload, refs):
            assert path == drawing and not preload and refs == {drawing: {source}}
            planned = [{"type": view.type, "origin_on_sheet": view.origin_on_sheet, "size_mm": view.size_mm}
                       for view in model.resolved.views]
            out.write_bytes(drawing_pdf_views(tuple(model.resolved.sheet_size), planned))
            return out, refs

        monkeypatch.setattr(adapter, "export_working_pdf", export)
        response = svc.prepare_review()
        report = Path(response["report"])
        row, = json.loads(Path(response["evidence"]).read_text(encoding="utf-8"))["drawings"]
        assert row["file"] == str(drawing)
        pending = fault in {"revision", "unlocated_dangling", "visible_dangling"}
        # This fixture draws only view outlines. Keep the original native
        # checks independent of the missing printed through-hole label.
        from cadmcp.drawing_review import pending_native_drawings
        frame_checks = row["pdf"].get("through_hole_frame_checks", [])
        if row["pdf"]["status"] == "verified":
            assert [(c["ref"], c["status"]) for c in frame_checks] == [("Mount", "unmeasured")]
        assert response["pending_native_drawings"] == ([str(drawing)] if pending or frame_checks else [])
        without_label = {**row, "pdf": {**row["pdf"], "through_hole_frame_checks": []}}
        assert pending_native_drawings([without_label]) == ([str(drawing)] if pending else [])
        if fault == "revision":
            assert row["native"]["status"] == "failed" and row["pdf"]["status"] == "skipped"
            assert response["verified_pdfs"] == 0 and not list(report.parent.glob("*.pdf"))
        else:
            assert response["verified_pdfs"] == 1
            printed = report.parent / row["pdf"]["file"]
            assert row["pdf"]["sha256"] == _sha256(printed)
            assert printed.name in report.read_text(encoding="utf-8")
            assert {item: item.read_bytes() for item in work.iterdir() if item.is_file()} == before
        if fault == "visible_dangling":
            assert row["native"]["error"]["details"]["dangling_annotations"] == [dangling]
            assert "D9" in report.read_text(encoding="utf-8")
        elif fault in {"hidden_dangling", "outside_dangling", "unlocated_dangling"}:
            assert row["native"]["status"] == "verified" and row["native"]["dangling_annotations"] == [dangling]
            needs_review = fault == "unlocated_dangling"
            assert row["native"].get("unlocated_dangling_count", 0) == int(needs_review)
            assert ("1 处可见悬空标注未定位" in report.read_text(encoding="utf-8")) is needs_review
        elif fault is None:
            assert row["native"]["status"] == "verified"
            assert row["native"]["native_sha256"] == row["pdf"]["native_sha256"]
            assert row["native"]["note_details"] == native["note_details"]
            assert row["native"]["native_notes"][0]["text"] == '$PRP:"Material"'
            incomplete = {"rule": "D024", "severity": "error", "message": "The planned bore depth is missing"}
            model.findings.append(incomplete)
            checked = svc.prepare_review()
            assert checked["verified_pdfs"] == 1 and checked["pending_native_drawings"] == [str(drawing)]
            model.findings.remove(incomplete)
            placeholder = {"id": "title-number", "sheet": 1, "sheet_name": "Sheet1", "view": "Sheet1",
                           "text": "“图样代号”", "symbolic_text": '$PRPSHEET:"代号"'}
            native["note_details"].append(placeholder)
            flagged = svc.prepare_review()
            flagged_row, = json.loads(Path(flagged["evidence"]).read_text(encoding="utf-8"))["drawings"]
            assert flagged["pending_native_drawings"] == [str(drawing)] and flagged_row["title_placeholders"] == [placeholder]
            assert '#page=1">Sheet1 · “图样代号”' in Path(flagged["report"]).read_text(encoding="utf-8")
            native["note_details"].remove(placeholder)
            source.write_bytes(before[source] + b"\n")
            stale = svc.prepare_review()
            stale_row, = json.loads(Path(stale["evidence"]).read_text(encoding="utf-8"))["drawings"]
            assert "has changed since the registered document was saved" in stale_row["native"]["error"]["message"]
            assert stale_row["pdf"]["status"] == "skipped"
            assert stale["pending_native_drawings"] == [str(drawing)]
            assert _sha256(printed) == row["pdf"]["sha256"]
        assert svc._session().history() == history


@pytest.mark.parametrize("fault", [None, "unresolved", "dangling", "unlocated_dangling", "missing_pdf_page",
                                  "bom_crossing", "bom_unmeasured", "bom_contents", "balloon_outside", "balloon_unmeasured",
                                  "balloon_clear", "balloon_overlap", "balloon_leaders", "balloon_label_mismatch"])
def test_sw_review_existing_drawing_uses_saved_references_and_all_sheets(sw_svc, tmp_path, monkeypatch, fault):
    from fake_pdf import draw_bom_pdf

    from cadmcp.adapters.base import DrawingReferenceReadback
    from cadmcp.learn.store import Learned

    svc, adapter = sw_svc
    source = tmp_path / "source"
    balloon_pdf = bool(fault and fault.startswith("balloon_"))
    bom_pdf = balloon_pdf or fault in {"bom_crossing", "bom_unmeasured", "bom_contents"}
    original = _write_native_references(source / ("assembly.SLDASM" if bom_pdf else "plate.SLDPRT"))
    drawing = _write_native_references(source / "plate.SLDDRW", original)
    svc.policy.read_allow.append(source)
    adapter.sw = _reference_com(lambda _: True)
    svc.change_begin("NativeDrawingReview", sources=[str(drawing), str(original)])
    work = svc._session().work
    companion = work / "plate.pdf"
    companion.write_bytes(b"previous print")
    path, part = work / drawing.name, work / original.name
    refs = {path: {part}}
    if bom_pdf:
        refs[part] = set()
    if fault is None:
        from cadmcp.changeset import _sha256

        purchase_pdf = source / "purchase.pdf"
        purchase_pdf.write_bytes(drawing_pdf_pages(((297, 210), False, None)))
        procurement = source / "BOM.xls"
        procurement.write_bytes(b"A0")
        bom_source = {"file": str(procurement), "sheet": "零件清单", "row": 25, "revision": "A0",
                      "source_stats": {"size": procurement.stat().st_size, "mtime": int(procurement.stat().st_mtime)},
                      "sha256": _sha256(procurement)}
        source_stats = {role: {"size": file.stat().st_size, "mtime": int(file.stat().st_mtime)}
                        for role, file in (("drawing", drawing), ("model", original), ("purchase_pdf", purchase_pdf))}
        source_hashes = {role: _sha256(file) for role, file in (("drawing", drawing), ("model", original),
                                                              ("purchase_pdf", purchase_pdf))}
        reference = {"file": str(drawing), "model": str(original), "purchase_pdf": str(purchase_pdf), "page": 1,
                     "code": "P100-A0", "revision": "A0", "source_stats": source_stats,
                     "source_sha256": source_hashes,
                     "revision_evidence": {"basis": "purchase_bom", "procurement": bom_source},
                     "purchase": {"material": "S45C"}, "native": {"material": "AL6061"},
                     "review_items": [{"field": "material", "reason": "different_text"}]}
        same_number_other_model = {**reference, "model": str(source / "backup" / original.name)}
        stale = {**reference, "revision": "A1", "source_stats": {**source_stats, "model": {"size": 0, "mtime": 0}}}
        ecn_row = {"file": str(source / "changes.xls"), "sheet": "修订", "row": 15, "type": "ecn",
                   "revision": "A1", "quantity": 4, "unit": "PCS", "action": "取消或入库",
                   "review": {"drawing_code_revision": "A0", "reason": "revision_column_mismatch"}}
        production = {"drawing_code": "P100-A0", "purchasing_rows": [ecn_row], "source_stats": source_stats["model"],
                      "source_sha256": source_hashes["model"],
                      "assembly_interface_evidence": {
                          "assembly": str(source / "machine.SLDASM"), "configuration": "Default", "scope": "静态构型",
                          "measurements": [{"label": "接口间隙", "result": "0.50 mm"}],
                          "review_items": ["核对气缸端位"],
                      },
                      "assembly_usage": {"assembly": str(source / "machine.SLDASM"), "configuration": "Default",
                                         "active_occurrences": [{"instance": "Unit-1/Plate-2", "configuration": "Default"}],
                                         "suppressed_mentions_by_filename": []}}
        svc.learned = Learned(tmp_path / "learned")
        index = [
            {"drawing_title_block_references": [reference, same_number_other_model, stale],
             "file": str(original), "production_references": production},
            {"file": same_number_other_model["model"], "production_references": {**production, "drawing_code": "P100-backup"}},
        ]
        svc.learned._write("index.json", index)
    sheets = ((297, 210),) if bom_pdf else ((297, 210), (420, 297))
    table_layouts = []
    if bom_pdf:
        pdf_source = tmp_path / "bom-vector.pdf"
        centers = {"balloon_outside": ((26, 115),), "balloon_clear": ((45, 115),),
                   "balloon_leaders": ((45, 115), (65, 135)),
                   "balloon_label_mismatch": ((45, 115),),
                   "balloon_overlap": ((45, 115), (45, 118.2))}.get(fault, ())
        cell_bounds = (240, 80, 264, 90)
        bounds = draw_bom_pdf(pdf_source, crossing_to=2_000_000 if fault == "bom_crossing" else None,
                              inner_frame=balloon_pdf, balloon_centers=centers,
                              leaders=(((47.5, 115), (88, 115)), ((65, 80), (65, 132.5))) if fault == "balloon_leaders" else (),
                              balloon_labels=("9",) if fault == "balloon_label_mismatch" else ("4", "5"),
                              table_cells=[(cell_bounds, "2")] if fault == "bom_contents" else ())
        table_layouts.append({"page": 1, "view": "Sheet1"})
        if fault != "bom_unmeasured":
            table_layouts[0]["bounds_mm"] = bounds
        if fault == "bom_contents":
            table_layouts[0]["cells"] = [{"row": 2, "column": 4, "item": "4", "header": False, "field": "qty",
                                          "bounds_mm": cell_bounds, "expected": "1"}]
    dangling = {"sheet": "Sheet2", "view": "Detail A", "id": "D14", "visible": True,
                "anchor_on_page": True, "position_mm": [120, 140]}
    if fault == "unlocated_dangling":
        dangling.update(anchor_on_page=None, position_mm=None)
    repaired = False

    def read(file, expected):
        assert file == path and expected == {part}
        detached = fault in {"dangling", "unlocated_dangling"} and not repaired
        return {"file": str(file), "source": "cad", "kind": "drawing", "references": [str(part)],
                "native_bom_table_layouts": table_layouts,
                "unresolved_references": ["model.SLDPRT"] if fault == "unresolved" else [],
                "dangling": int(detached), "dangling_annotations": [dangling] if detached else [],
                "dimensions": [{"name": "D14", "sheet": 2, "view": "Detail A", "kind": "ordinate",
                                "value_mm": 23.5, "associative": not detached}],
                "note_details": [{"id": "title-date", "sheet": 1, "view": "Sheet1",
                                  "text": "2027/03/18" if repaired else "2027/02/04",
                                  "symbolic_text": '$PRP:"SW-上次保存的日期(Last Saved Date)"'},
                                 {"id": "title-material", "sheet": 1, "view": "Sheet1", "text": "A3",
                                  "symbolic_text": 'A3' if repaired else '$PRPSHEET:"材料"'}]}

    def export(file, out, preload, expected):
        assert fault != "unresolved" and file == path and not preload and expected == refs
        pages = [(size, False, None) for size in sheets[:1 if fault == "missing_pdf_page" else 2]]
        out.write_bytes(pdf_source.read_bytes() if bom_pdf else drawing_pdf_pages(*pages))
        if balloon_pdf:
            graph = DrawingReferenceReadback(refs, {})
            graph.circular_bom_balloons = ({"page": 1, "sheet": "Sheet1", "view": "Front", "name": "Note24",
                                           "item": "4", "position_mm": [25.5 if fault == "balloon_outside" else 44.5, 117]},)
            if fault == "balloon_leaders":
                graph.circular_bom_balloons += ({"page": 1, "sheet": "Sheet1", "view": "Side", "name": "Note25",
                                                "item": "5", "position_mm": [64.5, 137]},)
            if fault == "balloon_overlap":
                graph.circular_bom_balloons += ({"page": 1, "sheet": "Sheet1", "view": "Front", "name": "Note25",
                                                "item": "5", "position_mm": [44.5, 120.2]},)
            return out, graph
        return out, refs

    monkeypatch.setattr(adapter, "read_cold_native", read)
    monkeypatch.setattr(adapter, "drawing_pdf_sheets", lambda _file: sheets)
    monkeypatch.setattr(adapter, "export_working_pdf", export)
    before = {file: file.read_bytes() for file in (*source.iterdir(), *work.iterdir()) if file.is_file()}
    result = svc.prepare_review()
    row, = json.loads(Path(result["evidence"]).read_text(encoding="utf-8"))["drawings"]
    assert row["basis"] == "native_file" and row["file"] == str(path)
    assert result["pending_native_drawings"] == ([str(path)] if fault and fault != "balloon_clear" else [])
    if fault == "unresolved":
        assert row["native"]["error"]["details"]["unresolved_references"] == ["model.SLDPRT"]
        assert row["pdf"]["status"] == "skipped"
    elif fault == "missing_pdf_page":
        assert row["native"]["status"] == "verified" and row["pdf"]["status"] == "failed"
        assert not list(Path(result["report"]).parent.glob("*.pdf"))
    elif fault == "bom_crossing":
        assert row["native"]["status"] == "verified" and row["pdf"]["status"] == "failed"
        check, = row["pdf"]["error"]["details"]["bom_print_checks"]
        assert check["crossing_count"] == 1 and check["page"] == 1
        assert result["verified_pdfs"] == 0
    else:
        assert row["pdf"]["status"] == "verified" and row["pdf"]["native_sheet_layout_verified"]
        assert [page["size_mm"] for page in row["pdf"]["sheets"]] == [pytest.approx(size, abs=.2) for size in sheets]
        assert row["native"]["native_sha256"] == row["pdf"]["native_sha256"]
        assert row["native"]["status"] == ("failed" if fault == "dangling" else "verified")
        if fault == "dangling":
            assert "D14" in Path(result["report"]).read_text(encoding="utf-8")
        elif fault == "unlocated_dangling":
            assert row["native"]["unlocated_dangling_count"] == 1
            assert "1 处可见悬空标注未定位" in Path(result["report"]).read_text(encoding="utf-8")
        elif fault == "bom_unmeasured":
            assert row["pdf"]["bom_print_checks"][0]["status"] == "unmeasured"
            assert "明细表排版待核（第 1 页）" in Path(result["report"]).read_text(encoding="utf-8")
        elif fault == "bom_contents":
            check, = row["pdf"]["bom_print_checks"]
            printed, = check["content"]["cells"]
            assert check["status"] == "clear" and printed["status"] == "mismatch" and printed["printed"] == "2"
            html = Path(result["report"]).read_text(encoding="utf-8")
            assert all(term in html for term in ("明细表字样待复核", "001.pdf#page=1", "第 2 行第 4 列", "印刷值不一致"))
        elif fault == "balloon_leaders":
            check, = row["pdf"]["balloon_frame_print_checks"]
            conflict, = check["leader_conflicts"]
            assert conflict["kind"] == "crossing"
            html = Path(result["report"]).read_text(encoding="utf-8")
            assert all(term in html for term in ("序号引线待复核", "001.pdf#page=1", "Note24", "Note25", "两条引线交叉"))
            assert any("4、5" in item for item in result["design_review"][3]["evidence"])
        elif fault == "balloon_overlap":
            check, = row["pdf"]["balloon_frame_print_checks"]
            overlap, = check["outline_spacing"]["overlaps"]
            assert [mark["item"] for mark in overlap["members"]] == ["4", "5"]
            assert all(balloon["status"] == "clear" for balloon in check["balloons"])
            html = Path(result["report"]).read_text(encoding="utf-8")
            assert all(term in html for term in ("相邻序号重叠", "001.pdf#page=1", "Note24", "Note25"))
        elif fault == "balloon_label_mismatch":
            check, = row["pdf"]["balloon_frame_print_checks"]
            balloon, = check["balloons"]
            assert balloon["status"] == "clear" and balloon["printed_item"] == {"status": "mismatch", "text": "9"}
            html = Path(result["report"]).read_text(encoding="utf-8")
            assert all(term in html for term in ("序号字样待复核", "001.pdf#page=1", "Note24", "印刷序号不一致"))
        elif balloon_pdf:
            check, = row["pdf"]["balloon_frame_print_checks"]
            balloon, = check["balloons"]
            assert balloon["status"] == fault.removeprefix("balloon_").replace("outside", "outside_frame")
            html = Path(result["report"]).read_text(encoding="utf-8")
            assert ("序号图框待复核" in html) == (fault != "balloon_clear")
            if fault != "balloon_clear":
                assert "001.pdf#page=1" in html and "Note24" in html
            assert (Path(result["report"]).parent / row["pdf"]["file"]).is_file()
    assert all(file.read_bytes() == data for file, data in before.items())
    if fault is None:
        from os import utime

        matched, rejected = row["historical_purchase_review"]
        assert matched["status"] == "source_matched" and matched["reference"] == reference
        assert matched["revision_source"] == {"status": "verified", "sha256": bom_source["sha256"]}
        assert rejected["status"] == "native_source_changed" and "purchase_pdf" not in rejected
        proof = matched["purchase_pdf"]
        assert proof == {"file": "purchase-001.pdf", "page": 1, "sha256": _sha256(purchase_pdf)}
        assert _sha256(Path(result["report"]).parent / proof["file"]) == proof["sha256"]
        html = Path(result["report"]).read_text(encoding="utf-8")
        assert all(text in html for text in ("历史采购图差异", "S45C", "AL6061", "purchase-001.pdf#page=1", "已核对采购 BOM", "第 25 行"))
        model_evidence, = row["historical_production_review"]
        assert model_evidence == {"model": str(original), "status": "source_matched", "reference": production}
        assert all(text in html for text in ("历史采购与变更记录", "图号为 A0 · 待核", "第 15 行", "取消或入库", "Unit-1/Plate-2"))
        assert all(text in html for text in ("历史装配接口量测", "接口间隙", "0.50 mm", "核对气缸端位"))
        session = svc._session()
        session.edits.append({"file": part.name, "description": "Edit plate", "findings": [], "regen": {"status": "ok"},
                              "refreshed": [{"file": path.name, "status": "ok", "pdf_inspection": {"page_count": 2},
                                             "pdf_native_sha256": {path.name: _sha256(path), part.name: "0" * 64}}]})
        review_with_edit = svc.prepare_review()
        edit, = json.loads(Path(review_with_edit["evidence"]).read_bytes())["edits"]
        refreshed, = edit["refreshed"]
        assert refreshed["input_match"]["changed_files"] == [str(part)]
        assert refreshed["input_match"]["status"] == "changed" and refreshed["current_pdf"] == "001.pdf"
        edit_html = Path(review_with_edit["report"]).read_text(encoding="utf-8")
        assert all(label in edit_html for label in ("改版更新结果", "输入已有变化", "改版 PDF 2 页", "当前 PDF"))
        session.edits.pop()
        bom_stat = procurement.stat()
        procurement.write_bytes(b"A1")
        utime(procurement, ns=(bom_stat.st_atime_ns, bom_stat.st_mtime_ns))
        revised_bom = svc.prepare_review()
        revised_row, = json.loads(Path(revised_bom["evidence"]).read_bytes())["drawings"]
        historical = revised_row["historical_purchase_review"][0]
        assert historical["status"] == "revision_source_unverified"
        assert historical["revision_source"]["status"] == "source_changed" and historical["purchase_pdf"] == proof
        changed_bom_html = Path(revised_bom["report"]).read_text(encoding="utf-8")
        assert "版次待核" in changed_bom_html and "内容校验和已变化" in changed_bom_html
        assert "已核对采购 BOM" not in changed_bom_html and "S45C" in changed_bom_html
        procurement.write_bytes(b"A0")
        utime(procurement, ns=(bom_stat.st_atime_ns, bom_stat.st_mtime_ns))

        no_differences = {**reference, "review_items": []}
        index[0]["drawing_title_block_references"][0] = no_differences
        svc.learned._write("index.json", index)
        no_differences_review = svc.prepare_review()
        report, = json.loads(Path(no_differences_review["evidence"]).read_bytes())["drawings"]
        assert report["historical_purchase_review"][0]["revision_source"]["status"] == "verified"

        original_pdf = purchase_pdf.read_bytes()
        original_stat = purchase_pdf.stat()
        assert original_pdf.startswith(b"%PDF-1.") and original_pdf[7:8] != b"6"
        purchase_pdf.write_bytes(original_pdf[:7] + b"6" + original_pdf[8:])
        utime(purchase_pdf, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        assert purchase_pdf.stat().st_size == original_stat.st_size
        replaced = svc.prepare_review()
        replaced_row, = json.loads(Path(replaced["evidence"]).read_text(encoding="utf-8"))["drawings"]
        missing = replaced_row["historical_purchase_review"][0]
        assert missing["status"] == "purchase_pdf_unavailable" and "内容校验和" in missing["message"]
        assert not list(Path(replaced["report"]).parent.glob("purchase-*.pdf"))
        purchase_pdf.write_bytes(b"updated purchase drawing")
        index[0]["production_references"] = {**production, "source_sha256": "0" * 64}
        svc.learned._write("index.json", index)
        changed = svc.prepare_review()
        changed_row, = json.loads(Path(changed["evidence"]).read_text(encoding="utf-8"))["drawings"]
        assert changed["verified_pdfs"] == 1
        assert changed_row["historical_purchase_review"][0]["status"] == "purchase_pdf_unavailable"
        assert changed_row["historical_production_review"][0]["status"] == "native_source_changed"
        changed_html = Path(changed["report"]).read_text(encoding="utf-8")
        assert all(label not in changed_html for label in ("Unit-1/Plate-2", "历史装配接口量测", "0.50 mm", "核对气缸端位"))
        assert not list(Path(changed["report"]).parent.glob("purchase-*.pdf"))
    if fault == "dangling":
        repaired = True
        path.write_bytes(before[path] + b"\n")
        revised = svc.prepare_review(compare_to=result["evidence"])
        report = Path(revised["report"])
        comparison = json.loads(Path(revised["evidence"]).read_text(encoding="utf-8"))["comparison"]
        compared, = comparison["drawings"]
        assert compared["native_file_changed"] and not compared["unavailable"]
        assert compared["note_property_links_available"]
        dimension, note, material = compared["changes"]
        assert dimension["id"] == "D14" and not dimension["before"]["associative"] and dimension["after"]["associative"]
        assert note["before"]["text"] == "2027/02/04" and note["after"]["text"] == "2027/03/18"
        assert note["property_change"] == "last_saved_date_link"
        assert material["property_change"] == "binding_changed"
        assert material["before"] == {"text": "A3", "property_links": [{"scope": "PRPSHEET", "name": "材料"}]}
        assert material["after"] == {"text": "A3"}
        assert all((report.parent / compared[key]).is_file() for key in ("before_pdf", "after_pdf"))
        html = report.read_text(encoding="utf-8")
        assert all(label in html for label in ("改前与改后", "链接到上次保存日期", "属性关联表达式变化", "图页模型属性 · 材料"))
        assert (report.parent / comparison["baseline"]).read_bytes() == Path(result["evidence"]).read_bytes()

        baseline_pdf = Path(result["report"]).parent / row["pdf"]["file"]
        baseline_pdf.write_bytes(b"changed after verification")
        with pytest.raises(CadError, match="cannot use the selected review baseline") as rejected:
            svc.prepare_review(compare_to=result["evidence"])
        assert "baseline PDF changed after verification" in rejected.value.hint


@pytest.mark.parametrize("fault", [None, "automatic", "unconfirmed", "quantity", "placeholder", "parts_only",
                                   "suppressed", "missing", "combined_label", "wrong_combined_label"])
def test_sw_assembly_review_packages_verified_bom_and_interference(sw_svc, tmp_path, monkeypatch, fault):
    from cadmcp.adapters.base import DrawingReferenceReadback
    from cadmcp.changeset import _sha256
    from cadmcp.learn.store import Learned
    from cadmcp.native_bom import DrawingBomRow, NativeBomOccurrence, review_parts_only_drawing

    svc, adapter = sw_svc
    source = tmp_path / "source"
    first = _write_native_references(source / "plate.SLDPRT")
    second = _write_native_references(source / "pad.SLDPRT")
    alternate = [_write_native_references(source / "alternate.SLDPRT")] if fault in {"suppressed", "missing"} else []
    assembly = _write_native_references(source / "fixture.SLDASM", first, second, *alternate)
    drawing = _write_native_references(source / "fixture.SLDDRW", assembly)
    svc.policy.read_allow.append(source)
    adapter.sw = _reference_com(lambda _: True)
    svc.change_begin("AssemblyReview", sources=[str(source)])
    work = svc._session().work
    plate, pad, master, draft = (work / path.name for path in (first, second, assembly, drawing))
    if fault == "missing":
        recorded = assembly.stat()
        production = {"drawing_code": "FX", "purchasing_rows": [],
                      "source_stats": {"size": recorded.st_size, "mtime": int(recorded.st_mtime)},
                      "source_sha256": _sha256(assembly),
                      "assembly_interface_evidence": {
                          "assembly": str(assembly), "configuration": "Production", "scope": "静态构型",
                          "measurements": [{"label": "夹具工作高度", "result": "19 mm"}],
                      }}
        svc.learned = Learned(tmp_path / "learned")
        svc.learned._write("index.json", [{"file": str(assembly), "production_references": production}])
    if fault == "placeholder":
        svc._session().placeholders["plate-placeholder"] = plate
    shape = {master: {plate, pad}, draft: {master}}
    parts = (NativeBomOccurrence(plate, "part", "plate-1", "Default", {"partno": "PL", "description": "Plate"}),
             NativeBomOccurrence(pad, "part", "pad-1", "Default", {"partno": "PD", "description": "Pad"}))
    root = NativeBomOccurrence(master, "assembly", "", "Production", {"partno": "FX", "description": "Fixture"}, children=parts)
    rows = [DrawingBomRow(7, "PL", 2 if fault == "quantity" else 1, plate, "Default", ("plate-1",)),
            DrawingBomRow(9, "PD", 1, pad, "Default", ("pad-1",))]
    if fault in {"combined_label", "wrong_combined_label"}:
        rows = [DrawingBomRow(7, "", 1, plate, "Default", ("plate-1",),
                              displayed_label="PL Plate" if fault == "combined_label" else "PD Pad"),
                DrawingBomRow(9, "", 1, pad, "Default", ("pad-1",), displayed_label="pad")]
    hit = {"components": ["plate-1", "pad-1"], "volume_mm3": 32.5,
           "location": {"centroid_mm": [1., -2., 3.], "body_box_mm": [0., -3., 2., 2., -1., 4.]}}

    def verify_drawing(path, expected):
        assert path == draft and expected == {master}
        table = {"rows": [{"item": 7}]}
        if fault == "parts_only":
            shown = [{"item": "7", "label": "Plate", "quantity": "2",
                      "members": [{"file": str(plate), "configuration": "Default", "instance": "plate-1",
                                   "active": True, "part_no": "PL"}]},
                     {"item": "9", "label": "Pad", "quantity": "1",
                      "members": [{"file": str(pad), "configuration": "Default", "instance": "pad-1",
                                   "active": True, "part_no": "PD"}]}]
            table["parts_only_review"] = [{"feature": "BOM1", "configuration": "Production",
                                           **review_parts_only_drawing(shown, [{"item": "7", "occurrences": ["plate-1"]}])}]
        return {"kind": "drawing", "source": "cad", "file": str(draft), "references": [str(master)],
                "dangling": 0, "dangling_annotations": [], "native_bom": table}

    def export(path, out, preload, expected):
        declared = {**shape, master: shape[master] | {work / part.name for part in alternate}}
        assert path == draft and not preload and expected == declared
        out.write_bytes(drawing_pdf_bytes((297, 210)))
        if fault == "suppressed":
            return out, DrawingReferenceReadback(shape, {master: {work / alternate[0].name}})
        if fault == "missing":
            return out, DrawingReferenceReadback(shape, {})
        return out, expected

    def measure(path, preload):
        assert path == master and not preload
        return {"file": str(master), "references": list(map(str, (plate, pad))),
                "interferences": [] if fault == "unconfirmed" else [hit],
                "unconfirmed_interferences": [{"components": hit["components"]}] if fault == "unconfirmed" else []}

    monkeypatch.setattr(adapter, "read_cold_native", verify_drawing)
    monkeypatch.setattr(adapter, "drawing_pdf_sheets", lambda _: ((297, 210),))
    monkeypatch.setattr(adapter, "export_working_pdf", export)
    monkeypatch.setattr(adapter, "measure_edit_interference", measure)
    monkeypatch.setattr(adapter, "read_assembly_bom", lambda *_: root)
    monkeypatch.setattr(adapter, "read_drawing_bom", lambda *args: rows)
    if fault == "automatic":
        session = svc._session()
        session.restored_native_pdfs[draft.name] = {"file": draft.name}
        session.source_paths.clear()
    if fault is None:
        pad.write_text("[]\n", encoding="utf-8")
    before = {path: _sha256(path) for path in (plate, pad, master, draft)}
    if fault is None:
        session = svc._session()
        session.edits.append({"file": plate.name, "description": "Edit plate", "findings": [], "regen": {"status": "ok"},
                              "refreshed": [{"file": master.name, "status": "ok"}, {"file": draft.name, "status": "ok"}]})
        result = svc.prepare_review()
        only_drawings = svc.prepare_review(assemblies=[])
        assert "assemblies" not in only_drawings and only_drawings["verified_pdfs"] == 1
        expected_scope = "edited"
    elif fault in {"automatic", "parts_only", "quantity"}:
        result = svc.prepare_review()
        expected_scope = "automatic"
    else:
        if fault == "missing":
            assert "assemblies" not in svc.prepare_review()
        result = svc.prepare_review(assemblies=[master.name, str(master)])
        expected_scope = "requested"
    review = json.loads(Path(result["evidence"]).read_text(encoding="utf-8"))
    assert review["assembly_review_scope"] == expected_scope
    reviewed, = review["assemblies"]
    bom, *fallback = reviewed["boms"]
    assert result["assemblies"] == 1
    if fault == "missing":
        inspected, = review["drawings"]
        assert inspected["pdf"]["status"] == "failed" and result["pending_native_drawings"] == [str(draft)]
        assert bom["status"] == "verified" and "drawing_bom_verification" not in bom
        history, = reviewed["historical_production_review"]
        assert history == {"model": str(assembly), "status": "source_matched", "reference": production}
        assert "夹具工作高度" in Path(result["report"]).read_text(encoding="utf-8")
        return
    if fault == "suppressed":
        inspected, = review["drawings"]
        assert inspected["pdf"]["suppressed_native_references"] == {str(master): [str(work / alternate[0].name)]}
        assert str(work / alternate[0].name) in inspected["pdf"]["native_sha256"]
        assert {row["source_file"] for row in bom["imported_sources"]} == {str(first), str(second)}
        assert "1 项构型压缩引用" in Path(result["report"]).read_text(encoding="utf-8")
    assert reviewed["interference"]["status"] == ("incomplete" if fault in {"unconfirmed", "placeholder"} else "verified")
    if fault == "placeholder":
        assert reviewed["interference"]["known_placeholder_files"] == [str(plate)]
    assert reviewed["interference"]["native_sha256"] == {str(path): before[path] for path in (master, plate, pad)}
    if fault != "parts_only":
        assert bom["drawing"] == str(draft)
    if fault == "quantity":
        assert bom["status"] == "failed" and "quantity for PL is 2" in bom["error"]["message"]
        assembly_only, = fallback
        assert assembly_only["status"] == "verified" and "drawing_bom_verification" not in assembly_only
        assert (Path(result["report"]).parent / assembly_only["workbook"]).is_file()
    elif fault == "wrong_combined_label":
        assert bom["status"] == "failed" and "label for item 7 differs" in bom["error"]["message"]
        assembly_only, = fallback
        assert assembly_only["status"] == "verified"
    elif fault == "combined_label":
        assert not fallback and bom["status"] == "verified"
        assert [(row["part_no"], row["displayed_label"]) for row in bom["drawing_bom_verification"]["rows"]] == [
            ("PL", "PL Plate"), ("PD", "pad")]
    elif fault == "parts_only":
        assert not fallback and bom["status"] == "verified" and "drawing_bom_verification" not in bom
        reviewed_table, = reviewed["parts_only"]
        assert reviewed_table["status"] == "incomplete" and reviewed_table["drawing_sha256"] == before[draft]
        assert reviewed_table["matched_occurrences"] == 2 and reviewed_table["rows"][0]["assembly_matched_qty"] == 1
        assert reviewed_table["findings"][0]["kind"] == "quantity_mismatch"
        assert reviewed_table["items_without_verified_balloon"] == [9]
        assert (Path(result["report"]).parent / reviewed_table["workbook"]).is_file()
    else:
        assert not fallback
        file = Path(result["report"]).parent / bom["workbook"]
        assert bom["status"] == "verified" and bom["source"] == "cad" and bom["configuration"] == "Production"
        assert bom["sha256"] == _sha256(file)
        assert bom["drawing_bom_verification"]["sha256"] == before[draft]
        assert [line["item"] for line in bom["drawing_bom_verification"]["rows"]] == [7, 9]
    html = Path(result["report"]).read_text(encoding="utf-8")
    if fault is None:
        hit["location"]["centroid_mm"][0] = 1.25
        revised = svc.prepare_review(assemblies=[master.name], compare_to=result["evidence"])
        delta, = json.loads(Path(revised["evidence"]).read_text(encoding="utf-8"))["comparison"]["assembly_interferences"]
        assert delta["status"] == "changed" and delta["matched_count"] == 0
        assert delta["before_only"][0]["centroid_mm"] == [1., -2., 3.]
        assert delta["after_only"][0]["centroid_mm"] == [1.25, -2., 3.]
        assert "仅改前 1 处，仅改后 1 处" in Path(revised["report"]).read_text(encoding="utf-8")
        sources = {Path(row["file"]): row for row in bom["imported_sources"]}
        assert sources[plate] == {"file": str(plate), "source_file": str(first), "configuration": "Default",
                                  "native_sha256": before[plate], "source_sha256": _sha256(first), "status": "matches_import",
                                  "quantity": 1, "occurrence_paths": [["plate-1"]],
                                  "drawing_items": [{"item": 7, "part_no": "PL", "qty": 1}]}
        assert sources[pad]["source_file"] == str(second) and sources[pad]["status"] == "workspace_changed"
        assert sources[pad]["source_sha256"] == _sha256(second) and sources[pad]["native_sha256"] == before[pad]
        assert "装配明细引用的导入件" in html and "工作模型已修改" in html
    assert "干涉形心 XYZ（mm）" in html and ("待定位" if fault == "unconfirmed" else "1.00, -2.00, 3.00") in html
    assert ("疑似干涉" if fault == "unconfirmed" else "32.5") in html
    assert {path: _sha256(path) for path in before} == before


@pytest.mark.parametrize("fault", [None, "same_number", "wrong_path", "changed_after_read"])
def test_sw_native_bom_uses_actual_occurrence_configurations(sw_svc, tmp_path, monkeypatch, fault):
    from csv import DictReader

    from cadmcp.changeset import _sha256

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    work = Path(svc.change_begin("NativeBOM")["workspace"]) / "work"
    fastener = _write_native_references(work / "Fastener.SLDPRT")
    skipped = _write_native_references(work / "Reference.SLDPRT")
    sub = _write_native_references(work / "Carrier.SLDASM", fastener)
    assembly = _write_native_references(work / "Fixture.SLDASM", sub, fastener, skipped)

    def document(path, configuration, fields):
        def manager(name):
            props = fields.get(name, {})
            return SimpleNamespace(GetNames=lambda: tuple(props), Get6=lambda key, cached: (2, props[key], props[key], True, False))
        return SimpleNamespace(GetPathName=lambda: str(path), ConfigurationManager=SimpleNamespace(
            ActiveConfiguration=SimpleNamespace(Name=configuration)), Extension=SimpleNamespace(
                CustomPropertyManager=manager, CreateMassProperty=lambda: SimpleNamespace(Mass=0.25)))

    master = document(assembly, "Production", {"": {"PartNo": "FX", "Description": "Fixture"}})
    carrier = document(sub, "Assembled", {"": {"PartNo": "CR", "Description": "Carrier"}})
    measured_file = tmp_path / fastener.name if fault == "wrong_path" else fastener
    hardware = document(measured_file, "Full", {"": {"PartNo": "F", "Description": "Screw", "CADMCP_BOM_KIND": "purchased",
                                                       "Vendor": "Catalog", "Material": "steel", "名称": "“图样名称”",
                                                       "材料": "template material"},
                                                 "Half": {"PartNo": "F" if fault == "same_number" else "F-H",
                                                          "名称": "Short screw"}})
    exclusions = []

    def configuration_array(flags, names):
        assert flags == 0x2008  # VT_ARRAY | VT_BSTR
        return names

    def component(name, doc, configuration, children=(), *, excluded=False, suppressed=False):
        def exclude(option, configurations):
            assert option == 3 and configurations in {("Production",), ("Assembled",)}
            exclusions.append((name, configurations[0]))
            return (excluded,)
        return SimpleNamespace(Name2=name, GetModelDoc2=lambda: doc, GetSuppression2=lambda: 0 if suppressed else 2,
                               GetExcludeFromBOM2=exclude, ReferencedConfiguration=configuration, GetChildren=lambda: children)

    nested = [component("Screw-1", hardware, "Full"), component("Screw-2", hardware, "Full")]
    root_components = [component("Carrier-1", carrier, "Assembled", nested), component("Carrier-2", carrier, "Assembled", nested),
                       component("Alt-1", hardware, "Half"), component("Gauge", None, "Default", excluded=True),
                       component("Suppressed", None, "Default", suppressed=True)]
    master.GetComponents = lambda top: root_components

    @contextmanager
    def document_context(file):
        assert file == assembly
        yield SimpleNamespace(model=master, native_references=lambda **kw: ([], []), _k=lambda _, default: default,
                              _qi=lambda model, interface: model,
                              pythoncom=SimpleNamespace(VT_ARRAY=0x2000, VT_BSTR=8),
                              win32=SimpleNamespace(VARIANT=configuration_array))
        if fault == "changed_after_read":
            fastener.write_bytes(b"changed")

    monkeypatch.setattr(adapter, "_native_document", document_context)
    if fault:
        issue = {"same_number": "identifies different files or configurations", "wrong_path": "loaded an unexpected component",
                 "changed_after_read": "changed while reading the BOM"}[fault]
        if fault == "changed_after_read":
            with pytest.raises(CadError, match="changed while reading balloon targets"):
                svc.read_balloon_children(assembly.name, "Carrier-1")
            _write_native_references(fastener)
        with pytest.raises(CadError, match=issue):
            svc.export_bom(file=assembly.name, fmt="csv")
        assert not list(svc._session().out.rglob("*.csv"))
        return

    result = svc.export_bom(file=assembly.name, fmt="csv")
    assert result["bom_source"] == "cad" and result["configuration"] == "Production"
    assert {row["part_no"]: row["total_qty"] for row in result["bom"]} == {"CR": 2, "F": 4, "F-H": 1}
    assert {row["part_no"]: row["title"] for row in result["purchase"]} == {"F": "Screw", "F-H": "Short screw"}
    assert {row["part_no"]: row["unit_mass_kg"] for row in result["purchase"]} == {"F": 0.25, "F-H": None}
    assert set(result["native_sha256"]) == set(map(str, (assembly, sub, fastener)))
    targets = svc.read_balloon_children(assembly.name, "Carrier-1")
    assert targets["scope_configuration"] == "Assembled" and targets["configuration"] == "Production"
    assert targets["scope_part_no"] == "CR"
    assert targets["inventory"] == {f"Screw-{i}": [_sha256(fastener), "Full"] for i in (1, 2)}
    assert targets["assembly_sha256"] == _sha256(assembly)
    all_targets = svc.read_balloon_children(assembly.name)["inventory"]
    assert len(all_targets) == 5 and all_targets["Alt-1"] == [_sha256(fastener), "Half"]
    assert "Carrier-2/Screw-1" in all_targets
    with pytest.raises(CadError):
        svc.read_balloon_children(assembly.name, "Gauge")
    assert ("Screw-1", "Assembled") in exclusions and ("Gauge", "Production") in exclusions
    assert all(name != "Suppressed" for name, _ in exclusions)
    assert len(result["files"]) == 3 and result["raw_material"] == []
    with Path(result["file"]).open(encoding="utf-8-sig", newline="") as csv_file:
        assert [(row["图号/编码"], row["数量"], row["总数"]) for row in DictReader(csv_file)] == [
            ("FX", "1", "1"), ("F-H", "1", "1"), ("CR", "2", "2"), ("F", "2", "4")]

    drawing = _write_native_references(work / "Fixture.SLDDRW", assembly)
    copied = _write_native_references(work / "Other.SLDASM")
    matrix = [["17", "CR", "2", ""], ["6", "F-H", "1", "steel"], ["序号", "代号", "数量", "材料"]]
    row_members = [root_components[:2], [root_components[2]]]
    feature = SimpleNamespace(TableType=2, GetConfigurationCount=lambda only: 1, GetReferencedModelName=lambda: str(assembly))

    def get_components(row, configuration):
        assert configuration == "Production"
        return row_members[row]

    table = SimpleNamespace(Type=2, BomFeature=feature, GetAnnotation=lambda: "visible", GetHeaderStyle=lambda: 2,
                            GetHeaderCount=lambda: 1, TotalRowCount=3, TotalColumnCount=4, RowHidden=lambda _: False,
                            ColumnHidden=lambda _: False, DisplayedText2=lambda row, column, _: matrix[row][column],
                            GetComponents2=get_components)
    sheet = SimpleNamespace(GetTableAnnotations=lambda: [table])
    drawing_doc = SimpleNamespace(GetViews=lambda: [(sheet,)])
    changes_after_read = False

    @contextmanager
    def open_assembly_or_drawing(file):
        if file == drawing:
            yield SimpleNamespace(model=drawing_doc, native_references=lambda **kw: ([assembly], []),
                                  _k=lambda _, default: default, _qi=lambda model, interface: model,
                                  _native_annotation_visible=lambda _: True)
            if changes_after_read:
                drawing.write_bytes(b"overwritten")
        else:
            with document_context(file) as model:
                yield model

    monkeypatch.setattr(adapter, "_native_document", open_assembly_or_drawing)
    matched = svc.export_bom(file=assembly.name, fmt="csv", drawing=drawing.name)
    evidence = matched["drawing_bom_verification"]
    assert evidence["file"] == str(drawing) and matched["native_sha256"] == result["native_sha256"]
    assert [(row["item"], row["part_no"], row["qty"]) for row in evidence["rows"]] == [(6, "F-H", 1), (17, "CR", 2)]
    assert [(row["seq"], row["part_no"]) for row in matched["multilevel"]] == [
        ("", "FX"), ("6", "F-H"), ("17", "CR"), ("17.1", "F")]
    before = set(svc._session().out.rglob("*.csv"))
    matrix[0][2] = "3"
    with pytest.raises(CadError, match="drawing BOM quantity for CR is 3"):
        svc.export_bom(file=assembly.name, fmt="csv", drawing=drawing.name)
    matrix[0][2] = "2"
    matrix[1][3] = "aluminum"
    with pytest.raises(CadError, match="drawing BOM material for F-H differs"):
        svc.export_bom(file=assembly.name, fmt="csv", drawing=drawing.name)
    matrix[1][3] = "steel"
    row_members[0] = root_components[:1] * 2
    with pytest.raises(CadError, match="different assembly occurrences"):
        svc.export_bom(file=assembly.name, fmt="csv", drawing=drawing.name)
    row_members[0] = root_components[:2]
    _write_native_references(drawing, copied)
    with pytest.raises(CadError, match="does not reference only the selected saved assembly"):
        svc.export_bom(file=assembly.name, fmt="csv", drawing=drawing.name)
    _write_native_references(drawing, assembly)
    changes_after_read = True
    with pytest.raises(CadError, match="changed while reading the BOM"):
        svc.export_bom(file=assembly.name, fmt="csv", drawing=drawing.name)
    assert set(svc._session().out.rglob("*.csv")) == before


@pytest.mark.parametrize("fault", [None, "wrong_file", "original_source", "changed_part", "changed_library", "unsaved"])
def test_sw_checks_interference_using_saved_native_assembly_inputs(sw_svc, tmp_path, monkeypatch, fault):
    from cadmcp.changeset import _sha256

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    source = tmp_path / "source"
    library = tmp_path / "catalog"
    svc.policy.read_allow.extend([source, library])
    original = _write_native_references(source / "base.SLDPRT")
    insert = _write_native_references(library / "insert.SLDPRT")
    shared = _write_native_references(library / "mount.SLDASM", insert)
    nested = _write_native_references(source / "sub.SLDASM", original, shared)
    master = _write_native_references(source / "fixture.SLDASM", nested)
    session = svc.change_begin("InspectAssembly", [str(source)])
    work = Path(session["workspace"]) / "work"
    part, sub, assembly = (work / source.name for source in (original, nested, master))
    (work / "Unrelated.SLDDRW").write_text("unreadable drawing", encoding="utf-8")

    if fault == "unsaved":
        adapter.sw.GetDocuments = lambda: [SimpleNamespace(GetPathName=lambda: str(part), GetSaveFlag=lambda: True)]
    measured = []

    def measure(path, preload):
        assert path == assembly and not preload
        measured.append(path)
        if fault == "changed_part":
            part.write_bytes(b"replaced while measuring")
        if fault == "changed_library":
            insert.write_bytes(b"replaced while measuring")
        return {"file": str(master if fault == "wrong_file" else path),
                "references": list(map(str, (sub, original if fault == "original_source" else part, shared, insert))),
                "interferences": [{"components": ["base-1", "mount-1/insert-1"], "volume_mm3": 2.0}],
                "unconfirmed_interferences": [{"components": ["base-1", "pad-1"]}]}

    monkeypatch.setattr(adapter, "measure_edit_interference", measure)
    if fault:
        reason = {"wrong_file": "used unexpected native files", "original_source": "used unexpected native files",
                  "changed_part": "changed while measuring interference", "changed_library": "differs from its recorded SHA-256",
                  "unsaved": "has unsaved changes"}[fault]
        with pytest.raises(CadError, match=reason):
            svc.interference(file=master.name)
        assert bool(measured) == (fault != "unsaved")
        return
    expected = {str(path): _sha256(path) for path in (assembly, sub, part, shared, insert)}
    result = svc.interference(file=master.name)
    assert result["workspace_file"] == master.name and result["method"] == "exact" and result["count"] == 1
    assert result["native_sha256"] == expected and result["unconfirmed_interferences"]
    assert {str(path): _sha256(path) for path in (assembly, sub, part, shared, insert)} == expected
    with pytest.raises(CadError, match="is not an assembly"):
        svc.interference(file=original.name)
    with pytest.raises(CadError, match="provide either"):
        svc.interference(name="fixture", file=master.name)


@pytest.mark.parametrize("failure", ["missing-work-reference", "reference-not-written"])
def test_sw_publish_rebinds_nested_copies_and_retries_failed_preparation(sw_svc, tmp_path, monkeypatch, failure):
    from fake_pdf import draw_bom_pdf

    from cadmcp.changeset import _sha256

    svc, ad = sw_svc
    change = svc.change_begin("Archive")
    work = Path(change["workspace"]) / "work"
    part = _write_native_references(work / "parts" / "plate.SLDPRT")
    profile = _write_native_references(work / "library" / "frame.SLDLFP")
    library_part = _write_native_references(tmp_path / "library" / "insert.SLDPRT")
    external = _write_native_references(library_part.parent / "catalog.SLDASM", library_part)
    svc.policy.read_allow.append(external.parent)
    assembly = _write_native_references(work / "assembly" / "fixture.SLDASM", part, external, profile)
    drawing = _write_native_references(work / "drawings" / "fixture.SLDDRW", "../assembly/fixture.SLDASM")
    broken = work / "parts" / "missing.SLDPRT"
    if failure == "missing-work-reference":
        _write_native_references(assembly, part, external, profile, broken)
    ad.sw = _reference_com(lambda owner: failure != "reference-not-written" or owner.name != drawing.name)
    originals = {path: path.read_bytes() for path in (assembly, drawing, external)}
    release = svc.policy.release_root / "Archive" / "A"
    error = "unpackaged SolidWorks reference" if failure == "missing-work-reference" else "saved references differ after rebinding"
    sign_release_with_clear_assemblies(svc, monkeypatch)
    with pytest.raises(CadError, match=error):
        svc.commit("A")
    assert not release.exists() and not (release.parent / "revisions.json").exists()
    assert not list(release.parent.glob(".cadmcp-release-*"))
    assert svc.change_status()["committed"] is None
    assert all(path.read_bytes() == data for path, data in originals.items())

    _write_native_references(assembly, part, external, profile)
    ad.sw = _reference_com(lambda _owner: True)
    working = {path.relative_to(work).as_posix(): _sha256(path) for path in (part, assembly, drawing)}
    sign_release_with_clear_assemblies(svc, monkeypatch)
    result = svc.commit("A")
    assert Path(result["release"]) == release and result["rewritten_references"] == 3
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    references = manifest["release_references"]
    external_digests = {str(path): _sha256(path) for path in (external, library_part)}
    assert result["external_native_sha256"] == manifest["external_native_sha256"] == external_digests
    assert manifest["external_native_references"] == {str(external): [str(library_part)]}
    assert references["assembly/fixture.SLDASM"]["internal"] == ["library/frame.SLDLFP", "parts/plate.SLDPRT"]
    assert references["assembly/fixture.SLDASM"]["external"] == [str(external)]
    assert references["drawings/fixture.SLDDRW"]["internal"] == ["assembly/fixture.SLDASM"]
    for rel, digest in working.items():
        assert _sha256(work / rel) == digest
        if rel in references:
            assert references[rel]["work_sha256"] == digest
            assert references[rel]["sha256"] == _sha256(release / rel)
        else:
            assert _sha256(release / rel) == digest
    work.rename(work.with_name("work-offline"))
    for rel, expected in (("assembly/fixture.SLDASM", [release / "parts/plate.SLDPRT", external, release / "library/frame.SLDLFP"]),
                          ("drawings/fixture.SLDDRW", [release / "assembly/fixture.SLDASM"])):
        assert list(map(Path, _native_references(release / rel))) == expected
        assert all(path.is_file() for path in expected)

    source = release / drawing.relative_to(work)
    attempts = []
    mutate_during_export = False
    geometry = ()
    payload = None

    def export_published(drawing, fmt, out, package, graph):
        assert drawing == source and fmt == "pdf" and package == release
        assert graph[external] == {library_part}
        attempts.append(True)
        out.write_bytes(payload or drawing_pdf_bytes(title=f"Export {len(attempts)}"))
        if mutate_during_export:
            library_part.write_bytes(b"edited while exporting")
        return out

    def read_geometry(path, references):
        assert path == source and references == {release / "assembly/fixture.SLDASM"}
        return (), geometry

    monkeypatch.setattr(ad, "export_published", export_published)
    monkeypatch.setattr(ad, "read_drawing_bom_print_geometry", read_geometry)
    original = library_part.read_bytes()
    exported = svc.export_release(str(source), "pdf")
    assert exported["external_native_sha256"] == external_digests
    out = Path(exported["file"])
    approved = out.read_bytes()
    library_part.write_bytes(b"changed shared file")
    with pytest.raises(CadError, match="insert.SLDPRT differs from its recorded SHA-256"):
        svc.export_release(str(source), "pdf")
    assert len(attempts) == 1 and out.read_bytes() == approved
    with pytest.raises(CadError, match="insert.SLDPRT differs from its recorded SHA-256"):
        svc.writeback()
    library_part.write_bytes(original)

    mutate_during_export = True
    with pytest.raises(CadError, match="insert.SLDPRT differs from its recorded SHA-256"):
        svc.export_release(str(source), "pdf")
    assert len(attempts) == 2 and out.read_bytes() == approved
    library_part.write_bytes(original)

    mutate_during_export = False
    assert "drawing_pdf_inspection" not in references["drawings/fixture.SLDDRW"]
    outside = tmp_path / "legacy-outside.pdf"
    draw_bom_pdf(outside, inner_frame=True, balloon_center=(26, 115), balloon_labels=("4",))
    payload = outside.read_bytes()
    geometry = ({"page": 1, "sheet": "Sheet1", "view": "Front", "item": "4", "name": "Note24",
                 "position_mm": [25.5, 117.]},)
    with pytest.raises(CadError, match="BOM balloons outside the printed inner frame") as rejected:
        svc.export_release(str(source), "pdf")
    assert rejected.value.details["balloon_frame_print_checks"][0]["balloons"][0]["clearance_mm"] == -1.5
    assert out.read_bytes() == approved


@pytest.mark.parametrize("fault", [None, "datums", "references", "datum_label", "ra_value", "general_mark", "general_leader"])
def test_sw_release_requires_measured_registered_tolerances(sw_svc, monkeypatch, fault):
    from scripts.win.accept_commercial import file_digest, fixture, planned_plate_tolerances

    svc, adapter = sw_svc
    svc.change_begin("SwPrecisionRelease")
    regen = {"status": "ok", "errors": [], "warnings": []}
    monkeypatch.setattr(adapter, "build_part", lambda spec, model, work: BuildResult(
        _write_native_references(work / f"{spec.name}.SLDPRT"), regen))
    monkeypatch.setattr(adapter, "build_drawing", lambda plan, source, work, model: BuildResult(
        _write_native_references(work / f"{plan.name}.SLDDRW", source), regen))
    plate, _, _ = fixture("swprecision", precision=True, surface_finish=True)
    part = svc.build(PartSpec.model_validate(plate))
    drawing = svc.build(DrawingSpec(model=part["name"]))
    plan = svc.get_model(drawing["name"])["plan"]
    pdf = drawing_pdf_bytes(plan["sheet_size"])
    adapter.sw = _reference_com(lambda _: True)
    release = svc.policy.release_root / "SwPrecisionRelease" / "A"
    observed = []
    compared = []

    def target(path, number, *, in_model=False):
        folder_tag = 5 if path.parent == release else 9 if "deliveries" in path.parts else 13 if "received" in path.parts else 21
        owner = str(path.parent / Path(part["file"]).name) if in_model else ""
        return json.dumps([owner, bytes((number, folder_tag)).hex()])

    def datum_tags(path):
        return [{"kind": "datum", "id": f"Datum{label}", "sheet": 1, "view": "Front", "references": 1,
                 "dangling": False, "content": {"label": label}, "targets": [target(path, index, in_model=True)]}
                for index, label in enumerate((row["name"] for row in plate["datums"]), 5)]

    def surface_finishes(path):
        return [{"kind": "surface_finish", "id": "Roughness1", "sheet": 1, "view": "Front", "references": 1,
                 "dangling": False, "targets": [target(path, 7, in_model=True)], "content": {"roughness_text": "Ra 1.6"}},
                {"kind": "surface_finish", "id": "GeneralFinish", "sheet": 1, "view": "Sheet1", "references": 0,
                 "dangling": False, "targets": [], "content": {"roughness_text": "3.2", "scope": "general",
                                                               "material_removal": "unspecified", "leaders": 0}}]

    def frames(path):
        rows = []
        for number, native in enumerate(planned_plate_tolerances(plate), 1):
            attached = native.pop("attached")
            token = target(path, number, in_model=number == 1)
            rows.append({"kind": "gtol", "id": f"GTOL{number}", "sheet": 1, "view": "Front", "dangling": False,
                         "references": int(attached), "content": {"symbol": native["type"]}, "tolerance": native,
                         "targets": [token] if attached else []})
        return rows

    def cold_read(path, references):
        model = release / Path(part["file"]).name
        assert path.parent == release and references == {model} and not (release / "change_report.json").exists()
        observed.append(path)
        rows = frames(path)
        tags = datum_tags(path)
        finishes = surface_finishes(path)
        if fault == "datums":
            rows[-1]["tolerance"]["datums"].reverse()
        if fault == "datum_label":
            tags[0]["content"]["label"] = "F"
        if fault == "ra_value":
            finishes[0]["content"]["roughness_text"] = "Ra 6.3"
        if fault == "general_mark":
            finishes[1]["content"]["material_removal"] = "prohibited"
        if fault == "general_leader":
            finishes[1]["content"]["leaders"] = 1
        return {"kind": "drawing", "source": "cad", "file": str(path), "unresolved_references": [],
                "references": [] if fault == "references" else [str(model)], "tolerance_frames": rows, "datum_tags": tags,
                "surface_finishes": finishes}

    load_drawing = cold_read

    @contextmanager
    def native_drawing(path):
        master = path.parent / Path(part["file"]).name
        ex = SwExecutor.__new__(SwExecutor)
        ex.pythoncom = SimpleNamespace(VT_ARRAY=8192, VT_UI1=17)
        ex.win32 = SimpleNamespace(VARIANT=lambda _type, value: value)

        def document(owner):
            def same_persistent_id(old, new):
                compared.append((owner, old, new))
                return int(old[0] == new[0])

            return SimpleNamespace(Extension=SimpleNamespace(IsSamePersistentID=same_persistent_id))

        ex.model = document(path)
        ex.sw = SimpleNamespace(GetOpenDocumentByName=lambda name: document(master) if name == str(master) else None)
        ex.read_native_document = lambda: load_drawing(path, {master})
        yield ex

    monkeypatch.setattr(adapter, "_native_document", native_drawing)
    monkeypatch.setattr(adapter, "_read_native_document", lambda ex: ex.read_native_document())
    monkeypatch.setattr(adapter, "stamp_release_drawing", lambda path, planned, _: (
        (path.parent / f"{planned.name}.pdf").write_bytes(pdf) and path))
    monkeypatch.setattr(adapter, "export_published", lambda source, fmt, target, root, refs: target.write_bytes(pdf) and target)
    if fault:
        message = "could not verify the archived native drawing" if fault == "references" else "native tolerance verification failed"
        sign_release(svc)
        with pytest.raises(CadError, match=message):
            svc.commit("A", verify_drawing_tolerances=True)
        assert not release.exists()
    else:
        sign_release(svc)
        published = svc.commit("A", verify_drawing_tolerances=True)
        filename = published["published_files"][drawing["name"]]
        assert published["verified_tolerance_drawings"] == [filename]
    assert observed == [release / Path(drawing["file"]).name]
    if fault is not None:
        return

    def contents(folder):
        return {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()}

    archive = contents(release)
    sent = svc._session().out / "deliveries" / "SwPrecisionRelease" / "A"
    received = svc._session().out / "received" / "SwPrecisionRelease" / "A"
    fail_at = sent

    def read_delivery_file(path, references):
        info = {"source": "cad", "file": str(path), "unresolved_references": [], "references": [str(ref) for ref in references]}
        if path.name != filename:
            return {**info, "kind": "part", "bbox_mm": [80, 50, 12], "volume_mm3": 10}
        rows = frames(path)
        finishes = surface_finishes(path)
        if path.parent == fail_at == sent:
            owner, _ = json.loads(finishes[0]["targets"][0])
            finishes[0]["targets"][0] = json.dumps([owner, "feff"])
        elif path.parent == fail_at == received:
            rows[0]["targets"][0] = None
        elif path.parent.name == fail_at:
            rows[0]["id"] = "replacement-with-the-same-tolerance"
        return {**info, "kind": "drawing", "view_count": 2, "revision": "A", "tolerance_frames": rows,
                "datum_tags": datum_tags(path), "surface_finishes": finishes}

    load_drawing = read_delivery_file
    monkeypatch.setattr(adapter, "read_cold_native", read_delivery_file)
    with pytest.raises(CadError, match="reference_retargeted"):
        svc.pack_release("SwPrecisionRelease", "A")
    assert not sent.exists() and contents(release) == archive
    fail_at = received
    packet = svc.pack_release("SwPrecisionRelease", "A")
    incoming = sent.rename(sent.with_name("incoming"))
    transfer = contents(incoming)
    with pytest.raises(CadError, match="reference_identity_unverified"):
        svc.receive_delivery(str(incoming))
    assert not received.exists() and contents(incoming) == transfer

    report = incoming / "delivery_report.json"
    invalid = json.loads(report.read_bytes())
    invalid["drawing_tolerance_verifications"][filename]["archive_native_sha256"][filename] = "0" * 64
    report.write_text(json.dumps(invalid), encoding="utf-8")
    with pytest.raises(CadError, match="delivered tolerance evidence differs from native files"):
        svc.receive_delivery(str(incoming))
    report.write_bytes(transfer[Path(report.name)])
    fail_at = "work"
    receipt = svc.receive_delivery(str(incoming))
    proof = receipt["drawing_tolerance_verifications"][filename]
    assert proof["archive_attachment_targets"] == proof["verified_attachment_targets"] == 5
    assert proof["expected_datum_labels"] == ["A", "B"]
    assert proof["expected_surface_finishes"] == [
        {"ra_um": 1.6, "attached": True},
        {"ra_um": 3.2, "attached": False, "scope": "general", "material_removal": "unspecified"},
    ]
    assert all("/" not in target for row in proof["native_frames"] for target in row["targets"])
    assert any(owner.parent == received and old != new and old[0] == new[0] for owner, old, new in compared)
    assert proof["archive_native_sha256"] == packet["drawing_tolerance_verifications"][filename]["archive_native_sha256"]
    assert proof["native_sha256"] == {name: receipt["files"][name]["sha256"] for name in published["published_files"].values()}
    opened = svc._session().id
    with pytest.raises(CadError, match="restored workspace drawing tolerances differ"):
        svc.change_begin("SwPrecisionRelease", base_delivery=str(received))
    assert svc._session().id == opened
    fail_at = None
    resumed = svc.change_begin("SwPrecisionRelease", base_delivery=str(received))
    restored = resumed["restored_drawing_tolerance_verifications"][filename]
    assert restored["verified_attachment_targets"] == 5
    assert restored["native_frames"][0]["targets"] != proof["native_frames"][0]["targets"]
    assert restored["archive_native_sha256"] == proof["archive_native_sha256"]
    assert restored["native_sha256"] == {name: file_digest(Path(resumed["workspace"]) / "work" / name)
                                         for name in proof["native_sha256"]}
    events = [entry for entry in svc._session().history() if entry["op"] == "restore_delivery"]
    assert events[0]["result"]["drawing_tolerance_verifications"] == {filename: restored}
    assert contents(release) == archive and contents(incoming) == transfer

    monkeypatch.setattr(adapter, "read_native", lambda path: read_delivery_file(path, set()))
    reopened = svc.change_begin("SwPrecisionRelease", base_revision="A", existing="new")
    assert reopened["restored_drawing_tolerance_verifications"][filename]["verified_attachment_targets"] == 5
    manifest_path = release / "change_report.json"
    original_manifest = manifest_path.read_bytes()
    legacy_manifest = json.loads(original_manifest)
    legacy_proof = legacy_manifest["release_references"][filename]["drawing_tolerance_verification"]
    del legacy_proof["datum_tags"], legacy_proof["expected_datum_labels"]
    del legacy_proof["surface_finishes"], legacy_proof["expected_surface_finishes"]
    for row in legacy_proof["native_frames"]:
        del row["targets"]
    manifest_path.write_text(json.dumps(legacy_manifest), encoding="utf-8")
    legacy = svc.change_begin("SwPrecisionRelease", base_revision="A", existing="new")
    assert legacy["restored_drawing_tolerance_verifications"][filename]["verified_attachment_targets"] == 0
    manifest_path.write_bytes(original_manifest)


def test_sw_release_rejects_missing_pdf_view_even_when_the_page_has_geometry(sw_svc, monkeypatch):
    from cadmcp.changeset import _sha256
    from cadmcp.adapters.solidworks import revision as sw_revision
    from cadmcp.ir.drawing import view_paper_bounds
    from cadmcp.pdf_delivery import inspect_drawing_pdf
    from scripts.win.accept_commercial import fixture

    svc, adapter = sw_svc
    svc.change_begin("PrintedViews")
    regen = {"status": "ok", "errors": [], "warnings": []}
    monkeypatch.setattr(adapter, "build_part", lambda spec, model, work: BuildResult(
        _write_native_references(work / f"{spec.name}.SLDPRT"), regen))
    monkeypatch.setattr(adapter, "build_drawing", lambda plan, source, work, model: BuildResult(
        _write_native_references(work / f"{plan.name}.SLDDRW", source), regen,
        extra={"rendered": {"dim_refs": [dimension.ref for dimension in plan.dims]}}))
    part = svc.build(PartSpec.model_validate(fixture("print")[0]))
    drawing = svc.build(DrawingSpec(model=part["name"], views=[{"type": "front"}, {"type": "top"}]))
    plan = svc.get_model(drawing["name"])["plan"]
    adapter.sw = _reference_com(lambda _: True)
    adapter.sw.GetMathUtility = lambda: None
    release = svc.policy.release_root / "PrintedViews" / "A"
    previous = {path: path.read_bytes() for path in map(Path, (part["file"], drawing["file"]))}
    partial = drawing_pdf_views(plan["sheet_size"], plan["views"], omit="front")
    complete = drawing_pdf_views(plan["sheet_size"], plan["views"])
    output = partial
    rewrite_during_export = False

    def stamp(path, planned, _references):
        pdf = path.parent / f"{planned.name}.pdf"
        pdf.write_bytes(output)
        assert inspect_drawing_pdf(pdf, tuple(planned.sheet_size))["page_count"] == 1

    def export(source, fmt, target, root, references):
        assert source.parent == root and fmt == "pdf"
        assert references[source] == {root / Path(part["file"]).name}
        assert not (root / "delivery_report.json").exists()
        target.write_bytes(output)
        if rewrite_during_export:
            assert root.name == "work"
            (root / Path(part["file"]).name).write_bytes(b"changed by CAD during export")
        return target

    monkeypatch.setattr(adapter, "stamp_release_drawing", stamp)
    monkeypatch.setattr(adapter, "export_published", export)
    sign_release(svc)
    with pytest.raises(CadError, match="failed print validation") as rejected:
        svc.commit("A", verify_drawing_views=True)
    assert "incomplete printed view 'front'" in rejected.value.hint
    assert not release.exists() and not (release.parent / "revisions.json").exists()
    assert all(path.read_bytes() == data for path, data in previous.items())

    output = complete
    stale_dimensions = True
    stale_print = False
    extra_view = False
    first_angle = True

    @contextmanager
    def regenerate(path, references, *, readonly):
        assert readonly and (path.parent == release or path == Path(drawing["file"]))
        assert not (release / "change_report.json").exists()
        assert references == {path.parent / Path(part["file"]).name}
        ex = SimpleNamespace(rebuilt=False)

        def rebuild(mode):
            assert mode == 2
            ex.rebuilt = True
            return True

        ex.model = SimpleNamespace(Extension=SimpleNamespace(Rebuild=rebuild))
        ex._k = lambda _, default: default
        ex.drawing_annotation_references = lambda: []
        ex.verify_drawing_annotation_references = lambda annotations: {"dangling": 0}
        ex.native_references = lambda **kwargs: (list(references), [])
        ex.export_copy = lambda out, fmt: out.write_bytes(partial if stale_print else complete)
        width, height = plan["sheet_size"]
        outlines = {view["type"]: view_paper_bounds(view["origin_on_sheet"], view["size_mm"]) for view in plan["views"]}
        if extra_view:
            outlines["ManualNativeView"] = (width - 10, 20, width + 1, 40)
        sheet = SimpleNamespace(GetSize=lambda: (0, width / 1000, height / 1000),
                                GetProperties2=lambda: (11., 12., 1., 1., float(first_angle), width / 1000, height / 1000, 1.))
        views = [SimpleNamespace(Name=name, GetOutline=lambda box=box: tuple(value / 1000 for value in box))
                 for name, box in outlines.items()]
        ex._qi = lambda *_: SimpleNamespace(GetCurrentSheet=lambda: sheet, GetViews=lambda: [(sheet, *views)])
        yield ex

    monkeypatch.setattr(adapter, "_release_drawing", regenerate)
    monkeypatch.setattr(adapter, "_verify_staged_dependents", lambda *_: None)
    monkeypatch.setattr(sw_revision, "content", lambda ex, _: {"dimension": 12 if stale_dimensions and ex.rebuilt else 8})
    with pytest.raises(CadError, match="saved drawing content changed after regeneration"):
        svc.commit("A", verify_drawing_freshness=True)
    assert not release.exists() and all(path.read_bytes() == data for path, data in previous.items())
    stale_dimensions, stale_print = False, True
    with pytest.raises(CadError, match="printed drawing changed after regeneration"):
        svc.commit("A", verify_drawing_freshness=True)
    assert not release.exists()
    stale_print = False
    extra_view = True
    with pytest.raises(CadError, match="native layout verification failed") as rejected:
        svc.commit("A", verify_drawing_views=True, verify_native_layout=True)
    assert "ManualNativeView" in rejected.value.hint and "right 1 mm" in rejected.value.hint
    assert not release.exists() and not (release.parent / "revisions.json").exists()
    assert all(path.read_bytes() == data for path, data in previous.items())
    extra_view = False
    first_angle = False
    with pytest.raises(CadError, match="native layout verification failed") as rejected:
        svc.commit("A", verify_drawing_views=True, verify_native_layout=True)
    assert "native projection 'third_angle' differs from planned 'first_angle'" in rejected.value.hint
    assert not release.exists() and not (release.parent / "revisions.json").exists()
    first_angle = True
    from cadmcp.drawing_quality import planned_drawing_lengths

    native_lengths = planned_drawing_lengths(svc._get(drawing["name"]).resolved)
    bindings = {ref: {"id": ref, "view": dim["view"], "role": dim["view"]} for ref, dim in native_lengths.items()}
    archive_fault = "lost_original"
    measured_roots = []
    compared = []

    def targets(ref, *, edition=0, retargeted=False):
        first = "other edge" if retargeted else f"{ref} first edge"
        return [json.dumps(["drawing", (bytes([edition]) + edge.encode()).hex()]) for edge in (first, f"{ref} second edge")]

    @contextmanager
    def comparison_document(path):
        def same(first, second):
            compared.append(path)
            return int(getattr(first, "value", first)[1:] == getattr(second, "value", second)[1:])

        ex = adapter._executor()
        ex.model = SimpleNamespace(Extension=SimpleNamespace(IsSamePersistentID=same, GetPersistReference3=lambda edge: edge.encode()))
        ex.native_references = lambda **_: ([path.parent / Path(part["file"]).name], [])
        yield ex

    monkeypatch.setattr(adapter, "_native_document", comparison_document)
    with comparison_document(Path(drawing["file"])) as ex:
        annotation = SimpleNamespace(Visible=1, Layer="", IsDangling=lambda: False, GetAttachedEntities3=lambda: ["left", "right"])
        dimension = SimpleNamespace(FullName="D1@front@Plate", SystemValue=.08)
        display = SimpleNamespace(Type2=2, GetAnnotation=lambda: annotation, GetDimension2=lambda _: dimension,
                                  ShowDimensionValue=True, GetOverride=lambda: False)
        row = ex._native_view_dimension(display, SimpleNamespace(Name="front"), include_targets=True)
        assert row["attachment_targets"] == [json.dumps(["drawing", edge.encode().hex()]) for edge in ("left", "right")]

    def cold(source, references):
        assert source.parent == release or source == Path(drawing["file"])
        assert not (release / "change_report.json").exists()
        assert references == {source.parent / Path(part["file"]).name}
        measured_roots.append(source.parent)
        if archive_fault == "changed_working_file" and source.parent == release:
            path = Path(drawing["file"])
            path.write_bytes(previous[path] + b"\nExternal edit while verifying the archive")
        replacement = archive_fault in {"lost_original", "rebound_same_value"} and source.parent == release
        observed = ({**bindings, "overall_z": {**bindings["overall_z"], "id": "replacement"}}
                    if replacement and archive_fault == "rebound_same_value" else bindings)
        dimensions = [{"name": ref, "native_id": "replacement" if replacement and ref == "overall_z" else ref,
                       "kind": "linear", "view": row["view"], "value_mm": row["value_mm"], "nominal": True, "associative": True,
                       "attachment_targets": targets(ref, edition=int(source.parent == release),
                                                     retargeted=source.parent == release and archive_fault == "retargeted" and ref == "overall_z")}
                      for ref, row in native_lengths.items()]
        return {"kind": "drawing", "source": "cad", "file": str(source), "references": [str(path) for path in references],
                "view_count": 2, "dimensions": dimensions, "overall_dimension_bindings": observed}

    original_cold = adapter.read_cold_native
    monkeypatch.setattr(adapter, "read_cold_native", cold)
    with pytest.raises(CadError, match="native dimension verification failed") as rejected:
        svc.commit("A", verify_drawing_dimensions=True)
    assert "overall_z lost its original" in rejected.value.hint
    assert not release.exists() and not (release.parent / "revisions.json").exists()
    assert all(path.read_bytes() == data for path, data in previous.items())
    assert measured_roots == [Path(drawing["file"]).parent, release]
    archive_fault = "rebound_same_value"
    with pytest.raises(CadError, match="native dimension verification failed") as rejected:
        svc.commit("A", verify_drawing_dimensions=True)
    assert "overall_z changed its native dimension binding or view" in rejected.value.hint
    assert not release.exists() and not (release.parent / "revisions.json").exists()
    assert all(path.read_bytes() == data for path, data in previous.items())

    archive_fault = "retargeted"
    with pytest.raises(CadError, match="native dimension verification failed") as rejected:
        svc.commit("A", verify_drawing_dimensions=True)
    assert "overall_z changed native dimension attachments" in rejected.value.hint
    assert not release.exists() and not (release.parent / "revisions.json").exists()
    assert all(path.read_bytes() == data for path, data in previous.items())

    archive_fault = "changed_working_file"
    with pytest.raises(CadError, match="native files changed while publishing the measured drawing"):
        svc.commit("A", verify_drawing_dimensions=True)
    assert not release.exists() and not (release.parent / "revisions.json").exists()
    working_drawing = Path(drawing["file"])
    working_drawing.write_bytes(previous[working_drawing])

    archive_fault = None
    committed = svc.commit("A", verify_drawing_views=True, verify_drawing_freshness=True, verify_drawing_dimensions=True)
    monkeypatch.setattr(adapter, "read_cold_native", original_cold)
    name = drawing["name"]
    assert committed["verified_drawing_views"] == {name: [view["type"] for view in plan["views"]]}
    filename = committed["published_files"][name]
    report = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    record = report["release_references"][filename]
    inspection = record["drawing_pdf_inspection"]
    assert [view["view"] for view in inspection["printed_views"]] == committed["verified_drawing_views"][name]
    assert record["archived_pdf_verification"]["rendered_pages_match"]
    proof = record["drawing_regeneration_verification"]
    assert committed["regenerated_drawings"] == [filename]
    assert report["regenerated_drawings"] == committed["regenerated_drawings"]
    assert proof["native_content_match"] and proof["rendered_pages_match"]
    assert proof["native_sha256"] == {item: _sha256(release / item) for item in (filename, Path(part["file"]).name)}
    layout = record["native_drawing_layout"]
    assert committed["verified_native_drawing_layouts"] == [filename]
    assert layout["native_sha256"] == proof["native_sha256"]
    assert layout["projection"] == layout["planned_projection"] == "first_angle"
    assert {row["name"] for row in layout["views"]} == {"front", "top"}
    dimensions = record["drawing_dimension_verification"]
    assert report["verified_drawing_dimensions"] == committed["verified_drawing_dimensions"] == [filename]
    assert dimensions["native_sha256"] == proof["native_sha256"]
    assert dimensions["pdf_sha256"] == record["drawing_pdf"]["sha256"]
    assert dimensions["spec_sha256"] == report["spec_sha256"]
    assert dimensions["planned_lengths"] == native_lengths
    assert release / filename in compared
    assert all(row["attachment_targets"] == sorted(targets(row["ref"])) for row in dimensions["measurements"])
    assert dimensions["working"] == {"measurements": dimensions["measurements"],
                                     "native_sha256": {path.name: _sha256(path) for path in previous}}
    assert svc.export_release(str(release / filename), "pdf")["drawing_dimension_verification"] == dimensions
    change_report = release / "change_report.json"
    original_report_bytes = change_report.read_bytes()
    removed = dimensions["measurements"].pop()
    change_report.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(CadError, match="invalid native dimension evidence"):
        svc.pack_release("PrintedViews", "A")
    with pytest.raises(CadError, match="cannot verify archived native drawing dimensions"):
        svc.export_release(str(release / filename), "pdf")
    dimensions["measurements"].append(removed)
    change_report.write_bytes(original_report_bytes)
    source_digests = dimensions["working"]["native_sha256"]
    before = source_digests[filename]
    source_digests[filename] = "0" * 64
    change_report.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(CadError, match="working native dimension inputs differ"):
        svc.pack_release("PrintedViews", "A")
    with pytest.raises(CadError, match="cannot verify archived native drawing dimensions") as rejected:
        svc.export_release(str(release / filename), "pdf")
    assert "working native dimension inputs differ" in rejected.value.hint
    source_digests[filename] = before
    change_report.write_bytes(original_report_bytes)
    from cadmcp.release import verify_drawing_dimension_evidence

    working_proof = dimensions.pop("working")
    assert verify_drawing_dimension_evidence(report)[filename] == dimensions
    with pytest.raises(ValueError, match="working native dimension evidence does not cover"):
        verify_drawing_dimension_evidence(report, require_working=True)
    dimensions["working"] = working_proof
    spec = release / f"{name}.spec.json"
    saved_spec = spec.read_bytes()
    spec.write_bytes(saved_spec + b" ")
    with pytest.raises(CadError, match="cannot verify archived native drawing dimensions") as rejected:
        svc.export_release(str(release / filename), "pdf")
    assert "archived specification" in rejected.value.hint
    spec.write_bytes(saved_spec)
    layout["native_sha256"][filename] = "0" * 64
    change_report.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(CadError, match="native layout evidence differs"):
        svc.pack_release("PrintedViews", "A")
    with pytest.raises(CadError, match="cannot verify archived native drawing layout"):
        svc.export_release(str(release / filename), "pdf")
    layout["native_sha256"][filename] = proof["native_sha256"][filename]
    del record["drawing_regeneration_verification"]
    change_report.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(CadError, match="drawing regeneration inventory differs"):
        svc.change_begin("PrintedViews", base_revision="A")
    with pytest.raises(CadError, match="drawing regeneration inventory differs"):
        svc.pack_release("PrintedViews", "A")
    with pytest.raises(CadError, match="cannot verify archived drawing regeneration") as rejected:
        svc.export_release(str(release / filename), "pdf")
    assert "drawing regeneration inventory differs" in rejected.value.hint
    record["drawing_regeneration_verification"] = proof
    part_filename = Path(part["file"]).name
    part_digest = proof["native_sha256"].pop(part_filename)
    change_report.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(CadError, match="drawing regeneration evidence differs"):
        svc.change_begin("PrintedViews", base_revision="A")
    change_report.write_bytes(original_report_bytes)
    proof["native_sha256"][part_filename] = part_digest
    exported = svc.export_release(str(release / filename), "pdf")
    assert exported["pdf_inspection"] == inspection
    assert exported["drawing_regeneration_verification"] == proof
    output = partial
    with pytest.raises(CadError, match="failed print validation") as rejected:
        svc.export_release(str(release / filename), "pdf")
    assert "incomplete printed view 'front'" in rejected.value.hint
    assert Path(exported["file"]).read_bytes() == complete

    bad_copy = True
    delivery = svc._session().out / "deliveries" / "PrintedViews" / "A"
    replacement_root = None
    retarget_root = None

    def read_native(path):
        kind = "drawing" if path.suffix == ".SLDDRW" else "part"
        result = {"source": "cad", "kind": kind, "file": str(path), "references": _native_references(path)}
        if kind == "part":
            return {**result, "bbox_mm": [80, 50, 8], "volume_mm3": 31000}
        current_bindings = bindings
        if replacement_root and path.is_relative_to(replacement_root):
            current_bindings = {**bindings, "overall_z": {**bindings["overall_z"], "id": "replacement"}}
        dimensions = [] if bad_copy and path.is_relative_to(delivery) else [
            {"name": row["id"], "native_id": row["id"], "view": row["view"], "kind": "linear",
             "value_mm": native_lengths[ref]["value_mm"], "associative": True, "nominal": True,
             "attachment_targets": targets(ref, edition=2,
                                           retargeted=retarget_root is not None and path.is_relative_to(retarget_root) and ref == "overall_z")}
            for ref, row in current_bindings.items()]
        return {**result, "view_count": 2, "revision": "A", "dimensions": dimensions,
                "overall_dimension_bindings": current_bindings}

    monkeypatch.setattr(adapter, "read_native", read_native)
    with pytest.raises(CadError, match="changed its associative dimensions"):
        svc.pack_release("PrintedViews", "A")
    assert not delivery.exists()
    bad_copy = False
    replacement_root = delivery
    with pytest.raises(CadError, match="overall_z changed its native dimension binding or view"):
        svc.pack_release("PrintedViews", "A")
    assert not delivery.exists()
    replacement_root = None
    with pytest.raises(CadError, match="differs from its companion PDF"):
        svc.pack_release("PrintedViews", "A")
    assert not delivery.exists()
    output = complete
    package = svc.pack_release("PrintedViews", "A")
    assert package["directory"] == str(delivery)
    assert package["files"][filename]["references"] == [Path(part["file"]).name]
    assert package["files"][filename]["rewritten_references"] == 1
    pdf = committed["published_pdfs"][name]
    assert (delivery / pdf).read_bytes() == (release / pdf).read_bytes() == complete
    pdf_proof = package["drawing_print_verifications"][filename]
    assert pdf_proof == {"pdf": {"file": pdf, "sha256": _sha256(delivery / pdf)}, "rendered_pages_match": True, "page_count": 1,
                         "native_sha256": {item: _sha256(delivery / item) for item in (filename, part_filename)}}
    assert package["drawing_dimension_verifications"][filename] == {**dimensions, "native_sha256": pdf_proof["native_sha256"]}
    with pytest.raises(CadError, match="delivery already exists"):
        svc.pack_release("PrintedViews", "A")

    incoming = delivery.rename(delivery.parent / "incoming")
    received = svc._session().out / "received" / "PrintedViews" / "A"
    report_file = incoming / "delivery_report.json"
    original_report = report_file.read_bytes()
    corrupted_report = json.loads(original_report)
    corrupted_report["files"][filename]["references"] = ["../missing.SLDPRT"]
    report_file.write_text(json.dumps(corrupted_report), encoding="utf-8")
    with pytest.raises(CadError, match="invalid native delivery references"):
        svc.receive_delivery(str(incoming))
    report_file.write_bytes(original_report)
    assert not delivery.exists() and not received.exists()

    corrupted_report = json.loads(original_report)
    del corrupted_report["drawing_print_verifications"][filename]["native_sha256"][part_filename]
    report_file.write_text(json.dumps(corrupted_report), encoding="utf-8")
    with pytest.raises(CadError, match="invalid delivered drawing print evidence"):
        svc.receive_delivery(str(incoming))
    report_file.write_bytes(original_report)
    assert not received.exists()

    corrupted_report = json.loads(original_report)
    corrupted_report["drawing_dimension_verifications"][filename]["native_sha256"][part_filename] = "0" * 64
    report_file.write_text(json.dumps(corrupted_report), encoding="utf-8")
    with pytest.raises(CadError, match="native dimension proof differs from the delivered drawing"):
        svc.receive_delivery(str(incoming))
    report_file.write_bytes(original_report)
    assert not received.exists()

    (incoming / pdf).write_bytes(b"different received PDF")
    with pytest.raises(CadError, match="differs from its recorded SHA-256"):
        svc.receive_delivery(str(incoming))
    assert not received.exists()
    (incoming / pdf).write_bytes(complete)
    transferred_native = (incoming / filename).read_bytes()
    part_file = Path(part["file"]).name
    assert _native_references(incoming / filename) == [str(delivery / part_file)]
    before_part = (incoming / part_file).read_bytes()
    _write_native_references(incoming / part_file, release / "unlisted.SLDPRT")
    changed = json.loads(original_report)
    changed["files"][part_file]["sha256"] = _sha256(incoming / part_file)
    changed["drawing_print_verifications"][filename]["native_sha256"][part_file] = _sha256(incoming / part_file)
    changed["drawing_dimension_verifications"][filename]["native_sha256"][part_file] = _sha256(incoming / part_file)
    report_file.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(CadError, match="saved SolidWorks references differ from the delivery"):
        svc.receive_delivery(str(incoming))
    assert not received.exists()
    (incoming / part_file).write_bytes(before_part)
    report_file.write_bytes(original_report)

    def read_recipient(path):
        assert path.is_relative_to(received)
        result = read_native(path)
        if bad_copy and result["kind"] == "drawing":
            result["dimensions"] = []
        return result

    monkeypatch.setattr(adapter, "read_native", read_recipient)
    bad_copy = True
    with pytest.raises(CadError, match="changed its associative dimensions"):
        svc.receive_delivery(str(incoming))
    assert not received.exists()
    bad_copy = False
    replacement_root = received
    with pytest.raises(CadError, match="overall_z changed its native dimension binding or view"):
        svc.receive_delivery(str(incoming))
    assert not received.exists() and report_file.read_bytes() == original_report
    replacement_root = None
    retarget_root = received
    with pytest.raises(CadError, match="overall_z changed native dimension attachments"):
        svc.receive_delivery(str(incoming))
    assert not received.exists() and report_file.read_bytes() == original_report
    retarget_root = None
    output = partial
    with pytest.raises(CadError, match="differs from its companion PDF"):
        svc.receive_delivery(str(incoming))
    assert not received.exists()
    output = complete
    receipt = svc.receive_delivery(str(incoming))
    assert receipt["directory"] == receipt["prepared_at"] == str(received)
    assert receipt["source_delivery_report_sha256"] == _sha256(report_file)
    assert receipt["files"][filename]["rewritten_references"] == 1
    assert (incoming / filename).read_bytes() == transferred_native and report_file.read_bytes() == original_report
    assert _native_references(received / filename) == [str(received / part_file)]
    assert (received / pdf).read_bytes() == complete
    assert receipt["drawing_print_verifications"][filename] == {
        **pdf_proof, "native_sha256": {item: _sha256(received / item) for item in (filename, part_file)}}
    assert receipt["drawing_print_verifications"][filename]["native_sha256"][filename] != pdf_proof["native_sha256"][filename]
    assert receipt["drawing_dimension_verifications"][filename] == {
        **dimensions, "native_sha256": receipt["drawing_print_verifications"][filename]["native_sha256"]}

    # A recipient can continue without access to the sender's release vault.
    monkeypatch.setattr(svc.policy, "release_root", release.parent.parent / "recipient-vault")
    monkeypatch.setattr(adapter, "read_native", read_native)
    with pytest.raises(CadError, match="delivery package was moved"):
        svc.change_begin("PrintedViews", base_delivery=str(incoming))
    spec_path = received / f"{part['name']}.spec.json"
    original_spec = spec_path.read_bytes()
    spec_path.write_text("{}", encoding="utf-8")
    with pytest.raises(CadError, match="differs from its recorded SHA-256"):
        svc.change_begin("PrintedViews", base_delivery=str(received))
    spec_path.write_bytes(original_spec)

    def read_lost_dimension(path):
        result = read_native(path)
        assert path.parent.name == "work"
        if result["kind"] == "drawing":
            result["dimensions"] = []
        return result

    previous = svc.change_status()["change_id"]
    monkeypatch.setattr(adapter, "read_native", read_lost_dimension)
    with pytest.raises(CadError, match="native workspace differs from the received delivery") as rejected:
        svc.change_begin("PrintedViews", base_delivery=str(received))
    assert "associative dimensions" in rejected.value.hint and svc.change_status()["change_id"] == previous
    previous_workspaces = set(svc.policy.workspace_root.iterdir())

    def read_substituted_dimension(path):
        result = read_native(path)
        if result["kind"] == "drawing":
            alias = "replacement_at_same_value"
            result["overall_dimension_bindings"] = {**bindings, "overall_z": {**bindings["overall_z"], "id": alias}}
            row = next(row for row in result["dimensions"] if row["native_id"] == "overall_z")
            row.update(native_id=alias, name=alias)
        return result

    monkeypatch.setattr(adapter, "read_native", read_substituted_dimension)
    with pytest.raises(CadError, match="restored workspace drawing dimensions differ") as rejected:
        svc.change_begin("PrintedViews", base_delivery=str(received))
    assert "overall_z changed its native dimension binding or view" in rejected.value.hint
    assert set(svc.policy.workspace_root.iterdir()) == previous_workspaces
    assert svc.change_status()["change_id"] == previous
    monkeypatch.setattr(adapter, "read_native", read_native)
    output = partial
    with pytest.raises(CadError, match="restored workspace drawing prints differ") as rejected:
        svc.change_begin("PrintedViews", base_delivery=str(received))
    assert "differs from its companion PDF" in rejected.value.hint
    assert set(svc.policy.workspace_root.iterdir()) == previous_workspaces
    assert svc.change_status()["change_id"] == previous
    output = complete
    rewrite_during_export = True
    with pytest.raises(CadError, match="restored workspace drawing prints differ") as rejected:
        svc.change_begin("PrintedViews", base_delivery=str(received))
    assert f"{part_file} differs from its recorded SHA-256" in rejected.value.hint
    assert set(svc.policy.workspace_root.iterdir()) == previous_workspaces
    assert svc.change_status()["change_id"] == previous
    rewrite_during_export = False
    resumed = svc.change_begin("PrintedViews", base_delivery=str(received))
    assert resumed["restored_drawing_dimension_verifications"][filename] == {
        **dimensions, "native_sha256": resumed["restored_drawing_print_verifications"][filename]["native_sha256"]}
    work = Path(resumed["workspace"]) / "work"
    assert resumed["base_revision"] == "A" and resumed["spec_sha256_verified"]
    assert set(resumed["restored_models"]) == {part["name"], name}
    assert resumed["base_delivery"]["delivery_report_sha256"] == _sha256(Path(receipt["report"]))
    assert _native_references(work / filename) == [str(work / part_file)]
    assert Path(resumed["restored_pdfs"][name]).read_bytes() == complete
    proof = resumed["restored_drawing_print_verifications"][filename]
    assert proof == {**pdf_proof, "native_sha256": {item: _sha256(work / item) for item in (filename, part_file)}}
    assert proof["native_sha256"][filename] != receipt["drawing_print_verifications"][filename]["native_sha256"][filename]
    assert all(_sha256(received / item) == row["sha256"] for item, row in receipt["files"].items())
    with pytest.raises(CadError, match="already released"):
        svc.commit("A")


def test_sw_verified_step_uses_the_archived_graph_and_rejects_invalid_delivery(sw_svc, monkeypatch):
    from cadmcp.changeset import _sha256
    from cadmcp.ir import AssemblySpec
    from cadmcp.release import PublishedRevision
    from cadmcp import step_delivery
    from scripts.win.accept_commercial import copy_verified_step, fixture, verify_published_steps

    svc, adapter = sw_svc
    svc.change_begin("StepDelivery")
    plate_spec, pad_spec, assembly_spec = fixture("step", pad_count=2)
    assembly_spec["parameters"]["Seat"] = -6
    regen = {"status": "ok", "errors": [], "warnings": []}
    monkeypatch.setattr(adapter, "build_part", lambda spec, model, work: BuildResult(
        _write_native_references(work / f"{spec.name}.SLDPRT"), regen))
    monkeypatch.setattr(adapter, "build_assembly", lambda spec, model, work, sources: BuildResult(
        _write_native_references(work / f"{spec.name}.SLDASM", *sources.values()), regen))
    plate, pad = (Path(svc.build(PartSpec.model_validate(spec))["file"]) for spec in (plate_spec, pad_spec))
    assembly = Path(svc.build(AssemblySpec.model_validate(assembly_spec))["file"])
    adapter.sw = _reference_com(lambda _owner: True)
    release = svc.policy.release_root / "StepDelivery" / "A"
    native = {release / item.name for item in (assembly, plate, pad)}
    before = {path: _sha256(path) for path in (assembly, plate, pad)}
    invalid_geometry = True

    def export_archived(source, fmt, output, root, references):
        assert release == root and source == release / assembly.name and fmt == "step"
        assert references[source] == {release / plate.name, release / pad.name}
        assert set(_native_references(source)) == {str(path) for path in native - {source}}
        assert not (release / "change_report.json").exists()
        output.write_text("simulated STEP", encoding="utf-8")
        return output

    def inspect_step(output, plan):
        assert output == release / "step" / f"{assembly.stem}.step"
        assert set(plan["parts"]) == {plate.stem, pad.stem}
        roles = [row["role"] for row in plan["instances"]]
        assert roles == [f"{assembly.stem}/{role}" for role in ("base", "pad#1", "pad#2")]
        if invalid_geometry:
            raise ValueError("incorrect hole geometry")
        return {"solid_count": 3, "solids": [{"role": role} for role in roles]}

    monkeypatch.setattr(adapter, "export_published", export_archived)
    monkeypatch.setattr(adapter, "measure_interference", lambda path: {"interferences": []})
    sign_release(svc)
    with pytest.raises(CadError, match="requires step_validator_config"):
        svc.commit("A", step_models=[assembly.stem])
    svc.policy.step_validator_config = release.parent / "freecad.yaml"
    validator = SimpleNamespace(info=lambda: {"cad": "freecad"}, inspect_step=inspect_step)
    monkeypatch.setattr(step_delivery, "load_step_validator", lambda path: validator)
    with pytest.raises(CadError, match="geometry differs from the registered design") as rejected:
        svc.commit("A", step_models=[assembly.stem])
    assert rejected.value.hint == "incorrect hole geometry"
    assert not release.exists() and not (release.parent / "revisions.json").exists()
    assert before == {path: _sha256(path) for path in before}

    invalid_geometry = False
    report = svc.commit("A", step_models=[assembly.stem])
    output = release / report["published_steps"][assembly.name]
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    evidence = manifest["verified_step_exports"][assembly.name]
    assert evidence["step"]["sha256"] == _sha256(output)
    assert evidence["native_sha256"] == {path.name: _sha256(path) for path in native}
    assert evidence["spec_sha256"] == manifest["spec_sha256"]
    witnessed = verify_published_steps(report, manifest, [assembly.stem])
    exported = copy_verified_step(witnessed[assembly.stem], svc._session().out)
    assert Path(exported["file"]).read_bytes() == output.read_bytes() and Path(exported["archive_file"]) == output
    assert exported["source_sha256"] == _sha256(release / assembly.name)
    missing_child = {**evidence, "native_sha256": {assembly.name: _sha256(release / assembly.name)}}
    unverified = {**manifest, "verified_step_exports": {assembly.name: missing_child}}
    with pytest.raises(RuntimeError, match="does not match the archived design"):
        verify_published_steps(report, unverified, [assembly.stem])
    assert PublishedRevision.read(svc.policy, "StepDelivery", "A").path == release
    monkeypatch.setattr(adapter, "read_native", lambda path: {
        "source": "cad", "kind": "assembly" if path.suffix == ".SLDASM" else "part", "file": str(path),
        "references": _native_references(path), "bbox_mm": [80, 50, 12], "volume_mm3": 100})
    moved_occurrence = False
    suppressed_mate = False
    receiving = svc._session().out / "received" / "StepDelivery" / "A"

    @contextmanager
    def assembly_document(path):
        transform = [1., 0., 0., 0., 1., 0., 0., 0., 1., 0., 0., 0., 1.]
        occurrences = []
        for index, model in enumerate((plate, pad, pad), start=1):
            placement = transform.copy()
            if index == 3:
                placement[9] = .023 if moved_occurrence and path.parent == receiving else .022
            occurrences.append(SimpleNamespace(GetID=lambda i=index: i, Name2=f"component-{index}",
                                                GetPathName=lambda file=model: str(path.parent / file.name),
                                                ReferencedConfiguration="Default", GetSuppression2=lambda: 2,
                                                Transform2=SimpleNamespace(ArrayData=placement), IsFixed=lambda: True))
        mate = SimpleNamespace(GetID=lambda: 10, Name="Coincident1", GetTypeName2=lambda: "MateCoincident",
                               IsSuppressed=lambda: suppressed_mate and path.parent.name == "work", GetNextSubFeature=lambda: None)
        group = SimpleNamespace(GetID=lambda: 5, Name="Mates", GetTypeName2=lambda: "MateGroup", IsSuppressed=lambda: False,
                                GetFirstSubFeature=lambda: mate, GetNextFeature=lambda: None)
        model = SimpleNamespace(FirstFeature=lambda: group, GetComponents=lambda top_only: occurrences)
        yield SimpleNamespace(model=model, _qi=lambda document, _: document, _k=lambda _, default: default)

    monkeypatch.setattr(adapter, "_native_document", assembly_document)
    package = svc.pack_release("StepDelivery", "A")
    packaged_step = Path(package["directory"]) / evidence["step"]["file"]
    assert _sha256(packaged_step) == evidence["step"]["sha256"]
    assert package["archive_manifest_sha256"] == _sha256(release / "change_report.json")
    pack = Path(package["directory"])
    moved = pack.rename(pack.with_name("incoming"))
    report_path = moved / "delivery_report.json"
    original_report = report_path.read_bytes()
    without_placements = json.loads(original_report)
    del without_placements["files"][assembly.name]["native_readback"]["assembly_state"]
    report_path.write_text(json.dumps(without_placements), encoding="utf-8")
    with pytest.raises(CadError, match="missing native assembly placement or constraint evidence"):
        svc.receive_delivery(str(moved))
    report_path.write_bytes(original_report)
    assert not receiving.exists()
    moved_occurrence = True
    with pytest.raises(CadError, match="changed its native occurrences or placements"):
        svc.receive_delivery(str(moved))
    assert not receiving.exists()
    moved_occurrence = False
    receipt = svc.receive_delivery(str(moved))
    assert receipt["files"][assembly.name]["native_readback"] == package["files"][assembly.name]["native_readback"]
    suppressed_mate = True
    with pytest.raises(CadError, match="native workspace differs from the received delivery") as rejected:
        svc.change_begin("StepDelivery", base_delivery=str(receiving))
    assert "assembly features or constraints" in rejected.value.hint
    suppressed_mate = False
    assert svc.change_begin("StepDelivery", base_delivery=str(receiving))["base_revision"] == "A"
    output.write_text("swapped STEP", encoding="utf-8")
    with pytest.raises(CadError, match="released STEP .* differs from its recorded SHA-256"):
        svc.change_begin("StepDelivery", base_revision="A")


@pytest.mark.parametrize("edited_master", [False, True])
def test_sw_publishes_existing_drawing_using_the_staged_assembly_then_final_paths(sw_svc, tmp_path, monkeypatch, edited_master):
    from cadmcp import bom_export
    from fake_pdf import draw_bom_pdf

    from cadmcp.changeset import _sha256
    from cadmcp.ir import AssemblySpec
    from cadmcp.native_bom import DrawingBomRow, NativeBomOccurrence
    from scripts.win.accept_commercial import fixture

    svc, ad = sw_svc
    svc.change_begin("NativeDrawing")
    plate_spec, pad_spec, assembly_spec = fixture("revision")
    regen = {"status": "ok", "errors": [], "warnings": []}
    monkeypatch.setattr(ad, "build_part",
                        lambda spec, model, work: BuildResult(_write_native_references(work / f"{spec.name}.SLDPRT"), regen))
    monkeypatch.setattr(ad, "build_assembly", lambda spec, model, work, sources: BuildResult(
        _write_native_references(work / f"{spec.name}.SLDASM", *sources.values()), regen))

    def drawing(plan, model_file, work, model):
        path = _write_native_references(work / f"{plan.name}.SLDDRW", model_file)
        # Simulate a successful initial BOM read so publication reaches the
        # independent dirty-document and saved-reference checks below.
        rows = [(r["item"], r["part_no"], r["qty"]) for r in plan.bom]
        return BuildResult(path, regen, extra={"rendered": {"dim_refs": [dim.ref for dim in plan.dims],
                                                            "bom_rows": rows}})

    monkeypatch.setattr(ad, "build_drawing", drawing)
    part = Path(svc.build(PartSpec.model_validate(plate_spec))["file"])
    pad = Path(svc.build(PartSpec.model_validate(pad_spec))["file"])
    asm = Path(svc.build(AssemblySpec.model_validate(assembly_spec))["file"])
    draft = Path(svc.build(DrawingSpec(model=asm.stem))["file"])
    if edited_master:
        with part.open("ab") as stream:
            stream.write(b"\n")
    before = {path: _sha256(path) for path in (part, pad, asm, draft)}
    ad.sw = _reference_com(lambda _owner: True)
    unrelated = tmp_path / "other" / "Independent.SLDPRT"
    dirty = True
    open_docs = {path.name: SimpleNamespace(GetPathName=lambda p=path: str(p), GetTitle=lambda p=path: p.name,
                                            GetSaveFlag=lambda p=path: p == draft and dirty)
                 for path in (part, pad, asm, draft, unrelated)}
    closed = []
    ad.sw.GetDocuments = lambda: list(open_docs.values())

    def close(name):
        closed.append(name)
        del open_docs[name]

    ad.sw.CloseDoc = close
    stamped = []
    release_pdf = None
    replay_pdf = None
    replayed = []
    destination = svc.policy.release_root / "NativeDrawing" / "A"
    release_revision = "A"
    working_pdf = draft.with_suffix(".pdf")
    sheet = tuple(svc.get_model(draft.stem)["plan"]["sheet_size"])
    working_pdf.write_bytes(drawing_pdf_bytes(sheet))

    def stamp(path, plan, references):
        assert path.parent != draft.parent and references == {path.parent / asm.name}
        assert _native_references(path) == [str(path.parent / asm.name)]
        assert set(_native_references(path.parent / asm.name)) == {str(path.parent / part.name), str(path.parent / pad.name)}
        assert set(open_docs) == {unrelated.name}
        assert plan.title_block["revision"] == release_revision
        if release_pdf is not None:
            (path.parent / f"{plan.name}.pdf").write_bytes(release_pdf)
        stamped.append(path)

    def export_archived(source, fmt, out, release, references):
        assert source == release / draft.name and fmt == "pdf"
        assert references == {source: {release / asm.name}, release / asm.name: {release / part.name, release / pad.name}}
        assert _native_references(source) == [str(release / asm.name)]
        if release == destination and not (destination / "change_report.json").exists():
            with pytest.raises(CadError, match="release manifest not found"):
                svc.export_release(str(source), "pdf")
            replayed.append(source)
        else:
            assert not (release / "delivery_report.json").exists()
        out.write_bytes(replay_pdf)
        return out

    table_layouts = ()
    balloons = ()

    def read_bom_print_geometry(source, references):
        assert source == destination / draft.name and references == {destination / asm.name}
        return table_layouts, balloons

    monkeypatch.setattr(ad, "stamp_release_drawing", stamp)
    monkeypatch.setattr(ad, "export_published", export_archived)
    monkeypatch.setattr(ad, "read_drawing_bom_print_geometry", read_bom_print_geometry)
    monkeypatch.setattr(ad, "build_drawing", lambda *_: pytest.fail("release replaced the saved drawing"))
    monkeypatch.setattr(ad, "measure_interference", lambda path: {"interferences": []})
    sign_release(svc)
    with pytest.raises(CadError, match="unsaved changes"):
        svc.commit("A")
    assert not closed and not stamped
    assert {path: _sha256(path) for path in before} == before

    dirty = False
    with pytest.raises(CadError, match="did not produce a released PDF"):
        svc.commit("A", by="QA")
    assert not (svc.policy.release_root / "NativeDrawing" / "A").exists()
    assert {path: _sha256(path) for path in before} == before
    assert working_pdf.read_bytes() == drawing_pdf_bytes(sheet)

    for invalid, detail in ((b"%PDF-1.7\n", "Cannot open or render"), (drawing_pdf_bytes(sheet, blank=True), "PDF is blank"),
                            (drawing_pdf_bytes(sheet[::-1]), "Wrong PDF paper size")):
        release_pdf = invalid
        with pytest.raises(CadError, match="failed print validation") as rejected:
            svc.commit("A", by="QA")
        assert detail in rejected.value.hint
        assert not (svc.policy.release_root / "NativeDrawing" / "A").exists()
        assert not (svc.policy.release_root / "NativeDrawing" / "revisions.json").exists()
        assert {path: _sha256(path) for path in before} == before
        assert working_pdf.read_bytes() == drawing_pdf_bytes(sheet)

    release_pdf = drawing_pdf_pages((sheet, False, "20"))
    replay_pdf = drawing_pdf_pages((sheet, False, "22"))
    with pytest.raises(CadError, match="differs from an export of its archived native drawing") as rejected:
        svc.commit("A", by="QA")
    assert "page 1 differs" in rejected.value.hint and replayed == [destination / draft.name]
    assert not destination.exists() and not (destination.parent / "revisions.json").exists()
    assert not svc._session().committed and working_pdf.read_bytes() == drawing_pdf_bytes(sheet)
    assert {path: _sha256(path) for path in before} == before

    print_source = tmp_path / "bom-release.pdf"
    bounds = draw_bom_pdf(print_source, crossing_to=2_000_000, sheet_size=sheet)
    table_layouts = ({"page": 1, "view": "Sheet1", "bounds_mm": bounds},)
    release_pdf = replay_pdf = print_source.read_bytes()
    with pytest.raises(CadError, match="printed strokes crossing BOM tables") as rejected:
        svc.commit("A", by="QA")
    assert rejected.value.details["bom_print_checks"][0]["crossing_count"] == 1
    assert not destination.exists() and not (destination.parent / "revisions.json").exists()
    assert not svc._session().committed and working_pdf.read_bytes() == drawing_pdf_bytes(sheet)
    assert {path: _sha256(path) for path in before} == before
    balloons = ({"page": 1, "sheet": "Sheet1", "view": "Front", "item": "4", "name": "Note24",
                 "position_mm": [27.5, 115.]},)
    draw_bom_pdf(print_source, sheet_size=sheet, inner_frame=True, balloon_center=(26, 115), balloon_labels=("4",))
    outside_pdf = print_source.read_bytes()
    release_pdf = replay_pdf = outside_pdf
    with pytest.raises(CadError, match="BOM balloons outside the printed inner frame on page 1") as rejected:
        svc.commit("A", by="QA")
    assert rejected.value.details["balloon_frame_print_checks"][0]["balloons"][0]["clearance_mm"] == -1.5
    assert not destination.exists() and not (destination.parent / "revisions.json").exists()
    assert not svc._session().committed and working_pdf.read_bytes() == drawing_pdf_bytes(sheet)
    assert {path: _sha256(path) for path in before} == before

    from cadmcp.leader_clearance import leader_targets

    # The release replay verifies both the planned dimension strokes and
    # the radial segment of the printed balloon on each archived revision.
    targets = leader_targets(svc._models()[draft.stem].resolved)
    strokes = [t["ends"] for t in targets if t["kind"] == "overall"]
    assert strokes
    strokes.append(((30.5, 117), (48.5, 141)))
    draw_bom_pdf(print_source, sheet_size=sheet, inner_frame=True, balloon_center=(29, 115),
                 balloon_labels=("4",), leaders=strokes)
    release_pdf = replay_pdf = print_source.read_bytes()
    bom_disagrees = False
    renumbered_bom = False
    bom_read_paths = []

    def read_assembly_bom(path, references):
        assert path.name == asm.name
        if path.parent == destination:
            assert not (destination / "change_report.json").exists()
        assert references[path] == {path.parent / part.name, path.parent / pad.name}
        assert set(_native_references(path)) == set(map(str, references[path]))
        return NativeBomOccurrence(path, "assembly", asm.stem, "Default", {}, children=tuple(
            NativeBomOccurrence(ref, "part", ref.stem, "Default", {"PartNo": ref.stem}) for ref in sorted(references[path])))

    def read_drawing_bom(path, assembly, cfg):
        assert path.name == draft.name and assembly == path.parent / asm.name and cfg == "Default"
        assert _native_references(path) == [str(assembly)]
        bom_read_paths.append(path)
        return [DrawingBomRow(8 if renumbered_bom else 7, pad.stem, 2 if bom_disagrees else 1, path.parent / pad.name, cfg, (pad.stem,)),
                DrawingBomRow(14, part.stem, 1, path.parent / part.name, cfg, (part.stem,))]

    monkeypatch.setattr(ad, "read_assembly_bom", read_assembly_bom)
    monkeypatch.setattr(ad, "read_drawing_bom", read_drawing_bom)
    report = svc.commit("A", by="QA", verify_assembly_bom=True)
    assert report["native_only_models"] == ([plate_spec["name"]] if edited_master else [])
    assert report["specs_reusable"] is (not edited_master)
    release = Path(report["release"])
    assert len(stamped) == 8 and not any(path.exists() for path in stamped)
    assert replayed == [destination / draft.name] * 4
    assert closed[:2] == [draft.name, asm.name] and set(closed[2:]) == {part.name, pad.name}
    assert _native_references(release / draft.name) == [str(release / asm.name)]
    assert set(_native_references(release / asm.name)) == {str(release / part.name), str(release / pad.name)}
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    records = manifest["release_references"]
    proof = manifest["assembly_bom_verifications"][draft.name]
    workbook = release / report["published_boms"][draft.name]
    assert proof["workbook"] == {"file": workbook.relative_to(release).as_posix(), "sha256": _sha256(workbook)}
    assert [row["item"] for row in proof["rows"]] == [7, 14]
    assert proof["native_sha256"] == {item.name: _sha256(release / item.name) for item in (draft, asm, part, pad)}
    from zipfile import ZipFile
    with ZipFile(workbook) as bundle:
        assert b">7<" in bundle.read("xl/worksheets/sheet1.xml") and b">14<" in bundle.read("xl/worksheets/sheet1.xml")
    assert records[draft.name]["revision_stamped"] == "A" and records[draft.name]["rewritten"] == 1
    pdf, = report["published_pdfs"].values()
    assert records[draft.name]["drawing_pdf"] == {"file": pdf, "sha256": _sha256(release / pdf)}
    evidence = records[draft.name]["drawing_pdf_inspection"]
    assert evidence["page_count"] == 1 and evidence["size_mm"] == pytest.approx(sheet, abs=0.3) and evidence["body_ink_pixels"] > 0
    assert evidence["bom_print_checks"][0]["status"] == "clear"
    balloon_checks = evidence["balloon_frame_print_checks"]
    assert balloon_checks[0]["balloons"][0]["clearance_mm"] == 1.5
    proof = records[draft.name]["archived_pdf_verification"]
    assert proof == {"rendered_pages_match": True, "page_count": 1, "archived_pdf_sha256": _sha256(release / pdf),
                     "native_drawing_sha256": _sha256(release / draft.name)}
    for path in (draft, asm):
        assert records[path.name]["work_sha256"] == before[path]
        assert records[path.name]["sha256"] == _sha256(release / path.name)
    assert {path: _sha256(path) for path in before} == before
    archive_drawing = release / draft.name
    exported = svc.export_release(str(archive_drawing), "pdf")
    output = Path(exported["file"])
    assert exported["pdf_inspection"]["balloon_frame_print_checks"] == balloon_checks
    archive_files = {file: _sha256(file) for file in release.iterdir() if file.is_file()}
    manifest_path = release / "change_report.json"
    original_manifest = manifest_path.read_bytes()
    del evidence["balloon_frame_print_checks"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    replay_pdf = outside_pdf
    with pytest.raises(CadError, match="BOM balloons outside the printed inner frame") as rejected:
        svc.export_release(str(archive_drawing), "pdf")
    assert rejected.value.details["balloon_frame_print_checks"][0]["balloons"][0]["status"] == "outside_frame"
    assert output.read_bytes() == release_pdf
    manifest_path.write_bytes(original_manifest)
    assert {file: _sha256(file) for file in archive_files} == archive_files
    replay_pdf = release_pdf
    if not edited_master:
        def read_for_delivery(path):
            kinds = {".SLDPRT": "part", ".SLDASM": "assembly", ".SLDDRW": "drawing"}
            return {"source": "cad", "file": str(path), "kind": kinds[path.suffix], "references": _native_references(path),
                    "view_count": 3, "bbox_mm": [80, 50, 12], "volume_mm3": 100}

        monkeypatch.setattr(ad, "read_native", read_for_delivery)
        monkeypatch.setattr(ad, "_read_delivery_assembly_state", lambda path: {
            "occurrences": [(1, "base", part.name), (2, "pad", pad.name)], "features": [], "constraints": []})
        out = svc._session().out
        renumbered_bom = True
        with pytest.raises(CadError, match="native assembly BOM differs from the delivered workbook"):
            svc.pack_release("NativeDrawing", "A")
        assert not (out / "deliveries" / "NativeDrawing" / "A").exists()
        renumbered_bom = False
        delivery = svc.pack_release("NativeDrawing", "A")
        relative = report["published_boms"][draft.name]
        sent = Path(delivery["directory"])
        assert (sent / relative).read_bytes() == workbook.read_bytes()
        assert delivery["files"][relative]["archive_sha256"] == _sha256(workbook)
        received = out / "received" / "NativeDrawing" / "A"
        transfer = sent.rename(sent.with_name("incoming"))
        incoming_report = transfer / "delivery_report.json"
        original_report = incoming_report.read_bytes()
        partial = json.loads(original_report)
        del partial["assembly_bom_verifications"][draft.name]["native_sha256"][part.name]
        incoming_report.write_text(json.dumps(partial), encoding="utf-8")
        with pytest.raises(CadError, match="invalid verified BOM rows"):
            svc.receive_delivery(str(transfer))
        incoming_report.write_bytes(original_report)
        renumbered_bom = True
        with pytest.raises(CadError, match="native assembly BOM differs from the delivered workbook"):
            svc.receive_delivery(str(transfer))
        assert not received.exists()
        renumbered_bom = False
        receipt = svc.receive_delivery(str(transfer))
        sent_bom = delivery["assembly_bom_verifications"][draft.name]
        received_bom = receipt["assembly_bom_verifications"][draft.name]
        assert received_bom["rows"] == sent_bom["rows"]
        assert received_bom["native_sha256"][draft.name] != sent_bom["native_sha256"][draft.name]
        assert incoming_report.read_bytes() == original_report

        sid = svc.current
        renumbered_bom = True
        with pytest.raises(CadError, match="restored workspace assembly BOM differs"):
            svc.change_begin("NativeDrawing", base_delivery=str(received))
        assert svc.current == sid
        renumbered_bom = False
        resumed = svc.change_begin("NativeDrawing", base_delivery=str(received))
        restored_bom = resumed["restored_assembly_bom_verifications"][draft.name]
        work = Path(resumed["workspace"]) / "work"
        assert restored_bom["native_sha256"][draft.name] == _sha256(work / draft.name)
        assert [bom_read_paths[-3], bom_read_paths[-1]] == [received / draft.name, work / draft.name]
        rejected_work = bom_read_paths[-2].parent
        assert rejected_work.name == "work" and not rejected_work.parent.exists()
        assert restored_bom["rows"] == received_bom["rows"]
        assert Path(resumed["restored_bom_workbooks"][draft.name]).read_bytes() == workbook.read_bytes()
        assert not (work / relative).exists()

        release_revision = "B"
        destination = release.parent / release_revision
        outline = (45, 125, 115, 170)
        restored_drawing = svc._models()[draft.stem]
        layout = {"sheet_size_mm": sheet, "projection": restored_drawing.spec.projection,
                  "views": [{"name": "Front", "outline_mm": outline}]}
        restored_drawing.extra["native_print_layout"] = layout
        monkeypatch.setattr(ad, "read_published_drawing_layout", lambda *_: layout)
        draw_bom_pdf(print_source, sheet_size=sheet, view_outline=outline, inner_frame=True, balloon_center=(29, 115),
                     balloon_labels=("4",), leaders=strokes)
        release_pdf = replay_pdf = print_source.read_bytes()
        monkeypatch.setattr(ad, "measure_edit_interference", lambda path, preload: {
            "file": str(path), "references": _native_references(path), "interferences": []})
        sign_release(svc)
        second = svc.commit("B", verify_assembly_bom=True)
        b_manifest = json.loads((destination / "change_report.json").read_bytes())
        b_drawing = b_manifest["release_references"][draft.name]
        assert b_drawing["drawing_pdf_inspection"]["balloon_frame_print_checks"] == balloon_checks
        assert b_drawing["native_print_verification"]["inspection"]["balloon_frame_print_checks"] == balloon_checks
        restore = next(event for event in b_manifest["history"] if event["op"] == "restore_delivery")
        assert restore["result"]["assembly_bom_verifications"] == {draft.name: restored_bom}
        assert second["published_boms"] == {draft.name: relative}
        assert b_manifest["assembly_bom_verifications"][draft.name]["native_sha256"][draft.name] == _sha256(destination / draft.name)
        assert b_manifest["assembly_bom_verifications"][draft.name]["native_sha256"] != restored_bom["native_sha256"]
        return

    def read_native(path):
        kinds = {".SLDPRT": "part", ".SLDASM": "assembly", ".SLDDRW": "drawing"}
        return {"file": str(path), "source": "cad", "kind": kinds[path.suffix], "references": _native_references(path)}

    monkeypatch.setattr(ad, "read_native", read_native)
    monkeypatch.setattr(ad, "drawing_pdf_sheets", lambda _: (sheet,))
    resumed = svc.change_begin("NativeDrawing", base_revision="A")
    native = resumed["restored_native_models"]
    assert {name: row["kind"] for name, row in native.items()} == {part.stem: "part", asm.stem: "assembly", draft.stem: "drawing"}
    assert resumed["restored_models"] == [pad.stem]
    work = Path(resumed["workspace"]) / "work"
    assert _native_references(work / asm.name) == [str(work / item.name) for item in (part, pad)]
    assert _native_references(work / draft.name) == [str(work / asm.name)]
    assert not any((work / f"{name}.spec.json").exists() for name in native)
    assert svc.change_status()["gates"]["every_part_has_drawing"] is False
    assert svc.validate()["missing_part_drawings"] == [
        {"name": pad.stem, "part_no": svc._models()[pad.stem].spec.part_no, "file": str(work / pad.name)},
        {"name": part.stem, "file": str(work / part.name)},
    ]
    monkeypatch.setattr(ad, "measure_edit_interference", lambda path, preload: {
        "file": str(path), "references": _native_references(path), "interferences": []})
    proof = svc.interference(asm.stem)
    assert proof["count"] == 0 and proof["native_sha256"] == {str(work / path.name): _sha256(work / path.name)
                                                               for path in (asm, part, pad)}
    monkeypatch.setattr(ad, "read_assembly_bom", lambda path, refs: NativeBomOccurrence(path, "assembly", asm.stem, "Default", {},
        children=tuple(NativeBomOccurrence(ref, "part", ref.stem, "Default", {}) for ref in sorted(refs[path]))))
    exported = svc.export_bom(asm.stem)
    assert exported["bom_source"] == "cad" and exported["native_sha256"] == proof["native_sha256"]
    assert {row["total_qty"] for row in exported["bom"]} == {1}

    release_revision = "B"
    destination = release.parent / release_revision
    release_pdf = replay_pdf = drawing_pdf_pages((sheet, False, "B"))
    verified = {item.name: _sha256(item) for item in release.iterdir() if item.is_file()}
    working = (work / pdf).read_bytes()
    (work / pdf).write_bytes(replay_pdf)
    sign_release(svc)  # 按改过的 PDF 签署，发布自身的比对仍须拦住
    with pytest.raises(CadError, match="changed after validating the PDF"):
        svc.commit("B")
    (work / pdf).write_bytes(working)
    sign_release(svc)
    monkeypatch.setattr(ad, "read_assembly_bom", read_assembly_bom)
    bom_disagrees = True
    with pytest.raises(CadError, match="drawing BOM quantity"):
        svc.commit("B", verify_assembly_bom=True)
    assert not destination.exists() and not svc._session().committed
    assert [row["rev"] for row in json.loads((release.parent / "revisions.json").read_text(encoding="utf-8"))] == ["A"]
    bom_disagrees = False
    write_xlsx = bom_export.write_xlsx

    def wrong_workbook(path, sheets):
        sheets = deepcopy(sheets)
        sheets[0][1][2][6] = 2
        write_xlsx(path, sheets)

    with monkeypatch.context() as patch:
        patch.setattr(bom_export, "write_xlsx", wrong_workbook)
        with pytest.raises(CadError, match="cannot verify the released BOM workbook") as rejected:
            svc.commit("B", verify_assembly_bom=True)
    assert "multilevel rows differ from the native drawing" in rejected.value.hint
    assert not destination.exists() and not svc._session().committed
    b = svc.commit("B", verify_assembly_bom=True)
    assert b["native_models"] == native
    assert b["native_drawing_pdfs"] == {draft.name: pdf}
    b_records = json.loads((destination / "change_report.json").read_text(encoding="utf-8"))["release_references"]
    assert b_records[draft.name]["revision_stamped"] == "B"
    assert b_records[draft.name]["archived_pdf_verification"]["rendered_pages_match"]
    assert (destination / pdf).read_bytes() == release_pdf
    assert {item.name: _sha256(item) for item in release.iterdir() if item.is_file()} == verified
    b_workbook = destination / b["published_boms"][draft.name]
    original_bom = b_workbook.read_bytes()
    b_workbook.write_bytes(b"tampered workbook")
    with pytest.raises(CadError, match="released BOM workbook .* differs from its recorded SHA-256"):
        svc.change_begin("NativeDrawing", base_revision="B")
    b_workbook.write_bytes(original_bom)
    b_manifest = destination / "change_report.json"
    original_manifest = b_manifest.read_bytes()
    erroneous = json.loads(original_manifest)
    native_bom = erroneous["assembly_bom_verifications"][draft.name]
    rows = deepcopy(native_bom["rows"])
    rows[0]["qty"] += 1
    wrong = [{"part_no": asm.stem, "qty": 1}, *({"seq": str(row["item"]), **row} for row in rows)]
    write_xlsx(b_workbook, [("多级BOM", bom_export.table(wrong, bom_export.PROFILES["default"]["columns"]))])
    native_bom["workbook"]["sha256"] = _sha256(b_workbook)
    b_manifest.write_text(json.dumps(erroneous), encoding="utf-8")
    with pytest.raises(CadError, match="multilevel rows differ from the native drawing"):
        svc.change_begin("NativeDrawing", base_revision="B")
    b_workbook.write_bytes(original_bom)
    erroneous = json.loads(original_manifest)
    erroneous["assembly_bom_verifications"][draft.name]["rows"][0]["file"] = draft.name
    b_manifest.write_text(json.dumps(erroneous), encoding="utf-8")
    with pytest.raises(CadError, match="invalid verified BOM rows"):
        svc.change_begin("NativeDrawing", base_revision="B")
    b_manifest.write_bytes(original_manifest)
    third = svc.change_begin("NativeDrawing", base_revision="B")
    assert third["restored_native_models"] == native
    assert third["restored_models"] == [pad.stem]



def test_sw_import_maps_legacy_path_and_keeps_original_source_identity(sw_svc, tmp_path):
    svc, adapter = sw_svc
    source = tmp_path / "source"
    part = _write_native_references(source / "base" / "part.SLDPRT")
    other = _write_native_references(source / "cover" / part.name)
    legacy = tmp_path / "moved" / part.name
    unrelated = tmp_path / "library" / part.name
    drawing = _write_native_references(source / "sample.SLDDRW", legacy, part, unrelated)
    svc.policy.read_allow.append(source)
    adapter.sw = _reference_com(lambda _: True)

    mapping = {str(legacy): str(part)}
    begin = svc.change_begin("LegacySourcePaths", sources=[str(source)], reference_map=mapping)
    assert begin["reference_map"] == mapping and begin["bound_references"] == {drawing.name: 2}
    session = svc._session()
    copy = session.work / drawing.name
    target = session.work / "base" / part.name
    assert _native_references(copy) == [str(target), str(target), str(unrelated)]
    assert session.source_paths["base/part.SLDPRT"] == str(part)
    assert not legacy.exists()
    assert _native_references(drawing) == [str(legacy), str(part), str(unrelated)]
    assert (session.work / "cover" / other.name).is_file()

    _write_native_references(copy, unrelated)
    svc.rollback(0)
    assert _native_references(copy) == [str(target), str(target), str(unrelated)]
    assert svc._session().history()[0]["args"]["reference_map"] == mapping


@pytest.mark.parametrize("fault", ["unmatched", "not_imported", "conflict"])
def test_sw_import_rejects_invalid_reference_map_before_rebinding(sw_svc, tmp_path, fault):
    svc, adapter = sw_svc
    source = tmp_path / "source"
    part = _write_native_references(source / "part.SLDPRT")
    alternate = _write_native_references(source / "alternate.SLDPRT")
    legacy = tmp_path / "moved" / part.name
    drawing = _write_native_references(source / "sample.SLDDRW", legacy)
    svc.policy.read_allow.append(source)
    adapter.sw = _reference_com(lambda _: pytest.fail("invalid map reached native rebinding"))
    sources = [str(drawing), str(part)]
    if fault == "unmatched":
        reference_map, expected = {str(legacy.with_name("other.SLDPRT")): str(part)}, "REF_NOT_FOUND"
    elif fault == "not_imported":
        reference_map, expected = {str(legacy): str(alternate)}, "SPEC_INVALID"
    else:
        sources.append(str(alternate))
        reference_map, expected = {str(part): str(alternate), str(legacy): str(part)}, "SPEC_INVALID"

    with pytest.raises(CadError) as rejected:
        svc.change_begin("InvalidSourcePaths", sources=sources, reference_map=reference_map)
    assert rejected.value.code == expected
    assert not svc.sessions
    assert _native_references(drawing) == [str(legacy)]


def test_sw_import_saved_references_keeps_same_named_models_in_their_own_paths(sw_svc, tmp_path):
    svc, adapter = sw_svc
    archive = tmp_path / "archive"
    first = _write_native_references(archive / "base" / "Part.SLDPRT")
    second = _write_native_references(archive / "cover" / "Part.SLDPRT")
    subassembly = _write_native_references(archive / "cover" / "Cover.SLDASM", "Part.SLDPRT")
    legacy = archive / "old-location" / second.name
    root = _write_native_references(archive / "Fixture.SLDASM", first, subassembly, legacy)
    sheet = _write_native_references(archive / "Fixture.SLDDRW", root)
    decoy = _write_native_references(archive / "unreferenced" / second.name)
    files = (first, second, subassembly, root, sheet, decoy)
    originals = {path: path.read_bytes() for path in files}
    svc.policy.read_allow.append(archive)
    adapter.sw = _reference_com(lambda _: True)

    begin = svc.change_begin("CompleteReferences", sources=[str(sheet)], include_references=True,
                             reference_map={str(legacy): str(second)})

    work = Path(begin["workspace"]) / "work"
    copies = {Path(origin): work / relative for relative, origin in begin["imported_references"].items()}
    assert set(copies) == {first, second, subassembly, root}
    assert copies[first].parent != copies[second].parent
    assert _native_references(work / sheet.name) == [str(copies[root])]
    assert _native_references(copies[root]) == [str(copies[file]) for file in (first, subassembly, second)]
    assert {path.resolve() for path in adapter.saved_reference_paths(copies[subassembly], copies[subassembly].parent)} == {copies[second]}
    assert {path: path.read_bytes() for path in files} == originals


def test_sw_releases_imported_native_drawing_with_a_verified_pdf(sw_svc, tmp_path, monkeypatch):
    svc, adapter = sw_svc
    source = tmp_path / "source"
    part = _write_native_references(source / "Part.SLDPRT")
    drawing = _write_native_references(source / "Sheet.SLDDRW", part)
    originals = {path: path.read_bytes() for path in (part, drawing)}
    svc.policy.read_allow.append(source)
    adapter.sw = _reference_com(lambda _: True)
    begin = svc.change_begin("ImportedDrawing", sources=[str(drawing)], include_references=True)
    work = Path(begin["workspace"]) / "work"
    model, = begin["imported_references"]
    draft = work / drawing.name
    working_hash_basis = draft.read_bytes()
    content = drawing_pdf_bytes((297, 210))

    def read(path, expected):
        refs = _native_references(path)
        assert {Path(ref) for ref in refs} == expected
        return {"source": "cad", "file": str(path), "kind": "drawing", "references": refs, "dangling": 0}

    def export_working(path, output, preload, references):
        assert path == draft and not preload and references == {draft: {work / model}}
        output.write_bytes(content)
        return output, references

    def export_archived(path, fmt, output, release, references):
        assert path == release / draft.name and fmt == "pdf" and references == {path: {release / model}}
        read(path, references[path])
        output.write_bytes(content)
        return output

    def regenerate(path, output, references):
        read(path, references[path])
        output.write_bytes(drawing_pdf_bytes((297, 210), blank=True) if bad_replay else content)
        return output

    monkeypatch.setattr(adapter, "read_cold_native", read)
    monkeypatch.setattr(adapter, "drawing_pdf_sheets", lambda _: ((297, 210),))
    monkeypatch.setattr(adapter, "export_working_pdf", export_working)
    monkeypatch.setattr(adapter, "export_published", export_archived)
    monkeypatch.setattr(adapter, "read_drawing_bom_print_geometry", lambda *_: ((), ()))
    monkeypatch.setattr(adapter, "export_regenerated_drawing", regenerate)
    bad_replay = True
    sign_release(svc)
    with pytest.raises(CadError, match="printed drawing changed after regeneration"):
        svc.commit("A", verify_drawing_freshness=True)
    assert not (svc.policy.release_root / "ImportedDrawing" / "A").exists()
    assert not (work / "Sheet.pdf").exists()

    bad_replay = False
    result = svc.commit("A", verify_drawing_freshness=True)
    release = Path(result["release"])
    assert result["native_drawing_pdfs"] == {draft.name: "Sheet.pdf"}
    assert result["regenerated_drawings"] == [draft.name]
    assert (release / "Sheet.pdf").read_bytes() == content
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    record = manifest["release_references"][draft.name]
    assert record["internal"] == [model] and record["external"] == []
    assert record["drawing_pdf_inspection"]["native_sheet_layout_verified"]
    assert record["drawing_regeneration_verification"]["native_sha256"] == manifest["native_sha256"]
    assert draft.read_bytes() == working_hash_basis and not (work / "Sheet.pdf").exists()
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("fault", ["missing", "not_rebound"])
def test_sw_import_saved_references_discards_incomplete_workspaces(sw_svc, tmp_path, monkeypatch, fault):
    svc, adapter = sw_svc
    archive = tmp_path / "archive"
    target = archive / "actual" / "Part.SLDPRT"
    root = _write_native_references(archive / "Fixture.SLDASM", target)
    decoy = _write_native_references(archive / "elsewhere" / target.name)
    svc.policy.read_allow.append(archive)
    adapter.sw = _reference_com(lambda _: True)
    if fault == "not_rebound":
        _write_native_references(target)
        monkeypatch.setattr(adapter, "bind_source_copies", lambda _: {})

    with pytest.raises(CadError, match="could not be read" if fault == "missing" else "did not save the verified work references"):
        svc.change_begin("IncompleteReferences", sources=[str(root)], include_references=True)

    assert not svc.sessions and not list(svc.policy.workspace_root.glob("c-*"))
    assert _native_references(root) == [str(target)] and decoy.is_file()


def test_sw_import_binds_exact_source_paths_and_preserves_rollback_baseline(sw_svc, tmp_path, monkeypatch):
    svc, ad = sw_svc
    src = tmp_path / "source"
    part = _write_native_references(src / "base" / "plate.SLDPRT")
    other_part = _write_native_references(src / "cover" / "plate.SLDPRT")
    outside = _write_native_references(tmp_path / "library" / "plate.SLDPRT")
    svc.policy.read_allow.append(outside.parent)
    assembly = _write_native_references(src / "fixture.SLDASM", part, other_part, outside)
    drawing = _write_native_references(src / "fixture.SLDDRW", assembly)
    part.chmod(0o444)
    svc.policy.read_allow.append(src)
    ad.sw = _reference_com(lambda _owner: True)

    begin = svc.change_begin("ExactReferences", sources=[str(src)])
    assert begin["bound_references"] == {assembly.name: 2, drawing.name: 1}
    work = Path(begin["workspace"]) / "work"
    expected = [str(work / "base" / part.name), str(work / "cover" / other_part.name), str(outside)]
    assert _native_references(work / assembly.name) == expected
    assert _native_references(work / drawing.name) == [str(work / assembly.name)]
    assert (work / "base" / part.name).stat().st_mode & 0o200

    _write_native_references(work / assembly.name, outside)
    svc.rollback(0)
    assert _native_references(work / assembly.name) == expected
    assert _native_references(assembly) == list(map(str, (part, other_part, outside)))
    assert _native_references(drawing) == [str(assembly)]
    sign_release_with_clear_assemblies(svc, monkeypatch)
    svc.commit("A")
    assert svc.writeback()["files"] == []

    begin = svc.change_begin("ExactReferences", sources=[str(src)])
    work = Path(begin["workspace"]) / "work"
    for path in (work / assembly.name, work / drawing.name):
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    sign_release_with_clear_assemblies(svc, monkeypatch)
    svc.commit("B")
    svc.policy.writeback_allow.append(src)
    before = {path: path.read_bytes() for path in (part, other_part, assembly, drawing, outside)}
    ad.sw = _reference_com(lambda _owner: False)
    with pytest.raises(CadError, match="saved references differ after rebinding"):
        svc.writeback(confirm=True)
    assert all(path.read_bytes() == raw for path, raw in before.items())

    ad.sw = _reference_com(lambda _owner: True)
    written = svc.writeback(confirm=True)
    assert written["ok"] and [(f["file"], f["retargeted"]) for f in written["files"]] == [(assembly.name, 2), (drawing.name, 1)]
    assert _native_references(assembly) == list(map(str, (part, other_part, outside)))
    assert _native_references(drawing) == [str(assembly)]


@pytest.mark.parametrize("interference", ["none", "unchanged", "new", "grown", "wrong-reference", "library-drift"])
def test_sw_late_import_rebinds_an_existing_drawing_and_can_retry(sw_svc, tmp_path, monkeypatch, interference):
    from cadmcp.changeset import _sha256

    svc, ad = sw_svc
    src = tmp_path / "source"
    plate = _write_native_references(src / "plate.SLDPRT")
    leaf = _write_native_references(tmp_path / "library" / "shim.SLDPRT")
    library = _write_native_references(leaf.parent / "spacer.SLDASM", leaf)
    assembly = _write_native_references(src / "fixture.SLDASM", plate, library)
    drawing = _write_native_references(src / "fixture.SLDDRW", assembly)
    svc.policy.read_allow.extend([src, library.parent])
    refuse = True
    ad.sw = _reference_com(lambda owner: not (refuse and owner.name == assembly.name))
    begin = svc.change_begin("LateReferences", sources=[str(plate), str(drawing)])
    work = Path(begin["workspace"]) / "work"
    (work / "fixture.pdf").write_bytes(drawing_pdf_bytes(title="Before revision"))
    source_before = {p: p.read_bytes() for p in (plate, assembly, drawing)}
    dims = {"dimensions": [{"name": "Thickness", "unit": "mm", "value": 10}]}
    monkeypatch.setattr(ad, "inspect", lambda _path: dims)
    applied = []
    refreshed = []
    exports = []
    original_files = {path: path.read_bytes() for path in work.iterdir() if path.is_file()}
    session = svc._session()
    source_paths, source_hashes = session.source_paths.copy(), session.source_hashes.copy()
    source_copies = {path: path.read_bytes() for path in session.src.rglob("*") if path.is_file()}
    native_sheets = ((420, 297), (210, 297))
    approved_pages = ((native_sheets[0], False, "50"), (native_sheets[1], False, "20"))

    def edit(path, _edits):
        applied.append(path)
        assert (work / assembly.name).is_file()
        assert _native_references(work / drawing.name) == [str(work / assembly.name)]
        path.write_bytes(path.read_bytes() + b"\n")
        return {"regen": {"status": "ok"}, "after": dims}

    def refresh(path, preload, *, defer_pdf=False, accept_native_ordinates=False):
        expected = [work / plate.name]
        direct = expected[-1]
        if path.name == drawing.name:
            direct = work / assembly.name
            expected.append(direct)
            assert defer_pdf and accept_native_ordinates
        assert preload == expected
        refs = [direct, library] if path.name == assembly.name else [direct]
        assert _native_references(path) == list(map(str, refs))
        refreshed.append(path.name)
        path.write_bytes(path.read_bytes() + b"\n")
        if path.name == drawing.name and interference == "library-drift":
            leaf.write_bytes(b"changed shared shim after verifying interference")
        return {"status": "ok", "dangling": 0}

    def export(path, out, preload, references):
        assert path == work / drawing.name and preload == (work / plate.name, work / assembly.name)
        assert refreshed == [assembly.name, drawing.name]
        assert references == {path: {work / assembly.name}, work / assembly.name: {work / plate.name, library}, library: {leaf}}
        exports.append(path)
        out.write_bytes(drawing_pdf_pages(*approved_pages))
        return out, references

    monkeypatch.setattr(ad, "apply_edits", edit)
    monkeypatch.setattr(ad, "refresh", refresh)
    monkeypatch.setattr(ad, "drawing_pdf_sheets", lambda _path: native_sheets)
    monkeypatch.setattr(ad, "drawing_annotation_references", lambda _path: None)
    monkeypatch.setattr(ad, "export_working_pdf", export)

    def measure(path, preload):
        assert path == work / assembly.name
        after = bool(applied)
        assert preload == ((work / plate.name,) if after else ())
        volume = {"none": 0, "unchanged": 1, "new": 2 * after, "grown": 1 + int(after), "wrong-reference": 0,
                  "library-drift": 0}[interference]
        reference = plate if after and interference == "wrong-reference" else work / plate.name
        return {"file": str(path), "references": [str(reference), str(library), str(leaf)],
                "interferences": [{"components": ["nested-1/base-1", "pad-1"], "volume_mm3": volume}] if volume else []}

    monkeypatch.setattr(ad, "measure_edit_interference", measure)
    edits = [{"op": "set_dimension", "name": "Thickness", "value": 12}]
    with pytest.raises(CadError, match="saved references differ after rebinding"):
        svc.edit_existing(plate.name, edits)
    assert applied == [] and not (work / assembly.name).exists()
    assert _native_references(work / drawing.name) == [str(assembly)]
    assert session.source_paths == source_paths and session.source_hashes == source_hashes
    assert {path: path.read_bytes() for path in session.src.rglob("*") if path.is_file()} == source_copies

    refuse = False
    if interference == "library-drift":
        with pytest.raises(CadError, match="rolled back after external reference check failed.*shim.SLDPRT.*recorded SHA-256"):
            svc.edit_existing(plate.name, edits)
        assert refreshed == [assembly.name, drawing.name] and not exports and not svc._session().edits
        assert {path: path.read_bytes() for path in work.iterdir() if path.is_file()} == original_files
        assert session.source_paths == source_paths and session.source_hashes == source_hashes
        assert {path: path.read_bytes() for path in session.src.rglob("*") if path.is_file()} == source_copies
        assert leaf.read_bytes() == b"changed shared shim after verifying interference"
        return
    if interference in {"new", "grown", "wrong-reference"}:
        message = "native interference increased" if interference != "wrong-reference" else "original source instead of its workspace copy"
        with pytest.raises(CadError, match=f"rolled back after assembly check failed.*{message}") as rejected:
            svc.edit_existing(plate.name, edits)
        if interference in {"new", "grown"}:
            assert rejected.value.hint in {"0 → 2 mm³", "1 → 2 mm³"}
        assert refreshed == [assembly.name] and not svc._session().edits
        assert {path: path.read_bytes() for path in work.iterdir() if path.is_file()} == original_files
        assert session.source_paths == source_paths and session.source_hashes == source_hashes
        assert {path: path.read_bytes() for path in session.src.rglob("*") if path.is_file()} == source_copies
        return
    result = svc.edit_existing(plate.name, edits)
    assert result["applied"] and result["rules"]["passed"]
    assert result["imported_dependents"] == [assembly.name]
    assert refreshed == [assembly.name, drawing.name]
    verification = result["assembly_verification"][assembly.name]
    assert verification["before"]["interferences"] == verification["after"]["interferences"]
    assert verification["before"]["references"] != verification["after"]["references"]
    assert result["refreshed"][-1]["exports"] == [str(work / "fixture.pdf")]
    printing = result["refreshed"][-1]["pdf_inspection"]
    assert printing["native_page_count_verified"] and printing["native_sheet_layout_verified"]
    assert printing["loaded_native_references"] == {str(work / drawing.name): [str(work / assembly.name)],
                                                   str(work / assembly.name): sorted(map(str, (work / plate.name, library))),
                                                   str(library): [str(leaf)]}
    assert [row["size_mm"] for row in printing["sheets"]] == [pytest.approx(size, abs=0.3) for size in native_sheets]
    assert (work / "fixture.pdf").read_bytes().startswith(b"%PDF-")
    assert applied == [work / plate.name]
    assert all(path.read_bytes() == original for path, original in source_before.items())
    assert result["refreshed"][-1]["pdf_external_sha256"] == {str(path): _sha256(path) for path in (library, leaf)}
    original_library = leaf.read_bytes()
    leaf.write_bytes(b"different spacer while retaining its name")
    with monkeypatch.context() as signing:  # 签署前的干涉检查：已装入工作区的装配不需要预装清单
        signing.setattr(ad, "measure_edit_interference", lambda path, preload: {
            "file": str(path), "references": [], "interferences": []})
        sign_release(svc)
    with pytest.raises(CadError, match="external native references differ from the PDF inputs"):
        svc.commit("A")
    assert not (svc.policy.release_root / "LateReferences" / "A").exists()
    leaf.write_bytes(original_library)
    archive = svc.policy.release_root / "LateReferences" / "A"
    payload = drawing_pdf_pages(*approved_pages, title="Re-exported file")
    attempts = []

    def export_archived(source, fmt, out, release, references):
        assert source == archive / drawing.name and fmt == "pdf" and release == archive
        assert references[source] == {archive / assembly.name}
        assert references[archive / assembly.name] == {archive / plate.name, library} and references[library] == {leaf}
        attempts.append(payload)
        out.write_bytes(payload)
        return out

    def read_bom_print_geometry(source, references):
        assert source == archive / drawing.name and references == {archive / assembly.name}
        return (), ()

    monkeypatch.setattr(ad, "export_published", export_archived)
    monkeypatch.setattr(ad, "read_drawing_bom_print_geometry", read_bom_print_geometry)
    with monkeypatch.context() as signing:  # 外部引用换回原件后须重签
        signing.setattr(ad, "measure_edit_interference", lambda path, preload: {
            "file": str(path), "references": [], "interferences": []})
        sign_release(svc)
    published = svc.commit("A")
    assert attempts == [payload]
    attempts.clear()
    manifest = json.loads((archive / "change_report.json").read_text(encoding="utf-8"))
    record = manifest["release_references"][drawing.name]
    assert published["native_drawing_pdfs"] == {drawing.name: "fixture.pdf"}
    assert _native_references(archive / drawing.name) == [str(archive / assembly.name)]
    assert record["drawing_pdf"]["sha256"] == printing["sha256"]
    assert record["drawing_pdf_inspection"]["native_sheet_sizes_mm"] == [list(size) for size in native_sheets]
    assert record["archived_pdf_verification"]["page_count"] == 2
    assert svc.writeback()["new_files_not_written"] == ["fixture.pdf"]

    verified = svc.export_release(str(archive / drawing.name), "pdf")
    assert verified["pdf_comparison"] == {
        "archived_pdf_sha256": printing["sha256"], "page_count": 2, "rendered_pages_match": True,
    }
    assert verified["sha256"] != printing["sha256"]
    output = Path(verified["file"])
    original_output = payload

    payload = drawing_pdf_pages(approved_pages[0], (native_sheets[1], False, "22"))
    with pytest.raises(CadError, match="failed the archive comparison") as rejected:
        svc.export_release(str(archive / drawing.name), "pdf")
    assert "page 2 differs" in rejected.value.hint
    assert output.read_bytes() == original_output

    payload = drawing_pdf_bytes()
    with pytest.raises(CadError, match="failed print validation") as rejected:
        svc.export_release(str(archive / drawing.name), "pdf")
    assert "Expected 2 drawing pages" in rejected.value.hint
    assert output.read_bytes() == original_output

    manifest_path = archive / "change_report.json"
    original_manifest = manifest_path.read_bytes()
    del record["drawing_pdf"], record["drawing_pdf_inspection"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(CadError, match="cannot verify archived PDF"):
        svc.export_release(str(archive / drawing.name), "pdf")
    assert len(attempts) == 3
    manifest_path.write_bytes(original_manifest)

    with (archive / "fixture.pdf").open("ab") as companion:
        companion.write(b"corrupt archive hash")
    with pytest.raises(CadError, match="cannot verify archived PDF") as rejected:
        svc.export_release(str(archive / drawing.name), "pdf")
    assert "recorded SHA-256" in rejected.value.hint and len(attempts) == 3
    assert output.read_bytes() == original_output


@pytest.mark.parametrize("already_open", [False, True])
def test_sw_reads_ordered_native_drawing_paper_and_restores_active_sheet(sw_svc, tmp_path, monkeypatch, already_open):
    _, adapter = sw_svc
    path = tmp_path / "mixed_paper.SLDDRW"
    sizes = {"A3": (0.420, 0.297), "A4": (0.210, 0.297)}
    active_sheet = "A4"
    closed = []

    def activate(name):
        nonlocal active_sheet
        active_sheet = name
        return name in sizes

    def get_sheet():
        name = active_sheet
        return SimpleNamespace(GetName=lambda: name, GetSize=lambda: (0, *sizes[name]))

    drawing = SimpleNamespace(GetCurrentSheet=get_sheet, GetSheetNames=lambda: tuple(sizes), ActivateSheet=activate,
                              GetPathName=lambda: str(path))
    adapter.sw = SimpleNamespace(GetOpenDocumentByName=lambda _path: drawing if already_open else None,
                                 GetCurrentWorkingDirectory=lambda: str(tmp_path), SetCurrentWorkingDirectory=lambda _dir: True)
    ex = SimpleNamespace(model=drawing, _qi=lambda doc, _interface: doc,
                         op_open_document=lambda *_args, **_options: None,
                         op_close_document=lambda: closed.append(path))
    monkeypatch.setattr(adapter, "_executor", lambda: ex)

    assert adapter.drawing_pdf_sheets(path) == ((420, 297), (210, 297))
    assert active_sheet == "A4"
    assert closed == ([] if already_open else [path])


def test_sw_counts_dangling_annotations_on_inactive_sheets(sw_svc):
    _, adapter = sw_svc
    ex = adapter._executor()
    title_view = SimpleNamespace(GetAnnotations=lambda: ())
    good_view = SimpleNamespace(GetAnnotations=lambda: [SimpleNamespace(IsDangling=lambda: False)])
    bad_view = SimpleNamespace(GetAnnotations=lambda: [SimpleNamespace(IsDangling=lambda: True)])
    ex.model = SimpleNamespace(GetViews=lambda: ((title_view, good_view), (title_view, bad_view)))

    assert ex.op_count_dangling() == {"dangling": 1}
    assert ex.readback["dangling"] == 1


def test_sw_native_dangling_annotations_keep_each_sheet_context(sw_svc):
    _, adapter = sw_svc
    ex = adapter._executor()
    active = "Cover"
    activated = []

    def activate(name):
        nonlocal active
        activated.append(name)
        active = name
        return True

    def sheet():
        return SimpleNamespace(GetName=lambda: active, GetSize=lambda: (0, .210 if active == "Cover" else .420, .297))

    def annotation(id_, position, layer=""):
        return SimpleNamespace(IsDangling=lambda: True, GetType=lambda: 4, GetName=lambda: id_,
                               GetPosition=lambda: position, Visible=1, Layer=layer)

    cover = SimpleNamespace(GetName2=lambda: "Cover", GetAnnotations=lambda: [])
    detail = SimpleNamespace(GetName2=lambda: "Details", GetAnnotations=lambda: [])
    view = SimpleNamespace(GetName2=lambda: "Front", GetAnnotations=lambda: [
        annotation("D2", (.300, .184, 0.)),
        annotation("D5", (-.018, .170, 0.)),
        annotation("D9", (.150, .170, 0.), "hidden-template"),
        annotation("D11", (float("nan"), .170, 0.)),
    ])
    ex.model = SimpleNamespace(GetViews=lambda: ((cover,), (detail, view)), GetCurrentSheet=sheet,
                               ActivateSheet=activate, GetLayerManager=lambda: SimpleNamespace(
                                   GetLayer=lambda _: SimpleNamespace(Visible=False)))

    report = ex.op_count_dangling(include_details=True)
    assert report["dangling"] == 4
    assert [(row["id"], row["anchor_on_page"], row["visible"]) for row in report["dangling_annotations"]] == [
        ("D2", True, True), ("D5", False, True), ("D9", True, False), ("D11", None, True)]
    assert report["dangling_annotations"][0] == {
        "sheet": "Details", "view": "Front", "id": "D2", "annotation_type": 4,
        "position_mm": [300., 184.], "anchor_on_page": True, "visible": True}
    assert active == "Cover" and activated == ["Details", "Cover"]


@pytest.mark.parametrize("fault", [None, "dimension_retargeted", "note_retargeted_on_save", "identity_unavailable",
                                   "gtol_value", "gtol_hidden", "gtol_added", "gtol_retargeted", "gtol_datum_on_save"])
def test_sw_existing_drawing_keeps_attachments_on_their_original_geometry(sw_svc, tmp_path, monkeypatch, fault):
    from cadmcp.adapters.solidworks.executor import OpFailed

    svc, adapter = sw_svc
    source = tmp_path / "source"
    master = _write_native_references(source / "plate.SLDPRT")
    original = _write_native_references(source / "plate.SLDDRW", master)
    svc.policy.read_allow.append(source)
    adapter.sw = _reference_com(lambda _owner: True)
    svc.change_begin("NativeAnnotations", sources=[str(source)])
    work = svc._session().work
    part, drawing = work / master.name, work / original.name
    pdf = drawing.with_suffix(".pdf")
    old_pdf = drawing_pdf_bytes(title="Original drawing")
    pdf.write_bytes(old_pdf)
    before = {path: path.read_bytes() for path in (part, drawing, pdf)}
    stage = "original"
    exported = []

    def compare(first, second):
        return int(getattr(first, "value", first)[1:] == getattr(second, "value", second)[1:])

    def persistent(entity):
        if entity == "unavailable":
            return None
        return bytes([0 if stage == "original" else 1]) + entity.encode("ascii")

    part_document = SimpleNamespace(GetPathName=lambda: str(part), GetTitle=lambda: part.name, Extension=SimpleNamespace(
        GetCorresponding2=lambda entity: entity.removeprefix("projected-"), GetPersistReference3=persistent, IsSamePersistentID=compare))
    adapter.sw.GetMathUtility = lambda: None
    adapter.sw.GetOpenDocumentByName = lambda file: part_document if file == str(part) else None
    adapter.sw.OpenDoc6 = lambda file, *_args: part_document if file == str(part) else None

    def annotation(kind, name, entities, *, visible=True, xml=None):
        kinds = {"dimension": adapter.constants.swDisplayDimension, "note": adapter.constants.swNote, "gtol": adapter.constants.swGTol}
        return SimpleNamespace(GetType=lambda: kinds[kind],
                               GetName=lambda: name, Visible=int(visible), Layer="", IsDangling=lambda: False,
                               GetAttachedEntities3=lambda: entities, GetSpecificAnnotation=lambda: SimpleNamespace(
                                   GetFormat=lambda: 2, GetFrameCount=lambda: 1, GetTextCount=lambda: 0,
                                   GetFrame=lambda _: SimpleNamespace(GetSymbolXml=lambda: xml)))

    def view(name, items):
        return SimpleNamespace(GetName2=lambda: name, GetAnnotations=lambda: items, ReferencedDocument=part_document)

    def executor():
        dimension = ["plate-edge", "hole-edge"] if stage == "original" else ["hole-edge", "plate-edge"]
        if stage != "original" and fault == "dimension_retargeted":
            dimension[1] = "other-edge"
        if stage != "original" and fault == "identity_unavailable":
            dimension[1] = None
        note_edge = "projected-other-hole" if stage == "saved" and fault == "note_retargeted_on_save" else "projected-hole"
        value = "0.08" if stage != "original" and fault == "gtol_value" else "0.05"
        datum = "B" if stage == "saved" and fault == "gtol_datum_on_save" else "A"
        xml = (f"<GtolFrame><ToleranceSymbol>IGTOL-POSI</ToleranceSymbol><ToleranceRangeInfo>"
               f"<PrimaryToleranceValue>{value}</PrimaryToleranceValue></ToleranceRangeInfo><DatumCompartment>"
               f"<DatumDetail><DatumLetter>{datum}</DatumLetter></DatumDetail></DatumCompartment></GtolFrame>")
        gtol_edge = "other-edge" if stage != "original" and fault == "gtol_retargeted" else "plate-edge"
        gtol = annotation("gtol", "Position1", [gtol_edge], xml=xml,
                          visible=not (stage != "original" and fault == "gtol_hidden"))
        inserted = [annotation("gtol", "Unexpected", [], xml=xml)] if stage != "original" and fault == "gtol_added" else []
        front = (view("General", []),)
        detail = (view("Inspection", []), view("Detail A", [annotation("dimension", "D1", dimension),
                                                            annotation("note", "Drill witness", [note_edge]),
                                                            annotation("dimension", "Silhouette", [None]),
                                                            annotation("note", "Free text", []), gtol, *inserted]))
        ex = adapter._executor()
        ex.op_close_document = lambda: None
        ex.model = SimpleNamespace(GetSheetNames=lambda: ["General", "Inspection"], GetUnits=lambda: (3,),
                                   GetViews=lambda: (front, detail) if stage == "original" else (detail, front),
                                   Extension=SimpleNamespace(GetPersistReference3=lambda entity: None if entity.startswith("projected-") else persistent(entity),
                                                             IsSamePersistentID=compare))
        return ex

    @contextmanager
    def open_drawing(path, **_options):
        assert path == drawing
        yield executor()

    def refresh_drawing(path, ops, tag):
        nonlocal stage
        assert path == drawing and tag == "refresh"
        names = [op.op for op in ops]
        check = names.index("check_drawing_annotation_references")
        assert names.index("rebuild") < check < names.index("save_document")
        stage = "rebuilt"
        ex = executor()
        try:
            ex.op_check_drawing_annotation_references(**ops[check].args)
        except OpFailed as exc:
            return ex, {"status": "errors",
                        "log": [{"op": names[check], "ok": False, "error": str(exc)}]}
        drawing.write_bytes(drawing.read_bytes() + b"\n")
        stage = "saved"
        return ex, {"status": "ok", "log": []}

    dims = {"dimensions": [{"name": "Thickness", "unit": "mm", "value": 10}]}

    def edit(path, _edits):
        path.write_bytes(path.read_bytes() + b"\n")
        return {"regen": {"status": "ok"}, "after": dims}

    def export(path, output, _preload, references):
        assert references[path] == {part}
        exported.append(path)
        output.write_bytes(drawing_pdf_pages(((420, 297), False), ((210, 297), False)))
        return output, references

    monkeypatch.setattr(adapter, "inspect", lambda _path: dims)
    monkeypatch.setattr(adapter, "apply_edits", edit)
    monkeypatch.setattr(adapter, "_native_document", open_drawing)
    monkeypatch.setattr(adapter, "_edit_run", refresh_drawing)
    monkeypatch.setattr(adapter, "drawing_pdf_sheets", lambda _path: ((420, 297), (210, 297)))
    monkeypatch.setattr(adapter, "export_working_pdf", export)
    edits = [{"op": "set_dimension", "name": "Thickness", "value": 12}]

    if fault in {"note_retargeted_on_save", "gtol_datum_on_save"}:
        with pytest.raises(CadError, match="rolled back.*saved drawing lost annotation references") as rejected:
            svc.edit_existing(part.name, edits)
        why, annotation_name = (("tolerance_frame_changed", "Position1") if fault == "gtol_datum_on_save"
                                else ("reference_retargeted", "Drill witness"))
        assert why in rejected.value.hint and annotation_name in rejected.value.hint
        assert not exported and {path: path.read_bytes() for path in before} == before
        return

    result = svc.edit_existing(part.name, edits)
    report, = result["refreshed"]
    if fault:
        name, expected_reason = {"dimension_retargeted": ("D1", "reference_retargeted"),
                                 "identity_unavailable": ("D1", "reference_identity_unverified"),
                                 "gtol_value": ("Position1", "tolerance_frame_changed"),
                                 "gtol_hidden": ("Position1", "annotation_missing"),
                                 "gtol_added": ("Unexpected", "tolerance_frame_added"),
                                 "gtol_retargeted": ("Position1", "reference_retargeted")}[fault]
        finding, = [row for row in result["findings"] if row["rule"] == "E010"]
        detail, = finding["annotations"]
        assert (detail["sheet"], detail["id"], detail["reason"]) == (2, name, expected_reason)
        assert not exported and drawing.read_bytes() == before[drawing] and pdf.read_bytes() == old_pdf
    else:
        assert result["rules"]["passed"] and exported == [drawing]
        assert report["annotation_targets_verified"] == report["annotation_targets_verified_after_save"] == 4
        assert report["tolerance_frames_checked"] == 1
        assert report["annotation_targets_unverified"] == 1 and report["pdf_inspection"]["page_count"] == 2
        measured, = [row["tolerance"] for row in executor().drawing_annotation_references(tolerances_only=True)]
        assert measured == {"type": "position", "value_mm": pytest.approx(1.27), "diameter": False, "datums": ["A"]}


def test_sw_assembly_step_activates_and_exports_full_model(sw_svc, tmp_path):
    _, ad = sw_svc
    asm = tmp_path / "fixture.SLDASM"
    asm.write_bytes(b"assembly")
    destination = tmp_path / "out" / "fixture.step"
    calls = []

    def save(path, version, options):
        calls.append("save")
        assert options == ad.constants.swSaveAsOptions_Silent | ad.constants.swSaveAsOptions_Copy
        assert Path(path) != destination
        Path(path).write_bytes(b"ISO-10303-21;\n")
        return 0

    doc = SimpleNamespace(GetTitle=lambda: "fixture.SLDASM", GetPathName=lambda: str(asm),
                          ClearSelection2=lambda all_: calls.append(("clear", all_)), SaveAs3=save)

    def open_(path, doc_type, opts, *_):
        assert path == str(asm) and doc_type == ad.constants.swDocASSEMBLY
        assert opts & ad.constants.swOpenDocOptions_ReadOnly
        calls.append("open")
        return doc

    def activate(title, *_):
        assert title == "fixture.SLDASM"
        calls.append("activate")
        return doc, 0

    ad.sw = SimpleNamespace(GetMathUtility=lambda: None, GetOpenDocumentByName=lambda path: None,
                            OpenDoc6=open_, ActivateDoc3=activate, CloseDoc=lambda title: calls.append("close"))
    assert ad.export(asm, "step", destination) == destination
    assert calls == ["open", "activate", ("clear", True), "save", "close"]
    assert destination.read_bytes().startswith(b"ISO-10303-21;")

    calls.clear()
    ad.sw.GetOpenDocumentByName = lambda path: doc
    ad.sw.ActivateDoc3 = lambda *_: SimpleNamespace(GetPathName=lambda: str(tmp_path / "other.SLDASM"))
    with pytest.raises(CadError) as wrong_doc:
        ad.export(asm, "step", destination)
    assert wrong_doc.value.code == NATIVE_ERROR
    assert calls == ["open"] and destination.read_bytes().startswith(b"ISO-10303-21;")

    ad.sw.ActivateDoc3 = activate
    doc.SaveAs3 = lambda *_: 0  # COM can report success without handing back an output file.
    with pytest.raises(CadError) as missing:
        ad.export(asm, "step", destination)
    assert missing.value.code == NATIVE_ERROR
    assert destination.read_bytes().startswith(b"ISO-10303-21;")

    calls.clear()
    ad.sw.GetOpenDocumentByName = lambda path: None
    doc.GetPathName = lambda: str(tmp_path / "elsewhere" / asm.name)
    with pytest.raises(CadError, match="opened a different document"):
        ad.export(asm, "step", destination)
    assert calls == ["open"]


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("native_error,print_error,attempts_print", [
    (1, False, True), (1, True, True), (4096, False, True), (4096, True, True), (4097, False, True),
    (2048, False, False), (2049, False, False),
])
def test_sw_drawing_pdf_virtual_print_fallback_preserves_existing_output_on_failure(
    sw_svc, tmp_path, monkeypatch, native_error, print_error, attempts_print, saved
):
    _, adapter = sw_svc
    ex = adapter._executor()
    ex.saved_path = tmp_path / "sheet.SLDDRW" if saved else None
    properties = SimpleNamespace(GetNames=lambda: ())
    ex.model = SimpleNamespace(SaveAs3=lambda *args: native_error,
                               GetType=lambda: ex.c.swDocDRAWING,
                               Extension=SimpleNamespace(CustomPropertyManager=lambda _: properties))
    destination = tmp_path / "sheet.pdf"
    destination.write_bytes(b"prior PDF")
    attempts = []

    def print_pdf(path):
        assert path != destination
        attempts.append(path)
        if print_error:
            raise OpFailed("printer unavailable")
        path.write_bytes(b"%PDF-1.7\n%%EOF\n")

    monkeypatch.setattr(ex, "_print_drawing_pdf", print_pdf)
    if not attempts_print or print_error:
        with pytest.raises(OpFailed, match=str(native_error)):
            ex.export_copy(destination, "pdf")
        assert destination.read_bytes() == b"prior PDF"
    else:
        ex.export_copy(destination, "pdf")
        assert destination.read_bytes() == b"%PDF-1.7\n%%EOF\n"
        assert ex.readback["pdf_export_save_as_error"] == native_error
    assert len(attempts) == int(attempts_print)


@pytest.mark.parametrize("fault", [None, "lost", "changed", "face", "duplicate", "view", "name", "leader", "crossing",
                                  "unmeasured", "no_binding", "extra", "adjacent", "depth", "diameter", "axis", "no_rim"])
def test_reverse_counterbore_export_matches_plan_after_reopen(sw_svc, tmp_path, monkeypatch, fault):
    _, adapter = sw_svc
    ex = adapter._executor()
    ex.saved_path = tmp_path / "seat.SLDDRW"
    destination = ex.saved_path.with_suffix(".pdf")
    destination.write_bytes(b"prior PDF")
    text = "6×Φ4.5 通，背面沉孔 Φ8 深 5 ±0.03"
    spec = {"ref": "ReverseMounts", "role": "front", "text": text,
            "rim": {"instance": 0, "center_mm": [22, -13, 9], "axis": [0, 0, -1], "diameter_mm": 4.5}}
    if fault != "no_binding":
        ex.readback["reverse_counterbore_bindings"] = [
            {"ref": "ReverseMounts", "role": "front", "view": "View1", "name": "Note7"}]
    events = []
    monkeypatch.setattr(ex, "op_close_document", lambda: events.append("close"))
    ex.sw = SimpleNamespace(GetOpenDocumentByName=lambda path: None)
    monkeypatch.setattr(ex, "op_open_document", lambda path, readonly: events.append((path, readonly)))

    def save(path, *_):
        Path(path).write_bytes(b"%PDF-1.7\n%%EOF\n")
        return 0

    properties = SimpleNamespace(GetNames=lambda: ())
    ex.model = SimpleNamespace(SaveAs3=save, GetType=lambda: ex.c.swDocDRAWING,
                               Extension=SimpleNamespace(CustomPropertyManager=lambda _: properties))
    row = {"view": "View2" if fault == "view" else "View1", "name": "Note8" if fault == "name" else "Note7",
           "text": text.replace("±", "+") if fault == "changed" else text,
           "leader_attached": fault != "leader", "layout_status": "crossing" if fault == "crossing" else "clear",
           "status": "unmeasured" if fault == "unmeasured" else "verified"}
    if fault != "no_rim":
        row["leader_circle"] = {"center_mm": [22, 13 if fault == "adjacent" else -13, 4 if fault == "depth" else 9],
                                "axis": [0, 1, 0] if fault == "axis" else [0, 0, 1],
                                "diameter_mm": 8 if fault == "diameter" else 4.5}
    if fault == "face":
        row["text"] = text.replace("背面", "正面")
    rows = [] if fault == "lost" else [row]
    if fault in ("duplicate", "extra"):
        rows.append(dict(row, name="Note9" if fault == "extra" else "Note7"))
    monkeypatch.setattr(ex, "drawing_hole_notes", lambda: rows)
    monkeypatch.setattr(ex, "_checked_hole_notes", lambda output, notes, **kwargs: notes)

    ex.saved_path.write_bytes(b"prior drawing")

    def run(ops, out_dir, name):
        ex.saved_path.write_bytes(b"new drawing")
        ex.op_export(**ops[-1].args)
        return ex, {}

    ops = [SimpleNamespace(op="export", args=dict(format="pdf", reopen_saved=True, required=True,
                                                reverse_counterbores=[spec]))]
    monkeypatch.setattr(adapter, "_drawing_ops", lambda *args: ops)
    monkeypatch.setattr(adapter, "_run", run)

    def export():
        plan = SimpleNamespace(name="seat", model_kind="part")
        return adapter.build_drawing(plan, tmp_path / "seat.SLDPRT", tmp_path, SimpleNamespace(base_type="plate"))

    if fault:
        with pytest.raises(OpFailed, match="ReverseMounts|Unexpected reverse"):
            export()
        assert destination.read_bytes() == b"prior PDF"
        assert ex.saved_path.read_bytes() == b"prior drawing"
    else:
        export()
        check, = ex.readback["drawing_pdf_inspection"]["hole_note_print_checks"]
        assert check["planned_ref"] == spec["ref"] and check["planned_text"] == text
        assert destination.read_bytes().startswith(b"%PDF")
    assert events == ["close", (str(ex.saved_path), True)]


@pytest.mark.parametrize("fault", ["missing", "empty", "deviation", "witness"])
def test_saved_floor_must_keep_original_tolerance_and_edges(sw_svc, fault):
    import json

    from cadmcp.adapters.solidworks import section_floor_dimension as floor

    _, adapter = sw_svc
    ex = adapter._executor()
    expected = [{"ref": "PressSeat.floor_thickness", "value_mm": 15, "deviations_mm": [-.05, .05],
                 "witness_points_mm": [[-11, 0, 0], [-11, 0, 15]]}]
    saved = [] if fault == "empty" else [dict(expected[0])]
    if fault == "deviation":
        saved[0]["deviations_mm"] = [-.15, .15]
    if fault == "witness":
        saved[0]["witness_points_mm"] = [[0, 0, 0], [0, 0, 15]]
    props = SimpleNamespace(GetNames=lambda: () if fault == "missing" else [floor._PROPERTY],
                            Get6=lambda *_: (None, None, json.dumps(saved)))
    ex.model = SimpleNamespace(Extension=SimpleNamespace(CustomPropertyManager=lambda _: props))
    with pytest.raises(OpFailed, match="PressSeat.floor_thickness"):
        floor.read(ex, expected=expected)


@pytest.mark.parametrize("pick", ["correct", "wrong", "hidden", "none", "missing", "ambiguous", "redirected"])
def test_sw_reverse_leader_selects_and_remeasures_exit_edge(pick):
    from cadmcp.adapters.solidworks.hole_note_print import _leader_circle, select_exit_rim

    def circle(y, z):
        return SimpleNamespace(GetCurve=lambda: SimpleNamespace(IsCircle=lambda: True,
                               CircleParams=(.031, y, z, 0., 0., 1., .00275)))

    correct, wrong, hidden = circle(-.018, .012), circle(.018, .012), circle(-.018, .0065)
    edges = [wrong, hidden] + [correct] * {"missing": 0, "ambiguous": 2}.get(pick, 1)
    selected = [] if pick == "none" else [{"correct": correct, "hidden": hidden}.get(pick, wrong)]
    scans = []

    def bodies(*args):
        scans.append(True)
        return [SimpleNamespace(GetEdges=lambda: edges)]

    def select(entity, append):
        selected.append(wrong if pick == "redirected" else entity)
        return True

    manager = SimpleNamespace(GetSelectedObjectCount2=lambda _: len(selected), GetSelectedObjectType3=lambda *_: 1,
                              GetSelectedObject6=lambda *_: selected[0])
    model = SimpleNamespace(SelectionManager=manager, ClearSelection2=lambda _: selected.clear())
    view = SimpleNamespace(Name="Top", ReferencedDocument=SimpleNamespace(GetBodies2=bodies), SelectEntity=select)
    ex = SimpleNamespace(model=model, _qi=lambda obj, _: obj, _k=lambda _, value: value,
                         _native_annotation_targets=lambda _: selected, _annotation_entity_types=lambda _: [1])
    rim = {"center_mm": [31, -18, 12], "axis": [0, 0, -1], "diameter_mm": 5.5}
    if pick in ("missing", "ambiguous", "redirected"):
        with pytest.raises(OpFailed, match="ReverseMounts"):
            select_exit_rim(ex, view, "ReverseMounts", rim)
        return
    select_exit_rim(ex, view, "ReverseMounts", rim)
    assert selected == [correct] and len(scans) == int(pick != "correct")
    measured = _leader_circle(ex, SimpleNamespace(GetLeaderCount=lambda: 1))
    assert measured["center_mm"] == pytest.approx(rim["center_mm"])
    assert measured["diameter_mm"] == pytest.approx(5.5)


def test_sw_assembly_centerlines_follow_their_own_view_sketch(sw_svc):
    _, adapter = sw_svc
    ex = adapter._executor()
    ex.views = {name: SimpleNamespace(Name=name) for name in ("front", "top")}
    captured, active = [], []
    ex.model = SimpleNamespace(ActivateView=active.append, ClearSelection2=lambda *_: None,
                               SketchManager=SimpleNamespace(CreateCenterLine=lambda *args: captured.append(args) or True))
    ex._view_sketch_points = lambda v, pair: [(x/500, y/500, 0) for x, y in pair] if v.Name == "top" else [
        (x/1000, y/1000, 0) for x, y in pair]
    ex.op_sheet_centerlines([[(10, 12), (10, 16)]] * 2, ["top", "front"])
    assert active == ["top", "front", ""]
    assert captured == [(.020, .024, 0, .020, .032, 0), (.010, .012, 0, .010, .016, 0)]


def test_sw_section_cut_creates_segments_in_the_parent_view_sketch(sw_svc):
    _, adapter = sw_svc
    ex = adapter._executor()
    transform = object()
    view = SimpleNamespace(Name="Top", ScaleDecimal=.5,
                           GetSketch=lambda: SimpleNamespace(ModelToSketchTransform=transform))
    ex.views = {"top": view}

    def local(point, matrix):
        assert matrix is transform
        x, y, z = point
        return SimpleNamespace(ArrayData=(x - .0635, y - .1065, z))

    ex.math = SimpleNamespace(CreatePoint=lambda p: SimpleNamespace(MultiplyTransform=lambda m: local(p, m)))
    segment = SimpleNamespace(Select4=lambda *_: True)
    requested = []
    section = SimpleNamespace(Name="Section A-A", ScaleDecimal=1., GetOutline=lambda: (.0338, .1538, .0972, .1822))
    ex.model = SimpleNamespace(ActivateView=lambda name: None, ClearSelection2=lambda *_: None,
                               SketchManager=SimpleNamespace(CreateLine=lambda *args: requested.append(args) or segment),
                               CreateSectionViewAt5=lambda *_: section)
    assert ex.op_section_cut("front", "top", "A", "full", [(30, 106.5), (97, 106.5)], (63.5, 168)) == {
        "name": "Section A-A", "segments": 1, "direction_reversed": True}
    assert len(requested) == 1 and requested[0] == pytest.approx((-.0335, 0., 0., .0335, 0., 0.))
    assert ex.views["front"] is section
    assert section.ScaleDecimal == .5  # 剖视与父视图同比例


def test_sw_toleranced_diameter_aligns_the_rendered_text_start(sw_svc):
    _, adapter = sw_svc
    executor = adapter._executor()
    data = SimpleNamespace(GetTextCount=lambda: 4,
                           GetTextAtIndex=[" ", "2×", "<MOD-DIAM>", "0.02"].__getitem__,
                           GetTextPositionAtIndex=lambda index: ((.001, .0534, .0595, .0691)[index], .14, -.01))
    moves = []
    annotation = SimpleNamespace(GetDisplayData=lambda: data, GetPosition=lambda: (.0673, .14014, -.01),
                                 SetPosition2=lambda *position: moves.append(position) or True)
    executor._align_diameter_text(SimpleNamespace(GetAnnotation=lambda: annotation), .0673, "PinHoles")

    assert len(moves) == 1 and moves[0] == pytest.approx((.0812, .14014, -.01))


def test_sw_shaft_diameter_readback_rejects_changed_limits(sw_svc, monkeypatch):
    from cadmcp.adapters.solidworks import shaft_diameter_tolerance
    from cadmcp.drawing_quality import verify_saved_shaft_diameters

    _, adapter = sw_svc
    ex = adapter._executor()
    props, text = {}, {}
    limits = [0.0, 0.0]
    tol = SimpleNamespace(Type=0, GetMinValue=lambda: limits[0], GetMaxValue=lambda: limits[1],
                          SetValues=lambda lo, hi: limits.__setitem__(slice(None), [lo, hi]) or True)
    native = SimpleNamespace(FullName="D1@Front@Tube.SLDDRW", SystemValue=.020, Tolerance=tol)
    ann = SimpleNamespace(Visible=1, Layer="", IsDangling=lambda: False,
                          GetAttachedEntities3=lambda: [object(), object()])
    display = SimpleNamespace(Type2=12, ShowDimensionValue=True, GetOverride=lambda: False,
                              GetDimension2=lambda _: native, GetAnnotation=lambda: ann,
                              SetText=lambda key, value: text.__setitem__(key, value), GetText=lambda key: text.get(key, ""))
    display.SetPrecision3 = lambda *values: setattr(display, "GetPrimaryTolPrecision2", values[2]) or 0
    view = SimpleNamespace(Name="Front", GetDisplayDimensions=lambda: [display])
    ex.views = {"front": view}
    ex.model = SimpleNamespace(Extension=SimpleNamespace(CustomPropertyManager=lambda _: SimpleNamespace(
        GetNames=lambda: list(props), Get6=lambda name, _: (0, "", props[name]))))
    monkeypatch.setattr(ex, "_qi", lambda obj, _: obj)
    monkeypatch.setattr(ex, "_dim_between_edges", lambda *args: display)
    monkeypatch.setattr(ex, "op_set_custom_properties", lambda data: props.update(data))

    ex.op_shaft_dimension("front", "diameter", "Φ20(0/-0.05)", None, "step0_dia", expected=20,
                          deviations=(-.05, 0.))
    saved = shaft_diameter_tolerance.read(ex, sheets=[(None, view)])
    dim = SimpleNamespace(ref="step0_dia", extra={"shaft_diameter_deviations": (-.05, 0.)}, value=20)
    checked = verify_saved_shaft_diameters(SimpleNamespace(dims=[dim]), saved)
    assert checked[0]["diameter_tolerance"] == {"lower": -.05, "upper": 0.}
    assert checked[0]["precision"] == 2
    limits[0] = -.06 / 1000
    with pytest.raises(OpFailed, match="deviations or display precision"):
        shaft_diameter_tolerance.read(ex, sheets=[(None, view)])


@pytest.mark.parametrize("override", [None, "无"])
def test_sw_compiles_surface_treatment_for_the_drawing_property_link(override):
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir.resolve import resolve_part

    part = resolve_part(PartSpec.model_validate({
        "name": "Plate", "part_no": "P-01", "title": "Plate", "material": "AL6061", "surface_treatment": "本色硬质阳极",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 55, "height": 45}, "thickness": 20},
    }))
    title_block = {"SurfaceTreatment": override} if override is not None else {}
    plan = plan_part_drawing(DrawingSpec(model=part.name, title_block=title_block), part)
    ops = compile_drawing(plan, "Plate.SLDPRT")

    expected = override or "本色硬质阳极"
    properties = next(op.args["properties"] for op in ops if op.op == "set_custom_properties")
    assert properties["SurfaceTreatment"] == expected
    assert next(op.args["expected"] for op in ops if op.op == "fit_drawing_treatment") == expected


def test_sw_compiles_hole_symbols_to_native_library_tags():
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir.resolve import resolve_part

    part = resolve_part(PartSpec.model_validate({
        "name": "HolePlate", "part_no": "H-01", "title": "Hole plate", "material": "AL6061",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 72, "height": 50}, "thickness": 16},
        "features": [
            {"feature": "hole", "name": "Mount", "type": "counterbore", "size": "M5", "positions": [[14, -8]],
             "counterbore": {"diameter": 10, "depth": 6.5}},
            {"feature": "hole", "name": "Tap", "type": "tapped", "size": "M4", "face": "left", "depth": 11,
             "thread_depth": 8, "positions": [[0, 9]]},
        ],
    }))
    spec = DrawingSpec(model=part.name, views=[{"type": view} for view in ("front", "top", "left")], sections="none")
    plan = plan_part_drawing(spec, part)
    ops = compile_drawing(plan, "HolePlate.SLDPRT")
    notes = {op.args["ref"]: op.args["text"] for op in ops if op.op == "leader_note"}

    assert notes["Mount"] == "Φ5.5 通 <HOLE-SPOT>Φ10<HOLE-DEPTH>6.5"
    assert notes["Tap"] == "M4-6H <HOLE-DEPTH>8 底孔Φ3.3<HOLE-DEPTH>11"
    assert "⌴" in next(dim.text for dim in plan.dims if dim.ref == "Mount")


@pytest.mark.parametrize("fault", [None, "crossing", "off_sheet", "missing_view", "missing_bom", "first_build_crossing",
                                  "balloon_outside", "missing_native_balloon"])
def test_sw_new_assembly_pdf_is_verified_before_replacing_the_drawing_pair(sw_svc, tmp_path, monkeypatch, fault):
    from fake_pdf import draw_bom_pdf

    from cadmcp.adapters.solidworks import bom_balloon_repair
    from cadmcp.adapters.solidworks.compile import _finish_drawing_ops
    from cadmcp.changeset import _sha256

    _, adapter = sw_svc
    ex = adapter._executor()
    native = tmp_path / "fixture.SLDDRW"
    output = native.with_suffix(".pdf")
    sheet = (297, 210)
    view = SimpleNamespace(type="front", label=None, origin_on_sheet=(70, 145), size_mm=(70, 50))
    plan = SimpleNamespace(name=native.stem, model_kind="assembly", title_block={}, revisions=[], sheet_size=sheet,
                           views=[view], bom=[{"item": 1}], balloons=[{"item": 1}])
    if fault != "first_build_crossing":
        native.write_bytes(b"original drawing")
        output.write_bytes(b"original pdf")
    table = {"page": 1, "view": "Sheet1", "bounds_mm": (160, 40, 285, 135)}
    center = (26 if fault == "balloon_outside" else 45, 115)
    balloon = {"item": "1", "sheet": "Sheet1", "view": "Drawing View1", "name": "DetailItem1",
               "position_mm": [center[0] - .5, center[1] + 2]}
    opened = []

    def save(path, *_):
        path = Path(path)
        if path.suffix == ".pdf":
            crossing = {"crossing": 2_000_000, "off_sheet": -20_000, "first_build_crossing": 2_000_000}.get(fault)
            draw_bom_pdf(path, sheet_size=sheet, crossing_to=crossing,
                         view_outline=None if fault == "missing_view" else (37, 122, 103, 168),
                         inner_frame=True, balloon_center=center, balloon_labels=("1",))
        else:
            path.write_bytes(b"rebuilt drawing")
        return 0

    properties = SimpleNamespace(GetNames=lambda: ())
    document = SimpleNamespace(SaveAs3=save, Extension=SimpleNamespace(CustomPropertyManager=lambda _: properties))

    def open_readonly(path, *, readonly):
        assert readonly and path == str(native) and native.read_bytes() == b"rebuilt drawing"
        ex.model = document
        opened.append(path)

    ex.model = document
    monkeypatch.setattr(adapter, "_executor", lambda: ex)
    monkeypatch.setattr(adapter, "_drawing_ops", lambda *args: _finish_drawing_ops(plan, []))
    monkeypatch.setattr(ex, "op_open_document", open_readonly)
    monkeypatch.setattr(ex, "op_close_document", lambda: setattr(ex, "model", None))
    monkeypatch.setattr(ex, "op_fit_gb_signatures", lambda: None)
    monkeypatch.setattr(ex, "op_fit_drawing_weight", lambda **_: None)
    monkeypatch.setattr(ex, "op_readback_annotations", lambda: None)
    monkeypatch.setattr(ex, "drawing_bom_table_layouts", lambda: () if fault == "missing_bom" else (table,))
    monkeypatch.setattr(bom_balloon_repair, "locations",
                        lambda *_args, circular_only: [] if fault == "missing_native_balloon" else [balloon])

    if fault:
        reasons = {"crossing": "crossing BOM tables", "off_sheet": "crossing paper edges",
                   "missing_view": "printed view", "missing_bom": "no visible native BOM",
                   "first_build_crossing": "crossing BOM tables", "balloon_outside": "1 (left -1.5 mm)",
                   "missing_native_balloon": "BOM balloons differ from the plan"}
        with pytest.raises(CadError, match="failed at op export") as failed:
            adapter.build_drawing(plan, tmp_path / "fixture.SLDASM", tmp_path, None)
        assert reasons[fault] in failed.value.native_code
        if fault == "first_build_crossing":
            assert not native.exists() and not output.exists()
        else:
            assert native.read_bytes() == b"original drawing" and output.read_bytes() == b"original pdf"
    else:
        result = adapter.build_drawing(plan, tmp_path / "fixture.SLDASM", tmp_path, None)
        printing = result.extra["drawing_pdf_inspection"]
        assert result.regen["status"] == "ok" and native.read_bytes() == b"rebuilt drawing"
        assert printing["sha256"] == _sha256(output) and [row["view"] for row in printing["printed_views"]] == ["front"]
        assert printing["bom_print_checks"][0]["status"] == "clear"
        assert printing["balloon_frame_print"]["balloons"][0]["clearance_mm"] == 17.5
    assert opened == [str(native)]


def test_sw_measures_the_inner_frame_and_reuses_the_template_probe(sw_svc, tmp_path, monkeypatch):
    from cadmcp.adapters.solidworks import table_layout

    _, adapter = sw_svc
    template = tmp_path / "native.drwdot"
    sheet_format = tmp_path / "binding.slddrt"
    template.write_bytes(b"drawing template")
    sheet_format.write_bytes(b"sheet border")
    adapter.templates = {"drawing_A3": str(template), "sheet_format_A3": str(sheet_format)}
    ex = adapter._executor()
    sheet = SimpleNamespace()
    document = SimpleNamespace(GetCurrentSheet=lambda: sheet)
    probes = []
    lines = [
        (0., 0., 0., .297), (0., 0., .420, 0.), (.420, 0., .420, .297), (0., .297, .420, .297),
        (.025, .005, .025, .292), (0., .005, .415, .005),
        (.415, .005, .415, .292), (.025, .292, .415, .292),
        (.080, .004, .080, .125), (.080, .125, .402, .125),
    ]

    def open_sheet(*args):
        probes.append(args)
        ex.model = document

    def close():
        probes.append("closed")
        ex.model = None

    monkeypatch.setattr(adapter, "_executor", lambda: ex)
    monkeypatch.setattr(ex, "op_new_drawing", open_sheet)
    monkeypatch.setattr(ex, "op_close_document", close)
    monkeypatch.setattr(table_layout, "_sheet_format_lines", lambda executor, native: iter(lines))
    args = ("A3", (420, 297), "first_angle")
    assert adapter.measure_drawing_frame_left(*args) == 25
    assert adapter.measure_drawing_frame_left(*args) == 25
    assert probes == [("A3", str(template), 420, 297, 1., "first_angle"), "closed"]
    del lines[7]  # A vertical table or binding rule alone does not establish the frame.
    sheet_format.write_bytes(b"sheet border changed")
    assert adapter.measure_drawing_frame_left(*args) is None
    assert len(probes) == 4 and ex.model is None


def test_sw_native_readback_reports_loaded_documents_instead_of_saved_reference_names(sw_svc, tmp_path):
    _, ad = sw_svc
    archive = tmp_path / "release"
    archive.mkdir()
    assembly, drawing, expected = (archive / name for name in ("fixture.SLDASM", "fixture.SLDDRW", "plate.SLDPRT"))
    stale = tmp_path / expected.name
    for path in (assembly, drawing, expected, stale):
        path.write_bytes(b"model")

    stale_doc = SimpleNamespace(GetPathName=lambda: str(stale), GetTitle=lambda: stale.name)
    comp = SimpleNamespace(Name2="plate-1", GetModelDoc2=lambda: stale_doc, GetPathName=lambda: str(expected),
                           GetSuppression2=lambda: 2)
    asm = SimpleNamespace(GetTitle=lambda: assembly.name, GetPathName=lambda: str(assembly),
                          GetComponents=lambda top: [comp], GetBox=lambda options: (0, 0, 0, 0.08, 0.05, 0.018))
    def display_dimension(kind, meters, *, visible=1, dangling=False, attached=True, override=False, show_value=True,
                          layer=""):
        annotation = SimpleNamespace(Visible=visible, Layer=layer, IsDangling=lambda: dangling,
                                     GetType=lambda: ad.constants.swDisplayDimension,
                                     GetName=lambda: "D1", GetPosition=lambda: (.120, .150, 0.),
                                     GetAttachedEntities3=lambda: [object()] if attached else [None])
        dimension = SimpleNamespace(FullName="D1@Front", SystemValue=meters)
        return SimpleNamespace(Type2=kind, GetAnnotation=lambda: annotation, GetDimension2=lambda _: dimension,
                               ShowDimensionValue=show_value, GetOverride=lambda: override)

    def note(text, visible, next_=None, *, edge=None, dangling=False, leader_count=0):
        annotation = SimpleNamespace(Visible=visible, Layer="", GetLeaderCount=lambda: leader_count,
                                     IsDangling=lambda: dangling, GetAttachedEntities3=lambda: [edge],
                                     GetAttachedEntityTypes=lambda: [ad.constants.swSelEDGES])
        return SimpleNamespace(GetText=lambda: text, GetAnnotation=lambda: annotation, GetNext=lambda: next_)

    dimensions = [display_dimension(2, 0.012), display_dimension(7, 0.025),
                  display_dimension(11, 0.05, visible=3), display_dimension(2, 0.08, dangling=True),
                  display_dimension(12, 0.06, attached=False), display_dimension(2, 0.018, override=True),
                  display_dimension(2, 0.006, show_value=False), display_dimension(4, 1.57),
                  display_dimension(11, 0.05, layer="HIDDEN")]
    sheet_view = SimpleNamespace(GetName2=lambda: "Sheet1", GetDisplayDimensions=lambda: [], GetFirstNote=lambda: note("图号", 1),
                                 GetTableAnnotations=lambda: (), GetAnnotations=lambda: ())
    round_edge = SimpleNamespace(GetCurve=lambda: SimpleNamespace(IsCircle=lambda: True,
                                                                 CircleParams=(0, 0, 0, 0, 0, 1, 0.0035)))
    straight_edge = SimpleNamespace(GetCurve=lambda: SimpleNamespace(IsCircle=lambda: False))
    callouts = note("2×Φ7 通", 1, note("脱落引线", 1, note("直边引线", 1, edge=straight_edge, leader_count=1),
                                      edge=round_edge, dangling=True, leader_count=1), edge=round_edge, leader_count=1)
    base_view = SimpleNamespace(Name="Front", ReferencedDocument=asm, GetDisplayDimensions=lambda: dimensions,
                                GetName2=lambda: "Front",
                                GetFirstNote=lambda: note("隐藏注释", 3, callouts), GetNextView=lambda: None,
                                GetAnnotations=lambda: [d.GetAnnotation() for d in dimensions], GetTableAnnotations=lambda: ())
    section = SimpleNamespace(Name="Section", ReferencedDocument=None, GetBaseView=lambda: base_view,
                              GetDisplayDimensions=lambda: [], GetFirstNote=lambda: None, GetTableAnnotations=lambda: (),
                              GetAnnotations=lambda: ())
    layer_manager = SimpleNamespace(GetLayer=lambda layer: SimpleNamespace(Visible=layer != "HIDDEN"))
    drw = SimpleNamespace(GetTitle=lambda: drawing.name, GetPathName=lambda: str(drawing), GetSheetNames=lambda: ["Sheet1"],
                          GetViews=lambda: ((sheet_view, base_view, section),), GetLayerManager=lambda: layer_manager,
                          GetCurrentSheet=lambda: SimpleNamespace(GetName=lambda: "Sheet1", GetSize=lambda: (0, .297, .210)),
                          GetFirstView=lambda: base_view,
                          Extension=SimpleNamespace(CustomPropertyManager=lambda _: SimpleNamespace(GetNames=lambda: ())))
    cwd = []

    loaded = {stale_doc.GetTitle(): stale_doc}

    def open_doc(file, kind, options, *_):
        assert options & ad.constants.swOpenDocOptions_ReadOnly
        assert cwd[-1] == str(archive.resolve())
        doc = {str(assembly): asm, str(drawing): drw}[file]
        loaded[assembly.name] = asm
        loaded[doc.GetTitle()] = doc
        return doc, 0, 0

    ad.sw = SimpleNamespace(GetMathUtility=lambda: None, OpenDoc6=open_doc, GetCurrentWorkingDirectory=lambda: str(tmp_path),
                            GetDocuments=lambda: list(loaded.values()), CloseDoc=loaded.pop,
                            GetDocumentDependencies2=lambda path, *_: (assembly.name, str(assembly)) if path == str(drawing) else (),
                            SetCurrentWorkingDirectory=lambda folder: cwd.append(folder) or True)
    report = ad.read_native(assembly)
    assert list(loaded) == [stale_doc.GetTitle()]
    assert report["references"] == [str(stale.resolve())]
    assert report["bbox_mm"] == pytest.approx([80, 50, 18])
    assert report["unresolved_references"] == []
    report = ad.read_native(drawing)
    assert list(loaded) == [stale_doc.GetTitle()]
    assert report["dangling"] == 1
    assert report["dangling_annotations"][0]["id"] == "D1"
    assert report["dangling_annotations"][0]["anchor_on_page"]
    assert report["references"] == [str(assembly.resolve())] and report["view_count"] == 2
    assert [(row["kind"], row["value_mm"], row["associative"], row["nominal"]) for row in report["dimensions"]] == [
        ("linear", 12, True, True), ("ordinate", 25, True, True), ("linear", 80, False, True),
        ("linear", 60, False, True), ("linear", 18, True, False), ("linear", 6, True, False),
    ]
    assert report["note_texts"] == ["图号", "2×Φ7 通", "脱落引线", "直边引线"]
    assert [note["circular_leader_diameters_mm"] for note in report["note_details"]] == [[], [7.0], [], []]
    assert [(note["view"], note["sheet"], note["symbolic_text"]) for note in report["note_details"][:2]] == [
        ("Sheet1", 1, "图号"), ("Front", 1, "2×Φ7 通")]
    assert cwd == [str(archive.resolve()), str(tmp_path)] * 2


def test_sw_published_export_checks_nested_loaded_reference_before_saving(sw_svc, tmp_path, monkeypatch):
    _, adapter = sw_svc
    release = tmp_path / "release"
    release.mkdir()
    root, child, expected = (release / name for name in ("fixture.SLDASM", "unit.SLDASM", "plate.SLDPRT"))
    other = tmp_path / expected.name
    for path in (root, child, expected, other):
        path.write_text(path.name)
    session = {other: SimpleNamespace()}
    calls = []
    children = {root: [child], child: [other]}

    def enter(ex, path, *, readonly, resolve_lightweight):
        assert readonly and resolve_lightweight
        ex.saved_path = Path(path)
        session[ex.saved_path] = SimpleNamespace()

    def refs(ex, *, active_only):
        assert active_only
        return children.get(ex.saved_path, []), []

    def unload(paths):
        calls.append(("unload", paths))
        for path in paths:
            session.pop(path, None)

    def export(path, fmt, out):
        calls.append(("export", path, fmt))
        out.write_bytes(b"ISO-10303-21;\nDATA;\n")
        return out

    from cadmcp.adapters.solidworks.executor import SwExecutor
    adapter.sw = SimpleNamespace(GetMathUtility=lambda: None, GetCurrentWorkingDirectory=lambda: str(tmp_path),
                                 SetCurrentWorkingDirectory=lambda folder: calls.append(("cwd", folder)) or True)
    monkeypatch.setattr(SwExecutor, "op_open_document", enter)
    monkeypatch.setattr(SwExecutor, "native_references", refs)
    monkeypatch.setattr(adapter, "_open_documents", lambda: session.copy())
    monkeypatch.setattr(adapter, "unload_generated", unload)
    monkeypatch.setattr(adapter, "export", export)
    graph = {root: {child}, child: {expected}}
    out = tmp_path / "fixture.step"
    with pytest.raises(CadError, match="published references") as failure:
        adapter.export_published(root, "step", out, release, graph)
    assert repr(str(other)) in failure.value.hint and not out.exists()
    assert calls[-2:] == [("unload", [root, child]), ("cwd", str(tmp_path))]
    assert set(session) == {other}

    session[expected] = SimpleNamespace()
    with pytest.raises(CadError, match="published files already loaded"):
        adapter.export_published(root, "step", out, release, graph)
    assert set(session) == {other, expected} and not out.exists()
    session.pop(expected)
    children[child] = [expected]
    assert adapter.export_published(root, "step", out, release, graph) == out
    assert ("export", root, "step") in calls and set(session) == {other}


def test_sw_bom_print_cells_keep_native_indices_when_rows_and_columns_are_hidden():
    from cadmcp.adapters.solidworks.table_layout import bom_print_cells

    rows = (("4", "Hidden", "CF-02", "2"), ("3", "Hidden", "CF-01", "1"), ("序号", "备注", "图号", "数量"))
    heights = (.010, .010, .008)
    widths = (.012, .045, .042, .014)
    table = SimpleNamespace(TotalRowCount=3, TotalColumnCount=4, GetHeaderStyle=lambda: 2, GetHeaderCount=lambda: 1,
                            RowHidden=lambda i: i == 1, ColumnHidden=lambda i: i == 1,
                            GetRowHeight=lambda i: heights[i], GetColumnWidth=lambda i: widths[i],
                            GetSplitInformation=lambda *_: (0, 0, 0, 0, 0),
                            DisplayedText2=lambda row, col, hidden: rows[row][col])
    cells = bom_print_cells(table, [50, 40, 118, 58])
    assert [(row["row"], row["column"], row["field"], row["item"]) for row in cells] == [
        (1, 1, "item", "4"), (1, 3, "part_no", "4"), (1, 4, "qty", "4"),
        (3, 1, "item", None), (3, 3, "part_no", None), (3, 4, "qty", None),
    ]
    assert cells[2]["expected"] == "2" and cells[2]["bounds_mm"] == pytest.approx([104, 48, 118, 58])
    table.GetSplitInformation = lambda *_: (1, 0, 2, 0, 1)
    with pytest.raises(OpFailed, match="split table"):
        bom_print_cells(table, [50, 40, 118, 58])


@pytest.mark.parametrize("when", ["before", "during", "suppressed", "another_view", "sheet_order"])
def test_sw_working_pdf_verifies_configured_assembly_references(sw_svc, tmp_path, monkeypatch, when):
    _, adapter = sw_svc
    work = tmp_path / "work"
    drawing, assembly, plate = (work / name for name in ("fixture.SLDDRW", "unit.SLDASM", "plate.SLDPRT"))
    other = tmp_path / "library" / plate.name
    _write_native_references(drawing, assembly)
    _write_native_references(assembly, plate)
    _write_native_references(plate)
    _write_native_references(other)
    expected = {drawing: {assembly}, assembly: {plate}}
    active = [other if when == "before" else plate]
    resident = {other: SimpleNamespace(GetPathName=lambda: str(other))}
    calls = []

    def children(config):
        inactive = config == "parked"
        path, = active
        resident.setdefault(path, SimpleNamespace(GetPathName=lambda: str(path)))
        return (SimpleNamespace(Name2="plate-1", GetSuppression2=lambda: 0 if inactive else 2,
                                GetModelDoc2=lambda: resident[path], GetPathName=lambda: str(path)),)

    model = SimpleNamespace(GetPathName=lambda: str(assembly),
                            GetConfigurationByName=lambda name: SimpleNamespace(
                                GetRootComponent3=lambda _resolve: SimpleNamespace(GetChildren=lambda: children(name))))
    configs = (("parked", "working") if when in {"another_view", "sheet_order"}
               else ("parked",) if when == "suppressed" else ("working",))
    annotation = SimpleNamespace(Visible=1, Layer="", GetPosition=lambda: (.045, .117, 0.), GetName=lambda: "Note24")
    balloon = SimpleNamespace(IsBomBalloon=lambda: True, IsStackedBalloon=lambda: False,
                              GetBalloonStyle=lambda: adapter.constants.swBS_Circular,
                              GetText=lambda: "4", GetNext=lambda: None, GetAnnotation=lambda: annotation)
    views = [SimpleNamespace(Name=name, ReferencedConfiguration=name, ReferencedDocument=model, GetTableAnnotations=lambda: (),
                             GetFirstNote=lambda: balloon) for name in configs]
    marker = SimpleNamespace(Visible=1, Layer="", GetPosition=lambda: (0.16, 0.135, 0.))
    table = SimpleNamespace(Type=2, GetAnnotation=lambda: marker, TotalColumnCount=1, TotalRowCount=1,
                            ColumnHidden=lambda _: False, RowHidden=lambda _: False,
                            GetColumnWidth=lambda _: 0.125, GetRowHeight=lambda _: 0.095,
                            AnchorType=adapter.constants.swBOMConfigurationAnchor_TopLeft)
    sheet = SimpleNamespace(Name="Sheet1", GetName2=lambda: "Sheet1", GetTableAnnotations=lambda: (table,))
    sheet2 = SimpleNamespace(Name="Sheet2", GetName2=lambda: "Sheet2", GetTableAnnotations=lambda: ())

    def open_document(ex, path, *, readonly, resolve_lightweight):
        assert readonly and resolve_lightweight
        ex.saved_path = Path(path)
        ex.model = resident.setdefault(ex.saved_path, SimpleNamespace(GetPathName=lambda: path))
        if ex.saved_path == drawing:
            resident[assembly] = model
            if when == "sheet_order":
                ex.model.GetViews = lambda: [(sheet2, views[1]), (sheet, views[0])]
                ex.model.GetSheetNames = lambda: ["Sheet1", "Sheet2"]
            else:
                ex.model.GetViews = lambda: [(sheet, *views)]
                ex.model.GetSheetNames = lambda: ["Sheet1"]

    def export(path, fmt, out):
        assert path in resident and assembly in resident and plate in resident and fmt == "pdf"
        calls.append(path)
        out.write_bytes(drawing_pdf_bytes())
        if when == "during":
            active[:] = [other]
        return out

    adapter.sw = _reference_com(lambda _owner: True)
    adapter.constants.swComponentSuppressed = 0
    adapter.sw.GetMathUtility = lambda: None
    adapter.sw.GetCurrentWorkingDirectory = lambda: str(tmp_path)
    adapter.sw.SetCurrentWorkingDirectory = lambda _cwd: True
    monkeypatch.setattr(SwExecutor, "op_open_document", open_document)
    monkeypatch.setattr(SwExecutor, "native_references", lambda ex, *, sheets: ([assembly], []))
    monkeypatch.setattr(adapter, "_open_documents", lambda: resident.copy())
    monkeypatch.setattr(adapter, "unload_generated", lambda paths: [resident.pop(path) for path in paths])
    monkeypatch.setattr(adapter, "export", export)
    output = tmp_path / "staged.pdf"
    if when in {"suppressed", "another_view", "sheet_order"}:
        exported, graph = adapter.export_working_pdf(drawing, output, (plate,), expected)
        assert exported == output and set(resident) == {other}
        evidence, = graph.bom_table_layouts
        assert evidence["page"] == 1 and evidence["bounds_mm"] == pytest.approx([160, 40, 285, 135])
        assert graph.circular_bom_balloons[0] == {"page": 1, "sheet": "Sheet1", "view": "parked", "name": "Note24",
                                                  "item": "4", "position_mm": [45., 117.]}
        if when == "sheet_order":
            assert [(row["page"], row["sheet"]) for row in graph.circular_bom_balloons] == [(1, "Sheet1"), (2, "Sheet2")]
        if when == "suppressed":
            assert graph.loaded == {drawing: {assembly}, assembly: set()} and graph.suppressed == {assembly: {plate}}
        else:
            assert graph.loaded == expected and not graph.suppressed
        return
    with pytest.raises(CadError, match="working assembly PDF references") as rejected:
        adapter.export_working_pdf(drawing, output, (plate,), expected)
    assert str(other) in rejected.value.hint
    assert set(resident) == {other}
    assert calls == ([drawing] if when == "during" else [])
    assert output.exists() == (when == "during")


def test_print_note_snapshot_reads_each_sheet_once_and_never_reuses_after_error():
    from cadmcp.adapters.solidworks.executor import print_note_snapshot, view_notes

    ex = object.__new__(SwExecutor)
    ex._qi = lambda item, _: item
    calls = []
    def sheet(name):
        return SimpleNamespace(GetNotes=lambda: calls.append(name) or [len(calls)],
                               GetNoteCount=lambda: 1, GetFirstNote=lambda: pytest.fail("walked note chain"))

    a, b = sheet("A"), sheet("B")
    ex.model = SimpleNamespace(GetViews=lambda: [(a,), (b,)])
    with pytest.raises(RuntimeError):
        with print_note_snapshot(ex):
            assert list(view_notes(ex, a)) == list(view_notes(ex, a)) == [1]
            assert list(view_notes(ex, b)) == [2]
            raise RuntimeError("abort")
    assert ex._print_sheets is ex._print_groups is None
    assert list(view_notes(ex, a)) == [3]
    assert calls == ["A", "B", "A"]


@pytest.mark.parametrize("batch", [None, (), (None,), ("partial",)])
def test_incomplete_note_array_uses_native_chain(batch):
    from cadmcp.adapters.solidworks.executor import view_notes

    ex = SimpleNamespace(_qi=lambda item, _: item)
    last = SimpleNamespace(GetNext=lambda: None)
    first = SimpleNamespace(GetNext=lambda: last)
    view = SimpleNamespace(GetNotes=lambda: batch, GetNoteCount=lambda: 2, GetFirstNote=lambda: first)
    assert list(view_notes(ex, view)) == [first, last]


def test_sw_revision_rejects_wrong_loaded_subassembly_leaf(sw_svc, tmp_path, monkeypatch):
    _, adapter = sw_svc
    staged = tmp_path / "stage"
    drawing, assembly, part = (staged / name for name in ("drawing.SLDDRW", "assembly.SLDASM", "plate.SLDPRT"))
    wrong = tmp_path / "draft" / part.name
    _write_native_references(wrong)
    _write_native_references(part)
    _write_native_references(assembly, part)
    _write_native_references(drawing, assembly)
    loaded = {wrong}
    active = {drawing: [assembly], assembly: [wrong]}
    calls = []
    adapter.sw = _reference_com(lambda _owner: True)
    adapter.sw.GetCurrentWorkingDirectory = lambda: str(tmp_path)
    adapter.sw.SetCurrentWorkingDirectory = lambda cwd: calls.append(cwd) or True
    adapter.sw.ActivateDoc3 = lambda *args: SimpleNamespace(GetPathName=lambda: str(drawing))
    monkeypatch.setattr(adapter, "_open_documents", lambda: dict.fromkeys(loaded))
    monkeypatch.setattr(adapter, "unload_generated", lambda paths: loaded.difference_update(paths))

    class Executor:
        def op_open_document(self, path, *, readonly, resolve_lightweight):
            assert resolve_lightweight
            self.path = Path(path)
            self.model = SimpleNamespace(GetTitle=lambda: self.path.name)
            loaded.add(self.path)

        def native_references(self, *, active_only):
            assert active_only
            return active[self.path], []

    monkeypatch.setattr(adapter, "_executor", Executor)
    with pytest.raises(CadError, match="published references") as error:
        with adapter._release_drawing(drawing, {assembly}, readonly=False):
            pytest.fail("drawing was made writable with a wrong nested reference")
    assert repr(str(wrong)) in error.value.hint and loaded == {wrong}
    assert calls == [str(staged), str(tmp_path)]

    active[assembly] = [part]
    with adapter._release_drawing(drawing, {assembly}, readonly=False) as executor:
        assert executor.model.GetPathName() == str(drawing)
    assert executor.model is None
    assert loaded == {wrong}


@pytest.mark.parametrize("state", [0, 1, 2, 3, 4])
def test_sw_component_inspection_keeps_lightweight_distinct_from_suppressed(state):
    executor = SwExecutor.__new__(SwExecutor)
    executor.c = SimpleNamespace(swComponentSuppressed=0)
    component = SimpleNamespace(Name2="Frame-1", ReferencedConfiguration="A",
                                GetPathName=lambda: "Frame.SLDASM", GetSuppression2=lambda: state,
                                IsSuppressed=lambda: state in (0, 1, 4))
    item = executor._inspect_component(component)
    assert item["suppression_state"] == state
    assert item["suppressed"] is (state == 0)
    assert item["configuration"] == "A"


def test_sw_component_id_mismatch_is_not_a_verified_reference(tmp_path):
    executor = SwExecutor.__new__(SwExecutor)
    executor.c = SimpleNamespace(swComponentSuppressed=0)
    executor.saved_path, executor.sw = tmp_path / "Assembly.SLDASM", SimpleNamespace()
    component = SimpleNamespace(Name2="Mismatch-1", GetSuppression2=lambda: 5)
    executor.model = SimpleNamespace(GetLightWeightComponentCount=lambda: 0, GetComponents=lambda top: [component])
    assert executor.native_references(active_only=True) == ([], ["Mismatch-1"])
    with pytest.raises(OpFailed, match="Mismatch-1"):
        executor._inspect_component(component)


@pytest.mark.parametrize("isolated, status, success", [(True, 2, True), (False, 2, False), (True, 3, False)])
def test_sw_hidden_resolution_refreshes_levels_only_in_isolated_assembly(tmp_path, isolated, status, success):
    executor = SwExecutor.__new__(SwExecutor)
    executor.isolated_readonly_assembly = isolated
    executor.saved_path = tmp_path / "A.SLDASM"
    executor.c = SimpleNamespace(swDontRebuildActiveDoc=0)
    states = {"Base": 1, "Base/Pin": 4, "Base/Other": 0, "Base/Already": 2, "Twin": 1, "Broken": 5}
    calls = []

    def item(name):
        def load(state):
            assert state == 2
            calls.append(name)
            states[name] = state
            if name == "Base":
                states["Twin"] = state
            return 2

        return SimpleNamespace(Name2=name, GetSuppression2=lambda: states[name], SetSuppression2=load)

    doc = SimpleNamespace(GetTitle=lambda: "A", GetPathName=lambda: str(executor.saved_path),
                          ResolveAllLightWeightComponents=lambda warn: status,
                          GetComponents=lambda top: [item(name) for name in states],
                          GetLightWeightComponentCount=lambda: sum(value in (1, 4) for value in states.values()))
    executor.model = doc
    executor.sw = SimpleNamespace(ActivateDoc3=lambda *_: (doc, 0))
    assert executor.resolve_lightweight_assembly() == (doc, 0 if success else status)
    assert calls == (["Base", "Base/Pin"] if success else [])


def test_sw_lightweight_resolution_stops_when_component_does_not_change():
    executor = SwExecutor.__new__(SwExecutor)
    executor.sw = SimpleNamespace()
    executor.c = SimpleNamespace()
    attempted = []
    item = SimpleNamespace(Name2="P", GetSuppression2=lambda: 1, SetSuppression2=lambda state: attempted.append(state) or 2)
    assembly = SimpleNamespace(GetLightWeightComponentCount=lambda: 1, GetComponents=lambda top: [item])
    assert not executor._resolve_lightweight_levels(assembly)
    assert attempted == [2]


@pytest.mark.parametrize("survey", [False, True])
def test_sw_reference_check_keeps_lightweight_components_in_scope(tmp_path, monkeypatch, sw_svc, survey):
    from contextlib import nullcontext

    from cadmcp.adapters.solidworks.executor import SwExecutor

    assembly, child = (tmp_path / name for name in ("fixture.SLDASM", "bracket.SLDPRT"))
    child.touch()
    resolved = []
    lightweight = SimpleNamespace(Name2="active bracket", GetSuppression2=lambda: 1,
                                  GetModelDoc2=lambda: SimpleNamespace(GetPathName=lambda: str(child)) if resolved else None)
    duplicate = SimpleNamespace(Name2="active bracket 2", GetSuppression2=lambda: 1,
                                GetModelDoc2=lightweight.GetModelDoc2)
    absent = tmp_path / "absent.SLDPRT"
    missing = [SimpleNamespace(Name2=name, GetSuppression2=lambda: 1, GetPathName=lambda: str(child),
                               GetModelDoc2=lambda: SimpleNamespace(GetPathName=lambda: str(absent)))
               for name in ("missing A", "missing B")]
    alternate = tmp_path / "alternate.SLDPRT"
    alternate.touch()
    suppressed = SimpleNamespace(Name2="suppressed alternate", GetSuppression2=lambda: 0,
                                 GetPathName=lambda: str(alternate), GetModelDoc2=lambda: None)
    model = SimpleNamespace(GetTitle=lambda: assembly.name, GetPathName=lambda: str(assembly),
                            GetLightWeightComponentCount=lambda: 1,
                            ResolveAllLightWeightComponents=lambda warn: resolved.append(warn),
                            GetComponents=lambda top: (lightweight, duplicate, *missing, suppressed),
                            GetBox=lambda mode: (0, 0, 0, 0.1, 0.2, 0.3))
    executor = SwExecutor.__new__(SwExecutor)
    executor.c = SimpleNamespace(swComponentSuppressed=0, swDontRebuildActiveDoc=0)
    executor.saved_path, executor.model = assembly, model
    executor.sw = SimpleNamespace(ActivateDoc3=lambda *_: (model, 0))
    probes = []
    original_is_file = Path.is_file

    def is_file(path):
        probes.append(path)
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_file", is_file)
    if survey:
        _, adapter = sw_svc
        executor.readback = {"inspect": [{"kind": "assembly", "components": [{"instance": "suppressed alternate", "suppressed": True}]}]}

        def inspect_resolved_assembly():
            assert resolved == [False]

        executor.op_inspect = inspect_resolved_assembly
        monkeypatch.setattr(adapter, "_recycle_if_needed", lambda: None)
        monkeypatch.setattr(adapter, "_close_opened_documents", nullcontext)
        monkeypatch.setattr(adapter, "_native_document", lambda path, **options: nullcontext(executor))
        _, native, _, errors = adapter.learn_survey(assembly)
        assert not errors
        assert native["reference_scope"] == "active_occurrences"
        assert native["references"] == [str(child)] and native["unresolved_references"] == ["missing A", "missing B"]
    else:
        assert executor.native_references(active_only=True) == ([child], ["missing A", "missing B"])
    assert probes == [child, absent]
    assert resolved == [False]
    assert executor.native_references() == ([child, alternate], ["missing A", "missing B"])


def test_sw_edit_does_not_report_a_failed_com_save_as_persisted(sw_svc, tmp_path, monkeypatch):
    from cadmcp.edit import parse_edits

    _, adapter = sw_svc
    path = tmp_path / "plate.SLDPRT"
    path.write_bytes(b"original native bytes")
    invoke = FakeMethod.__call__
    properties = {}

    def call(self, *args):
        if self._name == "Add3":
            properties[args[0]] = args[2]
            return 0
        if self._name == "GetNames":
            return list(properties)
        if self._name == "Get6":
            return 0, properties[args[0]], properties[args[0]], True, False
        if self._name == "Save3":
            return False, 4, 0
        return invoke(self, *args)

    monkeypatch.setattr(FakeMethod, "__call__", call)
    result = adapter.apply_edits(path, parse_edits([{"op": "set_property", "name": "Description", "value": "updated"}]))
    assert result["regen"]["status"] == "errors"
    assert "Save3 failed" in result["regen"]["errors"][0] and "errors=4" in result["regen"]["errors"][0]
    assert "native_file" not in result and path.read_bytes() == b"original native bytes"


def test_sw_executor_slots_inner_face(sw_svc, tmp_path):
    svc, ad = sw_svc
    svc.change_begin("LB")
    svc.build(PartSpec.model_validate(L_BRACKET))
    svc.build(DrawingSpec.model_validate({"model": "LB", "title_block": {"designer": "AI"}}))
    names = [c[0] for c in ad.sw.calls]
    assert names.count("CreateSketchSlot") == 2


def test_missing_library_gets_placeholder(sw_svc, monkeypatch):
    svc, ad = sw_svc
    _stub_assembly_print(monkeypatch)
    _station_tap_edges(monkeypatch)
    build_station(svc)
    asm = svc.get_model("CS01-000_CylStation")
    a002 = [f for f in asm["findings"] if f["rule"] == "A002"]
    assert {f["target"] for f in a002} >= {"PRF-4040-L250", "CYL-SC32x50"}


def test_sw_executor_shaft(sw_svc):
    svc, ad = sw_svc
    svc.change_begin("SH")
    svc.build(PartSpec.model_validate(SHAFT))
    svc.build(DrawingSpec.model_validate({"model": "SH1", "title_block": {"designer": "AI"}}))
    names = [c[0] for c in ad.sw.calls]
    assert names.count("FeatureRevolve2") == 2           # 轴体 + 挡圈槽
    cuts = [c[1] for c in ad.sw.calls if c[0] == "FeatureCut4"]
    assert len(cuts) == 2 and cuts[0][24] == pytest.approx((10 - 3.5) / 1000)  # 起始偏移 d/2-t1（m）


@pytest.mark.parametrize(("revision", "units", "display_value"), [(32, 0, "0.05"), (33, 3, "0.00196850393701"), (29, 0, "0.05")])
def test_sw_executor_precision(sw_svc, monkeypatch, revision, units, display_value):
    from xml.etree.ElementTree import fromstring

    svc, ad = sw_svc
    object.__setattr__(ad.sw, "RevisionNumber", lambda: f"{revision}.0")
    original = SwExecutor.op_new_drawing

    def setup(ex, **options):
        result = original(ex, **options)
        object.__setattr__(ex.model, "GetUnits", lambda: (units,))
        return result

    monkeypatch.setattr(SwExecutor, "op_new_drawing", setup)
    svc.change_begin("PP")
    svc.build(PartSpec.model_validate(PLATE_PRECISION))
    drawing = svc.build(DrawingSpec.model_validate({"model": "PP", "title_block": {"designer": "AI"}}))
    notes = [c[1][0] for c in ad.sw.calls if c[0] == "InsertNote"]
    assert not any("其余" in n or "Φ0.05 A B" in n for n in notes)
    names = [c[0] for c in ad.sw.calls]
    assert names.count("InsertDatumTag2") == 2 and ("SetLabel", ("A",)) in ad.sw.calls
    if revision >= 31:
        frames = [fromstring(args[0]) for method, args in ad.sw.calls if method == "SetSymbolXml"]
        assert {frame.findtext("ToleranceSymbol") for frame in frames} == {"IGTOL-FLAT", "IGTOL-PARA", "IGTOL-POSI"}
        position = next(frame for frame in frames if frame.findtext("ToleranceSymbol") == "IGTOL-POSI")
        assert position.findtext("ToleranceRangeInfo/PrimaryToleranceValue") == display_value
        assert position.findtext("ToleranceRangeInfo/PrimaryRangeSymbol") == "phi"
        assert [node.text for node in position.findall("DatumCompartment/DatumDetail/DatumLetter")] == ["A", "B"]
        assert "SetFrameValues2" not in names and "SetFrameSymbols2" not in names
    else:
        assert ("SetFrameValues2", (1, display_value, "", "A", "B", "")) in ad.sw.calls
        assert ("SetFrameSymbols2", (1, "<IGTOL-POSI>", True, "", False, "", "", "", "")) in ad.sw.calls
        assert "SetSymbolXml" not in names
    assert not any(f["rule"] in {"D019", "D024"} for f in drawing["rules"]["findings"])
    symbols = [args for method, args in ad.sw.calls if method == "InsertSurfaceFinishSymbol3"]
    [general] = [args for args in symbols if args[0] == 0]
    assert general[11] == "3.2" and any(args[11].startswith("Ra ") for args in symbols)
    assert ("SetSurfaceFinishText", (1, "其余")) in ad.sw.calls


def test_sw_2022_gdt_falls_back_when_native_frame_writer_is_unavailable(sw_svc):
    svc, ad = sw_svc

    class NoGcs(FakeConstants):
        def __getattr__(self, name):
            if name.startswith(("swGcs", "swSF")):
                raise AttributeError(name)
            return super().__getattr__(name)

    ad.constants = NoGcs()
    object.__setattr__(ad.sw, "RevisionNumber", lambda: "30.0")
    svc.change_begin("PP")
    svc.build(PartSpec.model_validate(PLATE_PRECISION))
    d = svc.build(DrawingSpec.model_validate({"model": "PP", "title_block": {"designer": "AI"}}))
    notes = [c[1][0] for c in ad.sw.calls if c[0] == "InsertNote"]
    assert any("Φ0.05 A B" in n for n in notes)                                     # 退回注释
    assert "InsertGtol" not in [c[0] for c in ad.sw.calls]
    assert any(f["rule"] == "D019" for f in d["rules"]["findings"])


def test_sw_gtol_readback_mismatch_clears_the_invalid_frame_and_blocks_release(sw_svc, monkeypatch):
    from fake_sw import _DrawingGtol

    get_xml = _DrawingGtol.GetSymbolXml

    def readback(frame):
        xml = get_xml(frame)
        return xml.replace("<DatumLetter>B</DatumLetter>", "<DatumLetter>C</DatumLetter>")

    monkeypatch.setattr(_DrawingGtol, "GetSymbolXml", readback)
    svc, ad = sw_svc
    svc.change_begin("PP")
    svc.build(PartSpec.model_validate(PLATE_PRECISION))
    result = svc.build(DrawingSpec(model="PP"))
    assert ("DeleteSelection2", (0,)) in ad.sw.calls
    assert any(f["rule"] == "D024" and "native tolerance frame does not match" in f["message"] for f in result["rules"]["findings"])
    sign_release(svc)
    with pytest.raises(CadError, match="checks did not pass|release gates failed|drawings_no_error"):
        svc.commit("A")


@pytest.mark.parametrize("count", [1, 2])
def test_sw_gtol_wrong_or_duplicate_attachment_blocks_release(sw_svc, monkeypatch, count):
    from fake_sw import _DrawingGtol

    wrong = object()
    original = _DrawingGtol.GetAnnotation

    def annotation(frame):
        result = original(frame)
        if result.GetAttachedEntities3():
            result.GetAttachedEntities3 = lambda: [wrong] * count
        return result

    monkeypatch.setattr(_DrawingGtol, "GetAnnotation", annotation)
    monkeypatch.setattr(SwExecutor, "_annotation_target_id",
                        lambda self, view, entity, *args: "wrong" if entity is wrong else "selected")
    monkeypatch.setattr(SwExecutor, "_same_annotation_target", lambda self, a, b: a == b)
    svc, adapter = sw_svc
    svc.change_begin("PP")
    svc.build(PartSpec.model_validate(PLATE_PRECISION))
    result = svc.build(DrawingSpec(model="PP"))
    assert ("DeleteSelection2", (0,)) in adapter.sw.calls
    reason = "未关联到所选实体边" if count == 1 else "引线关联与计划不符"
    assert any(f["rule"] == "D024" and reason in f["message"] for f in result["rules"]["findings"])
    sign_release(svc)
    with pytest.raises(CadError, match="checks did not pass|release gates failed|drawings_no_error"):
        svc.commit("A")


@pytest.mark.parametrize("drift", [False, True])
def test_sw_datum_style_is_local_and_checked(sw_svc, monkeypatch, drift):
    from fake_sw import _DrawingDatum

    calls = []

    def set_style(tag, document, style):
        calls.append((document, style))
        tag.style = style
        return True

    monkeypatch.setattr(_DrawingDatum, "SetDisplayStyle", set_style, raising=False)
    monkeypatch.setattr(_DrawingDatum, "GetUseDocDisplayStyle", lambda tag: False, raising=False)
    monkeypatch.setattr(_DrawingDatum, "GetDisplayStyle", lambda tag: tag.style + int(drift), raising=False)
    svc, adapter = sw_svc
    svc.change_begin("PP")
    svc.build(PartSpec.model_validate(PLATE_PRECISION))
    result = svc.build(DrawingSpec(model="PP", datum_style="square_filled"))
    assert calls == [(False, adapter.constants.swDatumDisplayType_Square)] * 2
    issues = [f for f in result["rules"]["findings"] if f["rule"] == "D024"]
    assert len(issues) == (2 if drift else 0)
    if drift:
        assert all("方框实心三角基准回读不符" in f["message"] for f in issues)
        assert ("DeleteSelection2", (0,)) in adapter.sw.calls


def test_sw_datum_readback_mismatch_clears_the_tag_and_blocks_release(sw_svc, monkeypatch):
    from fake_sw import _DrawingDatum

    get_label = _DrawingDatum.GetLabel
    monkeypatch.setattr(_DrawingDatum, "GetLabel", lambda tag: "F" if get_label(tag) == "B" else get_label(tag))
    svc, adapter = sw_svc
    svc.change_begin("PP")
    svc.build(PartSpec.model_validate(PLATE_PRECISION))
    result = svc.build(DrawingSpec(model="PP"))
    assert ("DeleteSelection2", (0,)) in adapter.sw.calls
    assert any(f["rule"] == "D024" and f["native_operation"]["ref"] == "datum:B" for f in result["rules"]["findings"])
    sign_release(svc)
    with pytest.raises(CadError, match="checks did not pass|release gates failed|drawings_no_error"):
        svc.commit("A")


def test_sw_surface_finish_readback_mismatch_clears_the_symbol_and_blocks_release(sw_svc, monkeypatch):
    from fake_sw import _DrawingSurfaceFinish

    get_text = _DrawingSurfaceFinish.GetText
    monkeypatch.setattr(_DrawingSurfaceFinish, "GetText", lambda symbol, field: "Ra 99.0" if get_text(symbol, field) else "")
    svc, adapter = sw_svc
    svc.change_begin("PP")
    svc.build(PartSpec.model_validate(PLATE_PRECISION))
    result = svc.build(DrawingSpec(model="PP"))
    assert ("DeleteSelection2", (0,)) in adapter.sw.calls
    assert any(f["rule"] == "D024" and f["native_operation"]["op"] == "surface_finish" for f in result["rules"]["findings"])
    sign_release(svc)
    with pytest.raises(CadError, match="checks did not pass|release gates failed|drawings_no_error"):
        svc.commit("A")


@pytest.mark.parametrize("prior", [True, False])
def test_sw_plain_drawing_restores_pair_after_bad_print(sw_svc, tmp_path, monkeypatch, prior):
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir.resolve import resolve_part
    from test_core import plate

    _, adapter = sw_svc
    model = resolve_part(plate())
    plan = plan_part_drawing(DrawingSpec(model="P", sheet="A3",
                                         views=[{"type": "front"}, {"type": "top"}]), model)
    plan.name = "PlainSheet"
    native, pdf = tmp_path / "PlainSheet.SLDDRW", tmp_path / "PlainSheet.pdf"
    if prior:
        native.write_bytes(b"old drawing")
        pdf.write_bytes(b"old print")
    monkeypatch.setattr("fake_pdf.part_pdf_views",
                        lambda sheet, views, notes, designer: drawing_pdf_views(sheet, views, omit="top"))
    with pytest.raises(CadError, match="failed at op export"):
        adapter.build_drawing(plan, tmp_path / "P.SLDPRT", tmp_path, model)
    log = json.loads((tmp_path / "PlainSheet.oplog.json").read_bytes())
    assert log[-2]["op"] == "save_as" and log[-2]["ok"] and "top" in log[-1]["error"]
    reopens = [args for operation, args in adapter.sw.calls if operation == "OpenDoc6" and args[0] == str(native)]
    assert len(reopens) == 1 and reopens[0][2] & adapter.constants.swOpenDocOptions_ReadOnly
    if prior:
        assert native.read_bytes() == b"old drawing" and pdf.read_bytes() == b"old print"
    else:
        assert not native.exists() and not pdf.exists()


def test_sw_executor_weldment(sw_svc):
    import sys
    sys.path.insert(0, "examples")
    from weld_base import weld_base
    svc, ad = sw_svc
    svc.change_begin("WB")
    r = svc.build(PartSpec.model_validate(weld_base()))
    assert r["regen"]["status"] != "errors", r["regen"]  # 装饰螺纹等非关键项为警告
    svc.build(DrawingSpec.model_validate({"model": "WB1", "title_block": {"designer": "AI"}}))
    names = [c[0] for c in ad.sw.calls]
    ext = [c[1] for c in ad.sw.calls if c[0] == "FeatureExtrusion3"]
    assert names.count("InsertWeldmentFeature") == 1
    assert len(ext) == 4 + 8 + 5 and all(a[17] is False for a in ext)  # 每个实体独立（Merge=False）
    post = ext[0]  # P1：立柱从 z=10 起拉伸 480
    assert post[21] == pytest.approx(0.010) and post[5] == pytest.approx(0.480)
    cuts = [c[1] for c in ad.sw.calls if c[0] == "FeatureCut4"]
    assert cuts and all(a[3] == FakeConstants().swEndCondBlind for a in cuts)  # 板孔不打穿到杆件
    assert names.count("InsertWeldSymbol3") == 2                       # 两组焊缝：周围焊 + 双面焊
    texts = [c[1] for c in ad.sw.calls if c[0] == "SetText"]
    assert [a[:3] for a in texts].count((True, "3", "<WELD-FILLET>")) == 2
    assert (False, "3", "<WELD-FILLET>", "4处", "", 0) in texts             # 双面焊另一侧
    assert ("SetPeripheral", (True,)) in ad.sw.calls and ("SetProcess", (True, "135")) in ad.sw.calls
    assert names.count("InsertWeldmentTable") == 1


@pytest.mark.parametrize("fault", [None, "stale_saved_dimension", "wrong_saved_configuration"])
@pytest.mark.usefixtures("signed_commits")
def test_sw_edit_existing(sw_svc, tmp_path, monkeypatch, fault):
    from cadmcp.changeset import _sha256

    svc, ad = sw_svc
    src = tmp_path / "designs"
    src.mkdir()
    original = src / "Old.SLDPRT"
    original.write_text(json.dumps({"meters": .010, "suppressed": False, "properties": {}}), encoding="utf-8")
    svc.policy.read_allow.append(src.resolve())
    svc.change_begin("OLD", sources=[str(original)])
    work = svc._session().work / original.name
    before = work.read_bytes()
    persist = FakeMethod.__call__
    opened = []

    def native(self, *args):
        name = self._name
        if name != "OpenDoc6":
            return persist(self, *args)
        path, _, options, config, *_ = args
        doc = persist(self, *args)
        stored = json.loads(Path(path).read_text())
        configuration = "Other" if config and fault == "wrong_saved_configuration" else "Machined"
        opened.append((options, config))
        dim = SimpleNamespace(FullName="D1@F2", SystemValue=stored["meters"], DrivenState=0)
        dd = SimpleNamespace(Type2=0, GetDimension2=lambda _: dim)
        state = {"suppressed": stored["suppressed"], "properties": stored["properties"].copy()}

        def set_dim(meters, scope, reserved):
            ad.sw.calls.append(("SetSystemValue3", (meters, scope, reserved)))
            dim.SystemValue = meters
            return 0

        def suppress():
            ad.sw.calls.append(("EditSuppress2", ()))
            state["suppressed"] = True
            return True

        def save(*save_args):
            ad.sw.calls.append(("Save3", save_args))
            meters = stored["meters"] if fault == "stale_saved_dimension" else dim.SystemValue
            Path(path).write_text(json.dumps({**state, "meters": meters, "saved": True}), encoding="utf-8")
            return True, 0, 0

        def store_property(key, _type, value, _mode):
            state["properties"][key] = value
            return 0

        dim.SetSystemValue3 = set_dim
        common = {"GetTypeName2": lambda: "RefPlane", "GetParents": lambda: (), "GetErrorCode2": lambda: (0, False),
                  "GetFirstSubFeature": lambda: None, "GetNextDisplayDimension": lambda _: None}
        tail = SimpleNamespace(Name="F3", IsSuppressed=lambda: state["suppressed"], GetNextFeature=lambda: None,
                               GetFirstDisplayDimension=lambda: None, **common)
        head = SimpleNamespace(Name="F2", IsSuppressed=lambda: False, GetNextFeature=lambda: tail,
                               GetFirstDisplayDimension=lambda: dd, **common)
        properties = SimpleNamespace(GetNames=lambda: list(state["properties"]),
                                     Get6=lambda key, _: (0, state["properties"][key], "Finished plate", True, True),
                                     Add3=store_property)
        extension = SimpleNamespace(CustomPropertyManager=lambda _: properties, SelectByID2=lambda *_args: True,
                                    CreateMassProperty=lambda: SimpleNamespace(Mass=0.2))
        for key, value in {"FirstFeature": lambda: head, "GetType": lambda: ad.constants.swDocPART,
                           "Parameter": lambda requested: dim if requested == dim.FullName else None,
                           "EditSuppress2": suppress, "Save3": save, "Extension": extension,
                           "ConfigurationManager": SimpleNamespace(ActiveConfiguration=SimpleNamespace(Name=configuration))}.items():
            object.__setattr__(doc, key, value)
        return doc

    monkeypatch.setattr(FakeMethod, "__call__", native)
    info = svc.inspect_existing("Old.SLDPRT")
    assert {"name": "D1@F2", "value": 10.0, "unit": "mm", "feature": "F2", "driven": False} in info["dimensions"]
    edits = [{"op": "set_dimension", "name": "D1@F2", "value": 12}, {"op": "suppress", "feature": "F3"},
             {"op": "set_property", "name": "Description", "value": '$PRP:"Finish"'}]
    if fault:
        with pytest.raises(CadError, match="Native edit rolled back after save or readback failed") as rejected:
            svc.edit_existing("Old.SLDPRT", edits)
        assert ("expected 12.0, read 10.0" if fault == "stale_saved_dimension" else "expected 'Machined'") in rejected.value.hint
        assert work.read_bytes() == before and original.read_bytes() == before and not svc._session().edits
        return

    r = svc.edit_existing("Old.SLDPRT", edits)
    assert r["applied"], r
    proof = r["saved_edit_verification"]
    assert proof["configuration"] == "Machined" and len(proof["commands"]) == 3
    assert proof["commands"][-1]["actual"] == '$PRP:"Finish"'
    assert r["diff"]["properties"] == [{"name": "Description", "before": None, "after": '$PRP:"Finish"'}]
    assert proof["sha256"] == _sha256(work)
    assert opened[-1][1] == "Machined" and opened[-1][0] & ad.constants.swOpenDocOptions_ReadOnly
    sets = [c[1] for c in ad.sw.calls if c[0] == "SetSystemValue3"]
    assert sets and sets[0][0] == pytest.approx(0.012)
    names = [c[0] for c in ad.sw.calls]
    assert "EditSuppress2" in names and "Save3" in names and "ForceRebuild3" in names

    first_saved = work.read_bytes()
    work.write_bytes(first_saved + b"\n")
    with pytest.raises(CadError, match="differs from its verified native edit"):
        svc.commit("A")
    assert not (svc.policy.release_root / "OLD" / "A").exists()
    work.write_bytes(first_saved)

    second = svc.edit_existing(work.name, [{"op": "set_dimension", "name": "D1@F2", "value": 14}])
    assert second["applied"]
    second_proof = svc._session().verified_native_edits[work.name]
    assert second_proof["sha256"] == _sha256(work)
    [configuration] = second_proof["configurations"]
    assert configuration["configuration"] == "Machined"
    assert {row["name"]: row["actual"] for row in configuration["commands"]} == {
        "D1@F2": 14, "F3": True, "Description": '$PRP:"Finish"',
    }
    svc.rollback(second["rollback_to"])
    assert work.read_bytes() == first_saved
    assert svc._session().verified_native_edits[work.name]["sha256"] == proof["sha256"]
    release = Path(svc.commit("A")["release"])
    manifest = release / "change_report.json"
    original_manifest = manifest.read_bytes()
    report = json.loads(original_manifest)
    assert report["verified_native_edits"][work.name]["sha256"] == report["native_sha256"][work.name] == _sha256(work)
    report["verified_native_edits"][work.name]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(CadError, match="saved native edit evidence differs from the archive"):
        svc.change_begin("OLD", base_revision="A")
    manifest.write_bytes(original_manifest)

    resumed = svc.change_begin("OLD", base_revision="A")
    copy = Path(resumed["workspace"]) / "work" / work.name
    assert svc._session().verified_native_edits[copy.name]["sha256"] == _sha256(copy)
    copy.write_bytes(first_saved + b"\n")
    with pytest.raises(CadError, match="differs from its verified native edit"):
        svc.commit("B")


@pytest.mark.parametrize(("units", "text", "passes", "dangling"), [
    (0, "2×Φ7 通", True, False),
    (0, "2×Φ8 通", False, False),
    (3, "Φ0.275591 通", True, False),
    (None, "Φ8 通", True, False),
    (None, "Φ8 mm 通", False, False),
    (0, "2×Φ7 通", False, True),
])
def test_sw_refresh_checks_circle_leader_before_save_or_pdf(sw_svc, tmp_path, monkeypatch, units, text, passes, dangling):
    from cadmcp.adapters.solidworks.executor import SwExecutor

    _, ad = sw_svc
    drawing = tmp_path / "bracket.SLDDRW"
    drawing.write_bytes(b"original drawing")
    original_open = SwExecutor.op_open_document

    def open_document(executor, path):
        result = original_open(executor, path)
        circle = SimpleNamespace(IsCircle=lambda: True, CircleParams=(0, 0, 0, 0, 0, 1, 0.0035))
        edge = SimpleNamespace(GetCurve=lambda: circle)
        annotation = SimpleNamespace(Visible=1, Layer="", GetLeaderCount=lambda: 1, IsDangling=lambda: dangling,
                                     GetAttachedEntities3=lambda: [edge],
                                     GetAttachedEntityTypes=lambda: [ad.constants.swSelEDGES])
        note = SimpleNamespace(GetText=lambda: text, GetAnnotation=lambda: annotation, GetNext=lambda: None)
        # Put the callout on the second sheet to exercise the all-sheet scan.
        view = SimpleNamespace(GetFirstNote=lambda: note, GetAnnotations=lambda: [annotation])
        object.__setattr__(executor.model, "GetViews", lambda: ((), (view,)))
        object.__setattr__(executor.model, "GetUnits", lambda: (units,) if units is not None else ())
        return result

    monkeypatch.setattr(SwExecutor, "op_open_document", open_document)
    result = ad.refresh(drawing)
    ops = json.loads((tmp_path / "bracket.refresh.oplog.json").read_text(encoding="utf-8"))
    if dangling:
        assert [op["op"] for op in ops] == ["open_document", "rebuild", "count_dangling"]
        assert result["status"] == "errors" and result["dangling"] == 1
        assert "1 dangling annotation" in result["errors"][0]
        assert not result["exports"] and not any(name == "Save3" for name, _ in ad.sw.calls)
        assert drawing.read_bytes() == b"original drawing"
        return
    assert [op["op"] for op in ops][:4] == ["open_document", "rebuild", "count_dangling", "check_through_hole_callouts"]
    assert ops[3]["ok"] == passes
    assert result["dangling"] == 0
    assert bool(result["exports"]) == passes
    assert any(name == "Save3" for name, _ in ad.sw.calls) == passes
    if passes:
        pdf = drawing.with_suffix(".pdf")
        pdf.write_bytes(b"%PDF-1.7\nprevious drawing")
        refresh = ad.refresh(drawing, defer_pdf=True)
        assert refresh["status"] == "ok" and not refresh["exports"]
        assert pdf.read_bytes() == b"%PDF-1.7\nprevious drawing"
    if not passes:
        assert result["status"] == "errors" and "标称直径为 8 mm" in result["errors"][0]
        assert "圆边的直径为 7 mm" in result["errors"][0]
        assert drawing.read_bytes() == b"original drawing"
        assert not drawing.with_suffix(".pdf").exists()


def test_sw_replace_component_op():
    from cadmcp.adapters.solidworks.executor import SwExecutor
    install_fake_win32()
    sw = FakeSw()
    ex = SwExecutor(sw, FakeConstants())
    ex.model = sw.OpenDoc6("Station.SLDASM", 1, 1, "", 0, 0)
    ex.op_replace_component("CYL-1", r"D:\lib\CYL-SC40x50.SLDPRT", False)
    call = next(c for c in sw.calls if c[0] == "ReplaceComponents2")
    assert call[1] == (r"D:\lib\CYL-SC40x50.SLDPRT", "", False, 0, True)  # 重新附加配合


def test_sw_hole_table_and_local_section(sw_svc):
    from test_hole_table import GRID
    from test_section import BAR
    svc, ad = sw_svc
    svc.change_begin("G")
    svc.build(PartSpec.model_validate(GRID))
    # The raster-only stub cannot reproduce a selectable Chinese machining
    # table. Verify it cannot pass as a signed, production-ready print.
    ad.fake_raster_only = True
    grid = svc.build(DrawingSpec.model_validate({"model": GRID["name"], "title_block": {"designer": "AI"}}))
    assert grid["drawing_pdf_inspection"]["hole_table_print"]["status"] == "unmeasured"
    assert any(f["rule"] == "D031" and f["severity"] == "error" for f in grid["rules"]["findings"])
    ad.fake_raster_only = False
    tbl = [c[1] for c in ad.sw.calls if c[0] == "InsertTableAnnotation2"]
    assert len(tbl) == 1 and tbl[0][5:] == (22, 4)                    # 表头 + 21 行，4 列
    notes = [c[1][0] for c in ad.sw.calls if c[0] == "InsertNote"]
    assert "A1" in notes and "X0 Y0" in notes
    assert "孔表" not in notes  # 标题由四列表头承担，避免额外注释压住孔号。
    svc.change_begin("B")
    svc.build(PartSpec.model_validate(BAR))
    d = svc.build(DrawingSpec.model_validate({"model": BAR["name"], "title_block": {"designer": "AI"}}))
    bo = [c[1] for c in ad.sw.calls if c[0] == "CreateBreakOutSection"]
    assert bo and bo[0][0] == pytest.approx(0.020)
    assert not [f for f in d["rules"]["findings"] if f["rule"] == "D016"]


def test_sw_revision_table_and_leader_attach(sw_svc, monkeypatch):
    from cadmcp.adapters.solidworks import revision
    from test_section import BAR
    svc, ad = sw_svc
    svc.change_begin("R")
    svc.build(PartSpec.model_validate(BAR))
    revs = [{"rev": "A", "date": "2026-01-01", "description": "初版", "by": "AI"},
            {"rev": "B", "date": "2026-02-01", "description": "改孔径", "by": "AI"}]

    def write_placed_table(ex, origin, rows, frame_left_mm):
        assert rows == revs
        assert any(name == "InsertNote" for name, _ in ex.sw.calls)
        assert not any(name == "SaveAs3" and args[0].endswith(".SLDDRW") for name, args in ex.sw.calls)
        return len(rows)

    monkeypatch.setattr(revision, "write_placed_table", write_placed_table)
    drawing = svc.build(DrawingSpec.model_validate({"model": BAR["name"], "title_block": {"designer": "AI"}, "revisions": revs}))
    assert drawing["regen"]["status"] == "ok"
    ops = json.loads(Path(drawing["regen"]["oplog"]).read_text(encoding="utf-8"))
    assert next(op["result"] for op in ops if op["op"] == "revision_table") == {"rows": 2, "read": 2}
    calls = ad.sw.calls
    assert not any(c[0] == "InsertNote" and str(c[1][0]).startswith("更改记录") for c in calls)
    # 有 anchor 的引出标注：先选边线（SelectByID2 九个参数）再插入注释
    sel = [c[1] for c in calls if c[0] == "SelectByID2" and c[1][1] == "EDGE"]
    assert sel and all(len(a) == 9 for a in sel)


def test_sw_revision_table_failure_prevents_drawing_save(sw_svc, monkeypatch):
    from cadmcp.adapters.solidworks import revision
    from cadmcp.adapters.solidworks.executor import OpFailed
    from test_section import BAR

    svc, adapter = sw_svc
    svc.change_begin("R")
    svc.build(PartSpec.model_validate(BAR))

    def cannot_place(*args):
        raise OpFailed("no free space for the revision table")

    monkeypatch.setattr(revision, "write_placed_table", cannot_place)
    with pytest.raises(CadError, match="failed at op revision_table") as rejected:
        svc.build(DrawingSpec(model=BAR["name"], revisions=[{"rev": "A", "description": "初版"}]))
    assert rejected.value.native_code == "OpFailed: no free space for the revision table"
    assert not any(name == "SaveAs3" and args[0].endswith(".SLDDRW") for name, args in adapter.sw.calls)


def test_sw_revision_layout_keeps_existing_row_heights(monkeypatch):
    from cadmcp.adapters.solidworks import revision, table_layout

    heights = [.010, .010]
    position = [.03, .005, 0.]

    def resize(index, height, behavior):
        assert index == 1 and behavior == 0
        heights[index] = height

    def move(x, y, z):
        position[:] = x, y, z
        return True

    annotation = SimpleNamespace(GetPosition=lambda: position, SetPosition2=move)
    table = SimpleNamespace(TotalColumnCount=1, TotalRowCount=2, AnchorType=3,
                            ColumnHidden=lambda _: False, RowHidden=lambda _: False,
                            GetColumnWidth=lambda _: .1, GetRowHeight=heights.__getitem__, SetRowHeight=resize,
                            GetAnnotation=lambda: annotation)
    sheet = SimpleNamespace(RevisionTable=table)
    ex = SimpleNamespace(_qi=lambda value, _: value, _k=lambda _, default: default)
    monkeypatch.setattr(revision, "_sheet", lambda _: sheet)
    monkeypatch.setattr(revision, "write_table", lambda *args: (2, [1]))
    monkeypatch.setattr(revision, "_page_space", lambda *args: table_layout.PageSpace(.2, .0297, ()))
    assert revision.write_placed_table(ex, (30, 5), [{"rev": "A0"}, {"rev": "A1"}], 5) == 2
    assert heights == pytest.approx([.010, .0095])


@pytest.mark.parametrize("use_existing,corrupt,sheet_size", [
    (True, None, (420, 297)), (True, "revision_row", (420, 297)), (True, "geometry", (420, 297)),
    (True, "bend_reference", (420, 297)),
    (True, None, (210, 297)),
    (False, None, (420, 297)), (False, None, (210, 297)), (False, "placement", (210, 297)),
])
def test_sw_stamping_reopens_native_table_and_preserves_custom_rows(sw_svc, tmp_path, monkeypatch, use_existing, corrupt, sheet_size):
    from cadmcp.annotation_refs import annotation_reference_report

    _, adapter = sw_svc
    path = tmp_path / "shaft.SLDDRW"
    preview = path.with_suffix(".pdf")
    if use_existing or corrupt:
        preview.write_bytes(b"%PDF-draft")
    master = tmp_path / "shaft.SLDPRT"
    old = ["2026-02-03", "C4", "Toolroom", "SITE", "Manual change", "bolt lot 42"]
    initial_rows = [["Date", "Zone", "By", "Revision", "Description", "Other"]]
    if use_existing:
        initial_rows.append(old[:])

    class NativeRevisionTable:
        types = (304, 301, 305, 302, 303, 306)
        TotalColumnCount = len(types)
        Type = 3
        AnchorType = 2  # The template picks its own anchor type on insertion.

        def __init__(self):
            self.rows = initial_rows
            self.position = (.198, .119, 0.) if use_existing and sheet_size[0] == 210 else (.210, .029, 0.)

        @property
        def TotalRowCount(self):
            return len(self.rows)

        def GetColumnType2(self, index, include_hidden):
            assert include_hidden
            return self.types[index]

        def AddRevision(self, label):
            self.rows.append(["automatic date", "", "", label, "", ""])
            return len(self.rows) + 50

        def GetRowNumberForId(self, revision_id):
            return revision_id - 51

        def DisplayedText2(self, row, column, include_hidden):
            assert include_hidden
            return self.rows[row][column]

        def GetHeaderStyle(self):
            return 1

        def GetHeaderCount(self):
            return 1

        def RowHidden(self, index):
            return False

        def ColumnHidden(self, index):
            return False

        def GetColumnWidth(self, index):
            return .027

        def GetRowHeight(self, index):
            return .008

        def set_position(self, x, y, z):
            self.position = (x, y, z)
            return True

        def GetAnnotation(self):
            return SimpleNamespace(Visible=1, Layer="", GetPosition=lambda: self.position, SetPosition2=self.set_position)

    table = NativeRevisionTable()
    mark_x = .105 if sheet_size[0] == 210 else .220
    frame_x = sheet_size[0] / 1000 - (.010 if sheet_size[0] == 210 else .005)
    frame_segments = [SimpleNamespace(ConstructionGeometry=False, GetType=lambda: 0,
                                      GetStartPoint2=lambda: SimpleNamespace(X=mark_x, Y=0.),
                                      GetEndPoint2=lambda: SimpleNamespace(X=mark_x, Y=.010)),
                      SimpleNamespace(ConstructionGeometry=False, GetType=lambda: 0,
                                      GetStartPoint2=lambda: SimpleNamespace(X=frame_x, Y=0.),
                                      GetEndPoint2=lambda: SimpleNamespace(X=frame_x, Y=.297))]
    sheet = SimpleNamespace(RevisionTable=table if use_existing else None, GetName=lambda: "Sheet1",
                            GetSize=lambda: (0, sheet_size[0] / 1000, sheet_size[1] / 1000),
                            GetTemplateSketch=lambda: SimpleNamespace(GetSketchSegments=lambda: frame_segments))
    other = SimpleNamespace(GetName=lambda: "Sheet2")
    sheets = {"Sheet1": sheet, "Sheet2": other}
    active_sheet = "Sheet1"
    template = tmp_path / "standard.sldrevtbt"

    def insert(use_anchor, x, y, anchor_type, source, shape, auto_zone):
        assert not use_anchor and anchor_type == 3 and source == str(template) and shape == 1 and not auto_zone
        assert (x, y) == pytest.approx((.071, .061) if sheet_size[0] == 210 else (.101, .005))
        table.position = (x, y, 0.)
        sheet.RevisionTable = table
        return table

    sheet.InsertRevisionTable2 = insert
    manual_note = 'Inspect bore after machining. $PRP:"Revision"'
    revision_x = sheet_size[0] / 1000 - .055
    title_note = SimpleNamespace(GetText=lambda: "A", GetExtent=lambda: (revision_x, .008, 0., revision_x, .012, 0.),
                                 GetAnnotation=lambda: SimpleNamespace(Visible=1), GetNext=lambda: None)
    note = SimpleNamespace(GetText=lambda: manual_note, GetExtent=lambda: (.040, .064, 0., .170, .100, 0.),
                           GetAnnotation=lambda: SimpleNamespace(Visible=1), GetNext=lambda: title_note)
    sheet_view = SimpleNamespace(Name="Sheet1", GetAnnotations=lambda: (), GetFirstNote=lambda: note,
                                 GetTableAnnotations=lambda: (table,) if sheet.RevisionTable else ())
    view = SimpleNamespace(Name="Front", GetAnnotations=lambda: (), GetFirstNote=lambda: None,
                            GetTableAnnotations=lambda: (), GetOutline=lambda: (.05, .15, .2, .25))
    saved, opened = [], []
    properties = {"DrawnBy": "Original drafter"}
    manager = SimpleNamespace(GetNames=lambda: tuple(properties), Get6=lambda name, _cached: (0, "", properties.get(name, "")))
    def activate_sheet(name):
        nonlocal active_sheet
        active_sheet = name
        return True

    drawing = SimpleNamespace(GetSheetNames=lambda: tuple(sheets), ActivateSheet=activate_sheet,
                              GetCurrentSheet=lambda: sheets[active_sheet], GetViews=lambda: ((sheet_view, view),),
                              Extension=SimpleNamespace(CustomPropertyManager=lambda name: manager))

    def set_cell(tbl, index, column, value, *, include_hidden):
        assert include_hidden and tbl is table
        tbl.rows[index][column] = value

    def save():
        saved.append(True)
        if corrupt == "revision_row":
            table.rows[-1][4] = "incorrect stored text"
        if corrupt == "placement":
            table.position = (.04, .001, 0.)

    def annotations(*, tolerances_only=False, precision_only=False):
        if tolerances_only or precision_only:
            return []
        edge = "replaced edge" if saved and corrupt == "geometry" else "original edge"
        return [{"kind": "note", "id": "Inspect bore", "sheet": 1, "view": "Front", "dangling": False,
                 "references": 1, "targets": [edge]}]

    def native_report(**_):
        x = 28. if saved and corrupt == "bend_reference" else 18.
        return {"kind": "drawing", "view_count": 1,
                "dimensions": [{"name": "BendDistance", "value_mm": 12.}],
                "flat_bend_dimensions": [{"name": "BendDistance", "view": "Front",
                                          "bend_lines": [[(x, -20.), (x, 20.)]]}]}

    ex = SimpleNamespace(model=drawing, _qi=lambda value, interface: value,
                         templates={"revision_table": str(template)}, _k=lambda name, default: default,
                         op_verify_plate_drawing=lambda: None,
                         _native_annotation_visible=lambda annotation: bool(annotation.Visible),
                         _native_view_notes=lambda view, *, source_text: [manual_note] if source_text else [],
                         read_native_document=native_report,
                         drawing_annotation_references=annotations,
                         verify_drawing_annotation_references=lambda baseline: annotation_reference_report(annotations(), baseline),
                         op_set_custom_properties=properties.update, _set_cell=set_cell, op_save_document=save,
                         export_copy=lambda output, fmt: output.write_bytes(b"%PDF-stamped"))

    @contextmanager
    def release_drawing(document, references, *, readonly):
        assert document == path and references == {master}
        opened.append(readonly)
        yield ex

    monkeypatch.setattr(adapter, "_release_drawing", release_drawing)
    plan = SimpleNamespace(name="shaft", title_block={"revision": "A", "designer": "Reviewer"},
                           sheet_size=sheet_size, frame_left_mm=25, views=["front"],
                           revisions=[{"rev": "A", "description": "Released bore", "date": "2026-11-29", "by": "QA"}])
    if corrupt:
        reason = {"revision_row": "did not retain published row A",
                  "placement": "revision table is outside free space",
                  "geometry": "annotations lost or changed native references",
                  "bend_reference": "drawing content changed while stamping"}[corrupt]
        with pytest.raises(CadError, match=reason) as rejected:
            adapter.stamp_release_drawing(path, plan, {master})
        if corrupt == "geometry":
            assert "reference_retargeted" in rejected.value.hint
        assert preview.read_bytes() == b"%PDF-draft"
    else:
        adapter.stamp_release_drawing(path, plan, {master})
        assert preview.read_bytes() == b"%PDF-stamped"
        monkeypatch.setattr(adapter, "_native_document", lambda document: release_drawing(document, {master}, readonly=True))
        activate_sheet("Sheet2")
        readback = adapter.read_native(path)
        expected_rows = [["A", "Released bore", "2026-11-29", "QA"]]
        if use_existing:
            expected_rows.insert(0, ["SITE", "Manual change", "2026-02-03", "Toolroom"])
        assert readback["revision"] == "A" and readback["revision_rows"] == expected_rows
        assert active_sheet == "Sheet2"
        assert opened.pop() is True
    assert opened == [False, True] and saved == [True]
    assert len(table.rows) == (3 if use_existing else 2)
    if use_existing:
        assert table.rows[1] == old
        if sheet_size[0] == 210:
            assert table.AnchorType == 3 and table.position == pytest.approx((.036, .102, 0.))
        else:
            assert table.AnchorType == 2 and table.position == (.210, .029, 0.)
    elif not corrupt:
        assert table.AnchorType == 3
        assert table.position == pytest.approx((.036, .102, 0.) if sheet_size[0] == 210 else (.071, .012, 0.))
    assert properties == {"Revision": "A", "DrawnBy": "Original drafter"}


def test_d020_revision_rows_mismatch():
    from cadmcp.detailing import check_drawing, plan_part_drawing
    from cadmcp.ir.resolve import resolve_part
    from test_section import BAR
    revs = [{"rev": "A", "date": "2026-01-01", "description": "初版", "by": "AI"}]
    plan = plan_part_drawing(DrawingSpec(model=BAR["name"], revisions=revs), resolve_part(PartSpec.model_validate(BAR)))
    assert not [f for f in check_drawing(plan, {"revision_rows": 1}) if f["rule"] == "D020"]
    bad = [f for f in check_drawing(plan, {"revision_rows": 0}) if f["rule"] == "D020"]
    assert bad and bad[0]["severity"] == "error"
    assert not [f for f in check_drawing(plan, {}) if f["rule"] == "D020"]

def test_sw_native_shaft_dimensions(sw_svc):
    """轴类尺寸原生标注：选两条边线（SelectByID2 9 参）+ AddDimension2（3 参），坐标在图纸内。"""
    svc, ad = sw_svc
    svc.change_begin("SHD")
    svc.build(PartSpec.model_validate(SHAFT))
    svc.build(DrawingSpec.model_validate({"model": "SH1", "title_block": {"designer": "AI"}}))
    calls = ad.sw.calls
    adds = [c[1] for c in calls if c[0] == "AddDimension2"]
    assert len(adds) >= 8 and all(len(a) == 3 for a in adds)
    edge_sel = [c[1] for c in calls if c[0] == "SelectByID2" and c[1][1] == "EDGE"]
    assert len(edge_sel) >= 2 * len(adds) and all(len(a) == 9 for a in edge_sel)
    texts = [c[1] for c in calls if c[0] == "SetText" and len(c[1]) == 2]
    assert (1, "<MOD-DIAM>") in texts   # 直径符号前缀保留原生量测值
    assert all(which != 0 and "<DIM>" not in text for which, text in texts)
    fits = [c[1] for c in calls if c[0] == "SetFitValues"]
    assert ("", "k6") in [tuple(f) for f in fits]   # 配合公差交给 SW 自带 ISO 286 表（代号 + 叠写偏差）
    for a in adds + [(e[2], e[3]) for e in edge_sel]:
        assert 0 < a[0] < 0.5 and 0 < a[1] < 0.5


def test_sw_overall_dimension_native(sw_svc):
    from cadmcp.drawing_quality import OVERALL_BINDINGS, OVERALL_REFS

    svc, ad = sw_svc
    svc.change_begin("PL")
    svc.build(PartSpec.model_validate(PLATE_PRECISION))
    drawing = svc.build(DrawingSpec.model_validate({"model": "PP", "title_block": {"designer": "AI"}}))
    log = json.loads(Path(drawing["regen"]["oplog"]).read_text(encoding="utf-8"))
    assert any(op["op"] == "ordinate_dimensions" and op["ok"] for op in log)
    assert any(op["op"] == "overall_dimension" and op["args"]["ref"] == "overall_y"
               and op["args"]["view"] == "top" and op["ok"] for op in log)
    calls = [name for name, _ in ad.sw.calls]
    assert "AddHorizontalDimension2" in calls and "AddVerticalDimension2" in calls
    bindings = json.loads(ad.sw.drawing_properties[OVERALL_BINDINGS])
    assert bindings.keys() == OVERALL_REFS
    for binding in bindings.values():
        view = ad.sw.drawing_views[binding["view"]]
        assert any(display.GetDimension2(0).FullName.startswith(binding["id"] + "@") for display in view.dimensions)
    assert svc._get(drawing["name"]).extra["expects_overall_dimensions"]


def test_sw_missing_native_dimension_blocks_publication(sw_svc, monkeypatch):
    from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor

    svc, _ = sw_svc
    svc.change_begin("PL")
    svc.build(PartSpec.model_validate(PLATE_PRECISION))
    original = SwExecutor.op_overall_dimension

    def fail_width(self, **args):
        if args["ref"] == "overall_y":
            raise OpFailed("轮廓边不可选")
        return original(self, **args)

    spec = DrawingSpec.model_validate({"model": "PP", "title_block": {"designer": "AI"}})
    with monkeypatch.context() as patch:
        patch.setattr(SwExecutor, "op_overall_dimension", fail_width)
        drawing = svc.build(spec)
        assert Path(drawing["file"]).is_file() and drawing["regen"]["status"] == "warnings"
        findings = [f["native_operation"] for f in drawing["rules"]["findings"] if f["rule"] == "D024"]
        assert findings == [{"op": "overall_dimension", "view": "top", "ref": "overall_y",
                             "error": "OpFailed: 轮廓边不可选"}]
        assert not svc.validate()["gates"]["drawings_no_error"]
        with pytest.raises(CadError) as err:
            svc.commit("A")
        assert err.value.code == "CHECKS_NOT_PASSED"

    assert svc.build(spec)["rules"]["passed"]
    assert svc.validate()["gates"]["drawings_no_error"]


def test_sw_unattached_hole_note_blocks_publication(sw_svc, monkeypatch):
    from scripts.win.accept_commercial import fixture

    svc, _ = sw_svc
    svc.change_begin("FixtureCallout")
    plate, _, _ = fixture("qa")
    plate["features"][0]["tolerance"] = "H7"
    svc.build(PartSpec.model_validate(plate))
    invoke = FakeMethod.__call__

    def insert_without_attachment(self, *args):
        note = invoke(self, *args)
        if self._name == "InsertNote" and "Φ7" in args[0]:
            annotation = note.GetAnnotation()
            assert annotation.GetLeaderCount() == 1  # the edge selection succeeded
            object.__setattr__(annotation, "GetAttachedEntities3", lambda: [None])
        return note

    monkeypatch.setattr(FakeMethod, "__call__", insert_without_attachment)
    drawing = svc.build(DrawingSpec.model_validate({"model": plate["name"]}))
    failures = [f["native_operation"] for f in drawing["rules"]["findings"] if f["rule"] == "D024"]
    assert any(f["op"] == "leader_note" and f["ref"] == "Mount" for f in failures)
    assert Path(drawing["file"]).is_file() and not svc.validate()["gates"]["drawings_no_error"]
    with pytest.raises(CadError) as err:
        svc.commit("A")
    assert err.value.code == "CHECKS_NOT_PASSED"


def test_sw_build_creates_named_driving_dimensions_for_round_through_holes(sw_svc, monkeypatch):
    from scripts.win.accept_commercial import fixture

    svc, adapter = sw_svc
    svc.change_begin("EditableHoles")
    plate, _, _ = fixture("qa")
    built = svc.build(PartSpec.model_validate(plate))
    log = json.loads(Path(built["regen"]["oplog"]).read_text(encoding="utf-8"))
    link = next(op for op in log if op["op"] == "hole_sketch_dimensions")
    assert link["ok"] and link["i"] < next(op["i"] for op in log if op["op"] == "extrude_cut")
    assert link["result"]["dimensions"] == ["Hole1Diameter", "Hole1U", "Hole1V", "Hole2U", "Hole2V"]
    calls = adapter.sw.calls
    assert next(json.loads(args[2]) for name, args in calls if name == "Add3" and args[0] == PLATE_MARKER) == [
        [-45, -30], {"Mount": 2},
    ]
    assert [args[0] for name, args in calls if name == "SketchAddConstraints"][-2:] == ["sgFIXED", "sgSAMELENGTH"]

    def reference_only(_self, _method):
        return SimpleNamespace(GetDimension2=lambda _: SimpleNamespace(SystemValue=0.007, DrivenState=1))

    monkeypatch.setattr(FakeSw, "add_sketch_dimension", reference_only)
    plate["name"] = "ReferenceOnly"
    with pytest.raises(CadError, match="hole_sketch_dimensions"):
        svc.build(PartSpec.model_validate(plate))
    assert not list(svc._session().work.glob("ReferenceOnly.SLDPRT"))


def test_sw_inspect_reads_hole_controls_from_absorbed_sketches(sw_svc, tmp_path, monkeypatch):
    from cadmcp.edit import parse_edits

    _, adapter = sw_svc
    file = tmp_path / "plate.SLDPRT"
    file.write_text("native fixture")
    name = "Hole1U@SK_Mount@plate.SLDPRT"
    dim = SimpleNamespace(FullName=name, SystemValue=0.025, DrivenState=adapter.constants.swDimensionDriving)
    display = SimpleNamespace(GetDimension2=lambda _: dim, Type2=11)

    def set_value(meters, *_):
        dim.SystemValue = meters
        return 0

    dim.SetSystemValue3 = set_value
    sketch = SimpleNamespace(Name="SK_Mount", GetTypeName2=lambda: "ProfileFeature",
                               GetFirstDisplayDimension=lambda: display, GetNextDisplayDimension=lambda _: None,
                               GetNextSubFeature=lambda: None)
    cut = SimpleNamespace(Name="Mount", GetTypeName2=lambda: "Cut", GetNextFeature=lambda: None,
                          IsSuppressed=lambda: False, GetParents=lambda: (), GetErrorCode2=lambda: (0, False),
                          GetFirstSubFeature=lambda: sketch, GetFirstDisplayDimension=lambda: None)
    invoke = FakeMethod.__call__

    def native(self, *args):
        if self._name == "GetType":
            return adapter.constants.swDocPART
        if self._name == "FirstFeature":
            return cut
        if self._name == "Parameter":
            return dim if args == (name,) else None
        return invoke(self, *args)

    monkeypatch.setattr(FakeMethod, "__call__", native)
    info = adapter.inspect(file)
    assert info["dimensions"] == [{"name": name, "value": 25, "unit": "mm", "feature": "SK_Mount", "driven": False}]
    result = adapter.apply_edits(file, parse_edits([{"op": "set_dimension", "name": name, "value": 20}]))
    assert result["native_file"] == str(file) and result["after"]["dimensions"][0]["value"] == 20


@pytest.mark.parametrize(("fault", "error"), [
    (None, None), ("unchanged-brep", "no full cylindrical wall"), ("short-wall", "no full cylindrical wall"),
    ("partial-wall", "no full cylindrical wall"), ("ignored-dimension", "did not apply the requested hole dimension"),
    ("edge-breakout", "breaks through a plate edge"),
])
def test_sw_measures_the_actual_plate_holes_before_saving(sw_svc, tmp_path, monkeypatch, fault, error):
    from cadmcp.edit import parse_edits

    _, adapter = sw_svc
    file = tmp_path / "plate.SLDPRT"
    file.write_bytes(b"original native part")
    box = [-0.04, -0.025, 0., 0.04, 0.025, 0.012]
    sketch = "SK_Mount"
    controls = {f"{key}@{sketch}": SimpleNamespace(
        FullName=f"{key}@{sketch}@{file.name}", SystemValue=value, DrivenState=adapter.constants.swDimensionDriving)
        for key, value in {"Hole1U": 0.025, "Hole2U": 0.025, "Hole1Diameter": 0.007}.items()}
    left = controls[f"Hole2U@{sketch}"]

    def set_value(meters, *_):
        if fault != "ignored-dimension":
            left.SystemValue = meters
        return 0

    left.SetSystemValue3 = set_value
    cut = SimpleNamespace(Name="Mount", GetTypeName2=lambda: "Cut", GetNextFeature=lambda: None, IsSuppressed=lambda: False,
                          GetParents=lambda: (), GetErrorCode2=lambda: (0, False), GetFirstSubFeature=lambda: None,
                          GetFirstDisplayDimension=lambda: None)

    def face(x, top, portion):
        radius = 0.0035
        rims = [
            SimpleNamespace(GetCurve=lambda z=z: SimpleNamespace(IsCircle=lambda: True, CircleParams=(x, 0, z, 0, 0, 1, radius)))
            for z in (0., top)
        ]
        return SimpleNamespace(GetSurface=lambda: SimpleNamespace(IsCylinder=lambda: True, CylinderParams=(x, 0, 0, 0, 0, 1, radius)),
                               GetFeature=lambda: cut, GetEdges=lambda: rims,
                               GetArea=lambda: 2 * math.pi * radius * top * portion)

    def faces():
        x = -left.SystemValue if fault != "unchanged-brep" else -0.025
        changed = left.SystemValue != 0.025
        top = 0.011 if changed and fault == "short-wall" else 0.012
        portions = (0.5,) if changed and fault == "partial-wall" else (0.5, 0.5)
        return [face(0.025, 0.012, 1), *(face(x, top, p) for p in portions)]

    cut.GetFaces = faces
    invoke = FakeMethod.__call__

    def native(self, *args):
        name = self._name
        if name == "GetType":
            return adapter.constants.swDocPART
        if name == "FirstFeature":
            return cut
        if name == "FeatureByName" and args == ("Mount",):
            return cut
        if name == "GetNames" and self._path.endswith("CustomPropertyManager().GetNames"):
            return [PLATE_MARKER]
        if name == "Get6" and args[0] == PLATE_MARKER:
            return (0, "", '{"Mount":[[1,0],[-1,0]]}', True, False)
        if name == "GetBodies2":
            return [object()]
        if name == "GetPartBox":
            return box
        if name == "CreateMassProperty":
            return SimpleNamespace(Mass=0.127, Volume=(80 * 50 - 2 * math.pi * 3.5**2) * 12 * 1e-9)
        if name == "Parameter":
            return controls.get("@".join(args[0].split("@")[:2]))
        if name == "Save3":
            file.write_bytes(b"saved native part")
        return invoke(self, *args)

    monkeypatch.setattr(FakeMethod, "__call__", native)
    initial = adapter.read_native(file)["holes"]
    assert [h["center_mm"] for h in initial] == [[25, 0], [-25, 0]]
    assert initial[1]["position_dimensions"] == {"x": left.FullName}
    edits = parse_edits([{"op": "set_dimension", "name": left.FullName, "value": 37 if fault == "edge-breakout" else 20}])
    result = adapter.apply_edits(file, edits)
    if error:
        assert result["regen"]["status"] == "errors" and error in " ".join(result["regen"]["errors"])
        assert file.read_bytes() == b"original native part"
    else:
        assert result["regen"]["status"] == "ok" and file.read_bytes() == b"saved native part"
        right_hole, left_hole = adapter.read_native(file)["holes"]
        assert right_hole == initial[0]
        assert left_hole["center_mm"] == pytest.approx([-20, 0])
        assert left_hole["depth_bounds_mm"] == pytest.approx([0, 12])


@pytest.mark.parametrize(("legacy", "fault", "style"), [
    (False, None, "ordinate"), (False, "ordinate", "ordinate"), (False, "note", "ordinate"), (True, None, "ordinate"),
    (False, None, "named-ordinate"),
    (True, "ambiguous", "ordinate"), (True, "wrong_witness", "ordinate"), (True, "unidentified_view", "ordinate"),
    (True, "note", "ordinate"),
    (False, None, "table"), (True, None, "table"), (False, "table_cell", "table"), (False, "tag_position", "table"),
    (False, "pdf_payload", "table"), (False, "pdf_truncated", "table"),
    (False, None, "pitch"), (True, None, "pitch"), (False, "pitch_retained", "pitch"),
    (False, None, "convert"), (True, None, "convert"), (False, "no_room", "convert"), (False, "table_moved", "convert"),
    (False, "gtol_changed_before_save", "ordinate"), (False, "gtol_lost_after_replace", "ordinate"),
    (False, "gtol_lost_after_replace", "table"),
    (False, None, "resize"), (False, "fixed_view_clips", "resize"), (False, "gtol_changed_on_save", "resize"),
])
def test_sw_registered_plate_move_preserves_drawing(sw_svc, monkeypatch, legacy, fault, style):
    from scripts.win.accept_commercial import fixture
    from cadmcp.adapters.solidworks.compile import SW_VIEW
    from cadmcp.adapters.solidworks.plate_drawing import MARKER as DRAWING_MARKER

    svc, adapter = sw_svc
    use_table, converting = style == "table", style == "convert"
    resizing = style == "resize"
    select_datum_by_name = style == "named-ordinate"
    with_tolerances = (resizing or select_datum_by_name
                       or (style in {"ordinate", "table"} and (not fault or fault.startswith("gtol_"))))
    use_pitch = style in {"pitch", "convert"}
    if not use_table:
        # This fixture edits registered views and emits a placeholder PDF.
        # Real glyph registration is exercised by test_sw_plain_pitch_print.
        monkeypatch.setattr("cadmcp.adapters.solidworks.pitch_print.verify_print",
                            lambda path, labels, digest: [dict(label, status="verified") for label in labels])
    indices = range(1, 17 if converting else 4 if use_pitch else 3)
    live = adapter.sw
    adapter.constants.swOpenDocOptions_Silent = 1
    adapter.constants.swOpenDocOptions_ReadOnly = 2
    created = []
    revised_drawing_tokens = set()
    add_dimension = live.add_sketch_dimension

    def record_dimension(method):
        display = add_dimension(method)
        created.append(display.GetDimension2(0))
        return display

    monkeypatch.setattr(FakeSw, "add_sketch_dimension", lambda self, method: record_dimension(method))
    raw, _, _ = fixture("swreissue")
    if converting:
        raw["base"]["profile"]["width"] = 360
        raw["features"][0]["pattern"].update(nx=16, dx=20, origin=[-150, 0])
    elif use_pitch:
        raw["features"][0]["pattern"].update(nx=3, dx=25)
    spec = PartSpec.model_validate(raw)
    svc.change_begin("SwReissue")
    invoke = FakeMethod.__call__

    def save_initial_part(method, *args):
        result = invoke(method, *args)
        if method._name == "SaveAs3" and Path(args[0]).suffix.casefold() == ".sldprt":
            payload = {dim.Name: dim.SystemValue for dim in created}
            if resizing:
                payload["Thickness"] = 0.008
            Path(args[0]).write_text(json.dumps(payload))
        return result

    monkeypatch.setattr(FakeMethod, "__call__", save_initial_part)
    part = Path(svc.build(spec)["file"])
    datum = next(args[2] for name, args in live.calls if name == "Add3" and args[0] == PLATE_MARKER)
    controls = {dim.Name: dim for dim in created}
    assert controls["Hole2U"].SystemValue == pytest.approx(0.055 if converting else 0.045 if use_pitch else 0.070)
    assert controls["Hole2V"].SystemValue == pytest.approx(0.030)
    origin, _ = json.loads(datum)
    half_width = raw["base"]["profile"]["width"] / 2000
    box = [-half_width, -0.025, 0, half_width, 0.025, 0.008]
    cut = SimpleNamespace(Name="Mount", GetTypeName2=lambda: "Cut", GetNextFeature=lambda: None, IsSuppressed=lambda: False,
                          GetParents=lambda: (), GetErrorCode2=lambda: (0, False), GetFirstSubFeature=lambda: None,
                          GetFirstDisplayDimension=lambda: None)
    for dim in controls.values():
        dim.FullName = f"{dim.Name}@SK_Mount@{part.name}"

        def set_dimension(value, *_, dim=dim):
            dim.SystemValue = value
            return 0

        dim.SetSystemValue3 = set_dimension

    def snapshot_part():
        payload = {name: dim.SystemValue for name, dim in controls.items()}
        if resizing:
            payload["Thickness"] = box[-1]
        part.write_text(json.dumps(payload))

    def faces():
        radius = controls["Hole1Diameter"].SystemValue / 2
        out = []
        for i in indices:
            x, y = (controls[f"Hole{i}{axis}"].SystemValue + offset / 1000 for axis, offset in zip("UV", origin))
            rims = [SimpleNamespace(GetCurve=lambda z=z, x=x, y=y: SimpleNamespace(
                IsCircle=lambda: True, CircleParams=(x, y, z, 0, 0, 1, radius))) for z in box[2::3]]
            surface = SimpleNamespace(IsCylinder=lambda: True, CylinderParams=(x, y, 0, 0, 0, 1, radius))
            out.append(SimpleNamespace(GetSurface=lambda surface=surface: surface, GetFeature=lambda: cut,
                                       GetEdges=lambda rims=rims: rims, GetArea=lambda: 2 * math.pi * radius * box[-1]))
        return out

    cut.GetFaces = faces

    def extrema(*args):
        return True, *(box[i + 3] if direction > 0 else box[i] for i, direction in enumerate(args[:3]))

    saved_sheets = {}
    saved_tables = {}
    state = {"notes": {}, "table": None}
    opened = {}
    selected = []
    orientations = {}
    manual_text = "QC: Check burrs before shipment"
    formatting = SimpleNamespace(Bold=True, CharHeight=0.004, Italic=False, TypeFaceName="Arial", Underline=False)
    note_annotation = SimpleNamespace(Visible=1, Layer="", IsDangling=lambda: False, GetLeaderCount=lambda: 0,
                                      GetPosition=lambda: (0.071, 0.083, 0), GetTextFormatCount=lambda: 1,
                                      GetUseDocTextFormat=lambda _: False, GetTextFormat=lambda _: formatting)
    note = SimpleNamespace(PropertyLinkedText=manual_text, GetText=lambda: manual_text, GetNext=lambda: None,
                           GetExtent=lambda: (0.005, 0.005, 0., 0.59, 0.42, 0.) if fault == "no_room"
                           else (0.071, 0.076, 0., 0.126, 0.083, 0.),
                           GetAnnotation=lambda: note_annotation)
    revision_table = SimpleNamespace(Type=3, TotalColumnCount=2, TotalRowCount=2,
                                     Text2=lambda r, c, _: (("Rev", "Description"), ("A", "Manual QA"))[r][c],
                                     AnchorType=adapter.constants.swBOMConfigurationAnchor_BottomLeft,
                                     GetColumnWidth=lambda _: 0.021, GetRowHeight=lambda _: 0.006,
                                     ColumnHidden=lambda _: False, RowHidden=lambda _: False,
                                     GetAnnotation=lambda: note_annotation)

    def general_table(data):
        annotation = SimpleNamespace(Visible=1, Layer="", GetPosition=lambda: data["position"])

        def set_width(column, width, _):
            data["widths"][column] = width

        return SimpleNamespace(Type=0, TotalRowCount=len(data["cells"]), TotalColumnCount=len(data["widths"]),
                               GetAnnotation=lambda: annotation, RowHidden=lambda _: False, ColumnHidden=lambda _: False,
                               AnchorType=adapter.constants.swBOMConfigurationAnchor_BottomLeft, GetRowHeight=lambda _: 0.005,
                               Text=lambda r, c: data["cells"][r][c], Text2=lambda r, c, _: data["cells"][r][c],
                               DisplayedText2=lambda r, c, _: data["cells"][r][c], SetColumnWidth=set_width,
                               GetColumnWidth=lambda c: data["widths"][c], cells=data["cells"])

    def sheet_objects(data, manual):
        def first_note():
            current = note if manual else None
            for label, position in reversed(list(data["notes"].items())):
                def set_position(*point, tag=label):
                    data["notes"][tag] = point
                    return True

                ann = SimpleNamespace(**{**vars(note_annotation), "GetPosition": lambda tag=label: data["notes"][tag],
                                         "SetPosition2": set_position})
                def extent(tag=label):
                    x, y, z = data["notes"][tag]
                    return x, y - 0.005, z, x + 0.035, y, z

                current = SimpleNamespace(PropertyLinkedText=label, GetText=lambda label=label: label,
                                          GetNext=lambda following=current: following, GetAnnotation=lambda ann=ann: ann,
                                          GetExtent=extent)
            return current

        def tables():
            return (revision_table,) if data["table"] is None else (revision_table, general_table(data["table"]))

        return SimpleNamespace(Name="Sheet1", GetName2=lambda: "Sheet1", GetDisplayDimensions=lambda: (), GetFirstNote=first_note,
                               GetTableAnnotations=tables, GetAnnotations=lambda: ())

    set_cell = SwExecutor._set_cell

    def write_cell(ex, table, row, column, text, **kwargs):
        if isinstance(table, SimpleNamespace) and hasattr(table, "cells"):
            table.cells[row][column] = text
            return
        set_cell(ex, table, row, column, text, **kwargs)

    monkeypatch.setattr(SwExecutor, "_set_cell", write_cell)
    adapter.constants.swTableAnnotation_General = 0

    def coordinate(hole, axis):
        return 0.0 if hole is None else (controls[f"Hole{hole}{'UV'[axis]}"].SystemValue
                                         + origin[axis] / 1000 - box[axis])

    def display(view, key, kind, hole, fixed, affixes=None):
        def select(append, data):
            assert not append and data is None
            if select_datum_by_name and kind in (7, 8) and hole is None:
                return False
            selected[:] = [(view, item)]
            live.selection[:] = [((0, 0), view)]
            return True

        pitch = kind in (11, 12)
        ordinate = kind in (7, 8)
        generic_datum = legacy and ordinate and hole is None
        witness = 1 if legacy_fault and kind == 7 and hole == 2 else hole
        links = witness if pitch else (() if witness is None else (witness,))
        external_witness = select_datum_by_name and ordinate and bool(links)

        def source():
            if not links:
                return [SimpleNamespace(GetPoint=lambda: (box[0], box[1], box[-1]))]
            if external_witness:
                edge = faces()[witness - 1].GetEdges()[1]
                x, y, z, *_ = edge.GetCurve().CircleParams
                dx, dy = (0., 0.0065) if kind == 7 else (0.0065, 0.)
                return [SimpleNamespace(GetType=lambda: 0,
                                        GetStartPoint2=lambda: SimpleNamespace(X=x - dx, Y=y - dy, Z=z),
                                        GetEndPoint2=lambda: SimpleNamespace(X=x + dx, Y=y + dy, Z=z))]
            return [faces()[index - 1].GetEdges()[1] for index in links]

        def value():
            if key == "PlateThickness":
                return box[-1]
            if pitch:
                return abs(coordinate(hole[1], kind - 11) - coordinate(hole[0], kind - 11))
            return coordinate(hole, kind - 7) if ordinate else fixed

        text = {} if affixes is None else affixes.copy()
        ann = SimpleNamespace(Visible=1, Layer="", IsDangling=lambda: False, GetAttachedEntities3=source,
                              GetType=lambda: adapter.constants.swDisplayDimension, GetName=lambda: key,
                              GetAttachedEntityTypes=lambda: [24 if external_witness else 1] * len(links) if links else [3],
                              GetPosition=lambda: (0.082, 0.090, 0), Select3=select)
        line = [0, 0, 0, 0, 0, 0, 0, 0.01 if kind == 8 else 0., 0.01 if kind == 7 else 0., 0]
        data = SimpleNamespace(GetLineCount=lambda: 1, GetLineAtIndex2=lambda _: line)
        if not use_table:
            data.GetTextCount = lambda: 1
            data.GetTextAtIndex = lambda _: f"{text.get(1, '')}{value()*1000:g}{text.get(2, '')}"
            data.GetTextPositionAtIndex = lambda _: (.08, .09, 0.)
            data.GetTextAngleAtIndex = lambda _: 0.
            data.GetTextHeightAtIndex = lambda _: .0035
        item = SimpleNamespace(Type2=1 if generic_datum else kind, GetAnnotation=lambda: ann, ShowDimensionValue=True,
                               GetOverride=lambda: False, GetDisplayData=lambda: data,
                               SetBrokenLeader2=lambda *_: 0,
                               GetDimension2=lambda _: SimpleNamespace(FullName=f"{key}@{view.Name}", SystemValue=value()),
                               GetNameForSelection=lambda: f"{key}@{view.Name}",
                               GetText=lambda pos: text.get(pos, ""), SetText=lambda pos, val: text.update({pos: val}),
                               record=(key, kind, hole, fixed, text) if pitch or kind == 6 else (key, kind, hole, fixed))
        view.dimensions.append(item)
        return item

    def save_drawing(path, properties, *, baseline=False, has_note=True):
        token = f"saved drawing {len(saved_sheets)}".encode()
        if with_tolerances and not baseline:
            revised_drawing_tokens.add(token)
        payload = []
        for view in live.drawing_views.values():
            if baseline:
                records = []
                for item in view.dimensions:
                    if item.Type2 in (11, 12) or not use_table and item.Type2 == 6:
                        records.append(item.record)
                        continue
                    dim = item.GetDimension2(0)
                    hole = next((i for i in indices if item.Type2 in (7, 8)
                                 and math.isclose(dim.SystemValue, coordinate(i, item.Type2 - 7))), None)
                    records.append((dim.FullName.split("@")[0], item.Type2, hole, dim.SystemValue))
                if resizing and orientations[view.Name] == SW_VIEW["front"][0]:
                    records = [row for row in records if row[1] != 2 or not math.isclose(row[3], .008)]
                    records.append(("PlateThickness", 2, None, .008))
                if resizing and orientations[view.Name] == SW_VIEW["top"][0]:
                    records.append(("SameSizeFeature", 2, None, .008))
            else:
                records = [item.record for item in view.dimensions if fault != "ordinate"
                           or not math.isclose(item.GetDimension2(0).SystemValue, 0.030)]
                if fault == "pitch_retained":
                    old = next(rows for name, *_, rows in saved_sheets[path.read_bytes()][1] if name == view.Name)
                    records.extend(row for row in old if row[1] in (11, 12))
            payload.append((view.Name, view.Position, view.ScaleDecimal, view.Angle, records))
        saved_sheets[token] = (properties.copy(), deepcopy(payload), has_note and (baseline or fault != "note"))
        saved_tables[token] = deepcopy(state)
        if use_table and not baseline:
            if fault == "table_cell":
                saved_tables[token]["table"]["cells"][2][2] = "25"
            elif fault == "tag_position":
                saved_tables[token]["notes"]["A2"] = saved_tables[path.read_bytes()]["notes"]["A2"]
        if fault == "table_moved" and not baseline:
            saved_tables[token]["table"]["position"] = (0.001, 0.001, 0.)
        path.write_bytes(token)

    def picked_hole(point, view):
        if view is None or orientations.get(view.Name) != SW_VIEW["top"][0]:
            return None
        radius = controls["Hole1Diameter"].SystemValue / 2
        for index in indices:
            center = [view.Position[axis] + (coordinate(index, axis) + box[axis]) * view.ScaleDecimal for axis in range(2)]
            if abs(math.dist(point, center) - radius * view.ScaleDecimal) < 0.000015:
                return index
        return None

    def outline(view):
        orientation = orientations[view.Name]
        is_ortho = orientation in (SW_VIEW["top"][0], SW_VIEW["front"][0])
        width = 2 * half_width if is_ortho else half_width
        height = (box[-1] if resizing else 0.008) if orientation == SW_VIEW["front"][0] else 0.050
        half = (width * view.ScaleDecimal / 2, height * view.ScaleDecimal / 2)
        x, y = view.Position
        return x - half[0], y - half[1], x + half[0], y + half[1]

    def native(self, *args):
        name = self._name
        if name == "GetCustomInfoValue" and args == ("", "PartNo"):
            return spec.part_no
        if name == "OpenDoc6":
            path = Path(args[0])
            if path in opened:
                return opened[path]
            doc = invoke(self, *args)
            object.__setattr__(doc, "GetTitle", lambda: path.name)
            object.__setattr__(doc, "GetSaveFlag", lambda: False)
            if path == part:
                for key, value in json.loads(path.read_text()).items():
                    if key == "Thickness":
                        box[-1] = value
                    else:
                        controls[key].SystemValue = value
                object.__setattr__(doc, "GetType", lambda: adapter.constants.swDocPART)
                object.__setattr__(doc, "GetPartBox", lambda _: [*box[:-1], box[-1] + 0.001])
                object.__setattr__(doc, "GetBodies2", lambda *_: [SimpleNamespace(GetExtremePoint=extrema)])
                object.__setattr__(doc, "FirstFeature", lambda: cut)
                object.__setattr__(doc, "FeatureByName", lambda feature: cut if feature == cut.Name else None)
                object.__setattr__(doc, "Parameter", lambda full: controls.get(full.split("@", 1)[0]))
                if resizing:
                    def set_equation(_, expression):
                        box[-1] = float(expression.partition("=")[2]) / 1000

                    manager = SimpleNamespace(GetCount=lambda: 1, GlobalVariable=lambda _: True,
                                              Equation=lambda _: f'"Thickness" = {box[-1] * 1000:g}',
                                              Value=lambda _: box[-1] * 1000, SetEquation=set_equation)
                    object.__setattr__(doc, "GetEquationMgr", lambda: manager)

                def save(*_):
                    assert not args[2] & adapter.constants.swOpenDocOptions_ReadOnly
                    snapshot_part()
                    return True, 0, 0

                object.__setattr__(doc, "Save3", save)
            else:
                source = live.OpenDoc6(str(part), 1, 2, "", 0, 0)
                properties, payload, has_note = saved_sheets[path.read_bytes()]
                properties = properties.copy()
                manager = SimpleNamespace(GetNames=lambda: list(properties),
                                          Get6=lambda name, _: (2, properties[name], properties[name], True, False),
                                          Add3=lambda name, _type, value, _replace: properties.update({name: value}))
                extension = doc.Extension
                object.__setattr__(extension, "CustomPropertyManager", lambda _: manager)
                object.__setattr__(doc, "Extension", extension)
                saved_state = deepcopy(saved_tables[path.read_bytes()])
                state.update(saved_state)
                sheet = sheet_objects(state, has_note)
                live.drawing_views.clear()
                for view_name, position, scale, angle, records in payload:
                    view = SimpleNamespace(Name=view_name, GetName2=lambda name=view_name: name, Position=position, ScaleDecimal=scale, Angle=angle,
                                           dimensions=[], ReferencedDocument=source, GetFirstNote=lambda: None,
                                           GetTableAnnotations=lambda: (),
                                           GetOrientationName=lambda name=view_name: orientations[name])
                    view.GetDisplayDimensions = lambda view=view: view.dimensions[:]
                    tolerances = []
                    if with_tolerances and orientations[view_name] == SW_VIEW["front"][0]:
                        saved = path.read_bytes() in revised_drawing_tokens
                        staged = path.name.startswith("cadmcp-sw-plate-")
                        if not (saved and not staged and fault == "gtol_lost_after_replace"):
                            changed = (saved and fault == "gtol_changed_on_save"
                                       or staged and fault == "gtol_changed_before_save")
                            datum_letter = "B" if changed else "A"
                            xml = ("<GtolFrame><ToleranceSymbol>IGTOL-POSI</ToleranceSymbol><ToleranceRangeInfo>"
                                   "<PrimaryToleranceValue>0.05</PrimaryToleranceValue></ToleranceRangeInfo>"
                                   f"<DatumCompartment><DatumDetail><DatumLetter>{datum_letter}</DatumLetter>"
                                   "</DatumDetail></DatumCompartment></GtolFrame>")
                            frame = SimpleNamespace(GetSymbolXml=lambda text=xml: text)
                            native = SimpleNamespace(GetFormat=lambda: 2, GetFrameCount=lambda: 1, GetTextCount=lambda: 0,
                                                     GetFrame=lambda _, frame=frame: frame)
                            tolerances.append(SimpleNamespace(Visible=1, Layer="", IsDangling=lambda: False,
                                                              GetType=lambda: adapter.constants.swGTol, GetName=lambda: "GTOL1",
                                                              GetAttachedEntities3=lambda: (), GetSpecificAnnotation=lambda native=native: native))
                    view.GetAnnotations = lambda view=view, frames=tolerances: [display.GetAnnotation() for display in view.dimensions] + frames
                    view.GetOutline = lambda view=view: outline(view)
                    live.drawing_views[view_name] = view
                    for row in records:
                        display(view, *row)
                native_views = (sheet, *live.drawing_views.values())
                object.__setattr__(doc, "GetViews", lambda: [native_views])
                object.__setattr__(doc, "GetSheetNames", lambda: ["Sheet1"])
                object.__setattr__(doc, "GetCurrentSheet", lambda: SimpleNamespace(GetSize=lambda: (0, 0.594, 0.42)))

                def save(*_):
                    assert not args[2] & adapter.constants.swOpenDocOptions_ReadOnly
                    save_drawing(path, properties, has_note=has_note)
                    return True, 0, 0

                object.__setattr__(doc, "Save3", save)
            opened[path] = doc
            return doc
        if name == "GetNames" and self._path.endswith("OpenDoc6().Extension.CustomPropertyManager().GetNames"):
            return [PLATE_MARKER] if part in opened else []
        if name == "Get6" and args[0] == PLATE_MARKER:
            return 0, "", datum, True, False
        if name == "CreateMassProperty":
            radius_mm = controls["Hole1Diameter"].SystemValue * 500
            area_mm2 = (box[3] - box[0]) * (box[4] - box[1]) * 1e6
            volume = (area_mm2 - len(indices) * math.pi * radius_mm**2) * (box[-1] * 1000) / 1e9
            return SimpleNamespace(Mass=0.087, Volume=volume)
        if name == "GetCurrentWorkingDirectory":
            return str(part.parent)
        if name == "ActivateDoc3":
            return next(doc for path, doc in opened.items() if path.name == args[0])
        if name == "CloseDoc":
            for path in list(opened):
                if path.name == args[0]:
                    del opened[path]
        if name == "GetDocumentDependencies2":
            return [part.name, str(part)]
        if name == "CreateDrawViewFromModelView3":
            view = invoke(self, *args)
            orientations[view.Name] = args[1]
            object.__setattr__(view, "ReferencedDocument", SimpleNamespace(
                GetPathName=lambda: args[0], GetCustomInfoValue=lambda *_: spec.part_no))
            object.__setattr__(view, "GetFirstNote", lambda: None)
            object.__setattr__(view, "GetTableAnnotations", lambda: ())
            return view
        if use_pitch and name == "GetSelectedObject6":
            point, view = live.selection[args[0] - 1]
            if (hole := picked_hole(point, view)) is not None:
                return faces()[hole - 1].GetEdges()[1]
        if not use_table and name == "AddDiameterDimension2" and live.active_view is not None and live.selection:
            return display(live.active_view, "Bore", 6, 1, controls["Hole1Diameter"].SystemValue)
        if use_pitch and name in ("AddHorizontalDimension2", "AddVerticalDimension2") and len(live.selection) == 2:
            endpoints = tuple(picked_hole(point, view) for point, view in live.selection)
            if all(endpoints):
                live.calls.append((name, args))
                return display(live.active_view, f"Pitch{len(live.calls)}", 11 if name == "AddHorizontalDimension2" else 12,
                               endpoints, 0.)
        if select_datum_by_name and name == "SelectByID2" and args[1] == "DIMENSION":
            view = live.active_view
            [display_dimension] = [item for item in view.dimensions if item.GetNameForSelection() == args[0]]
            assert display_dimension.record[2] is None and args[5] is False
            selected[:] = [(view, display_dimension)]
            live.selection[:] = [((0, 0), view)]
            live.calls.append((name, args))
            return True
        if name == "EditOrdinate":
            invoke(self, *args)
            [(view, anchor)] = selected
            assert view is live.active_view and anchor.record[2] is None and len(live.selection) == 2
            axis = anchor.record[1] - 7
            point = live.selection[1][0]
            value = (point[axis] - view.Position[axis]) / view.ScaleDecimal - box[axis]
            hole = min(indices, key=lambda index: abs(coordinate(index, axis) - value))
            assert coordinate(hole, axis) == pytest.approx(value, abs=1e-5)
            display(view, f"R{len(live.calls)}", anchor.record[1], hole, 0)
            return None
        if name == "DeleteSelection2":
            invoke(self, *args)
            assert args == (0,)
            [(view, item)] = selected
            assert converting or item.record[2] is not None
            view.dimensions.remove(item)
            return True
        if name == "NewDocument":
            live.drawing_views.clear()
            state.update(notes={}, table=None)
        if (use_table or converting) and name == "InsertTableAnnotation2":
            live.calls.append((name, args))
            x, y, _, _, rows, cols = args[1:]
            state["table"] = {"position": (x, y, 0.), "widths": [0.] * cols, "cells": [[""] * cols for _ in range(rows)]}
            return general_table(state["table"])
        if (use_table or converting) and name == "InsertNote":
            live.calls.append((name, args))
            [label] = args
            state["notes"][label] = (0., 0., 0.)

            def set_position(*point):
                state["notes"][label] = point
                return True

            return SimpleNamespace(GetAnnotation=lambda: SimpleNamespace(SetPosition2=set_position))
        if use_table and name == "GetViews" and ".NewDocument()" in self._path:
            return [(sheet_objects(state, False), *live.drawing_views.values())]
        if name == "SaveAs3" and Path(args[0]).suffix.upper() == ".SLDDRW":
            assert DRAWING_MARKER in live.drawing_properties
            save_drawing(Path(args[0]), live.drawing_properties, baseline=True)
            return 0
        if (fault in {"pdf_payload", "pdf_truncated"} and name == "SaveAs3" and Path(args[0]).suffix == ".pdf"
                and any(parent.name.startswith(".cadmcp-drawing-pdf-") for parent in Path(args[0]).parents)):
            payload = b"%PDF-1.7\ntruncated" if fault == "pdf_truncated" else b"SolidWorks returned a non-PDF payload"
            Path(args[0]).write_bytes(payload)
            return 0
        return invoke(self, *args)

    monkeypatch.setattr(FakeMethod, "__call__", native)
    object.__setattr__(live, "GetDocuments", lambda: tuple(opened.values()))
    # Introduce the fault only after the initial saved drawing has passed inspection.
    legacy_fault = False
    drafting = svc.build(DrawingSpec(model=spec.name, sheet="A2" if converting else "auto",
                                     hole_table=True if use_table else "auto"))
    legacy_fault = fault == "wrong_witness"
    assert drafting["rules"]["passed"], drafting
    drawing = Path(drafting["file"])
    properties, views, has_note = saved_sheets[drawing.read_bytes()]
    initial_recipe = json.loads(properties[DRAWING_MARKER])
    top = dict(initial_recipe["views"])["top"]
    assert orientations[top] == SW_VIEW["top"][0]
    if legacy:
        del properties[DRAWING_MARKER]
    if fault == "unidentified_view":
        orientations[top] = "Custom orientation"
    if fault == "ambiguous":
        records = next(records for name, *_, records in views if name == top)
        _, kind, hole, value = next(row for row in records if row[1] == 8 and row[2] is not None)
        records.append(("AddedByDrafter", kind, hole, value))
    # Simulate a drafter moving the top view before the registered reissue.
    positioned = [(name, (position[0] + 0.013, position[1] + 0.007) if name == top else position, scale, angle, records)
                  for name, position, scale, angle, records in views]
    saved_sheets[drawing.read_bytes()] = (properties, positioned, has_note)
    if resizing:
        if fault == "fixed_view_clips":
            front = dict(initial_recipe["views"])["front"]
            clipped = [(name, (position[0], 0.004 * scale + 0.00025) if name == front else position, scale, angle, records)
                       for name, position, scale, angle, records in positioned]
            saved_sheets[drawing.read_bytes()] = (properties, clipped, has_note)
            initial = {path: path.read_bytes() for path in (part, drawing, drawing.with_suffix(".pdf"))}
            with pytest.raises(CadError, match="outside the native sheet"):
                svc.set_parameters(spec.name, {"Thickness": 12}, preserve_native=True, dry_run=True)
            with pytest.raises(CadError, match="outside the native sheet"):
                svc.set_parameters(spec.name, {"Thickness": 12}, preserve_native=True)
            assert {path: path.read_bytes() for path in initial} == initial
            return
        if fault == "gtol_changed_on_save":
            initial = {path: path.read_bytes() for path in (part, drawing, drawing.with_suffix(".pdf"))}
            with pytest.raises(CadError, match="changed saved native drawing annotations") as rejected:
                svc.set_parameters(spec.name, {"Thickness": 12}, preserve_native=True)
            assert "GTOL1" in rejected.value.hint and "tolerance_frame_changed" in rejected.value.hint
            assert {path: path.read_bytes() for path in initial} == initial
            return
        before = svc.change_status()
        native_files = {path: path.read_bytes() for path in (part, drawing, drawing.with_suffix(".pdf"))}
        with monkeypatch.context() as patch:
            patch.setattr(adapter, "_open_documents", lambda: {drawing: SimpleNamespace(GetSaveFlag=lambda: True)})
            patch.setattr(adapter, "unload_generated", lambda _: pytest.fail("preview closed a document with unsaved edits"))
            with pytest.raises(CadError, match="document has unsaved changes"):
                svc.set_parameters(spec.name, {"Thickness": 12}, preserve_native=True, dry_run=True)
        preview = svc.set_parameters(spec.name, {"Thickness": 12}, preserve_native=True, dry_run=True)
        assert preview["check_level"] == "native_baseline" and preview["applied"] is False and preview["preserved_native"]
        dimension, = preview["native_dimension_updates"][drawing.stem]
        assert dimension["old_mm"] == pytest.approx(8) and dimension["new_mm"] == pytest.approx(12)
        assert svc.change_status() == before and all(path.read_bytes() == data for path, data in native_files.items())
        result = svc.set_parameters(spec.name, {"Thickness": 12}, preserve_native=True)
        assert result["applied"] and result["measured"]["bbox_bounds_mm"][-1] == pytest.approx(12)
        assert result["drawing_pdfs"] == {drawing.stem: str(drawing.with_suffix(".pdf"))}
        assert svc.get_model(spec.name)["spec"]["parameters"]["Thickness"] == 12
        proof = result["drawing_verification"][drawing.stem]
        assert proof["tolerance_frames_verified_after_save"] == 1
        assert proof["before"]["file"] == proof["after"]["file"] == str(drawing)
        assert proof["before"]["sha256"] != proof["after"]["sha256"]
        dimension, = proof["updated_dimensions"]
        assert dimension["before"]["value_mm"] == pytest.approx(8)
        assert dimension["after"]["value_mm"] == pytest.approx(12)
        assert proof["before"]["layout"]["roles"]["front"] == dimension["after"]["view"]
        saved = adapter.capture_plate_dependent(drawing, resizing=True)
        assert any(dim["name"].startswith("PlateThickness@") and dim["value_mm"] == pytest.approx(12)
                   for dim in saved.report["dimensions"])
        assert any(dim["name"].startswith("SameSizeFeature@") and dim["value_mm"] == pytest.approx(8)
                   for dim in saved.report["dimensions"])
        assert saved.report["drawing_weight"] == svc.get_model(drawing.stem)["plan"]["title_block"]["mass"]
        assert manual_text in saved.report["note_texts"]
        assert sum(name == "FeatureCut4" for name, _ in live.calls) == 1
        return
    if use_table:
        table_original = saved_tables[drawing.read_bytes()]
        table_original["table"]["position"] = (0.204, 0.077, 0.)
        table_original["table"]["widths"].append(0.020)
        for row, value in zip(table_original["table"]["cells"], ("QC", "First", "Second")):
            row.append(value)
        for tag in ("A1", "A2", "X0 Y0"):
            x, y, z = table_original["notes"][tag]
            table_original["notes"][tag] = (x + 0.013, y + 0.007, z)
    original = {path: path.read_bytes() for path in (part, drawing, drawing.with_suffix(".pdf"))}
    old_groups = initial_recipe["groups"]
    destination = {"y": 8} if converting else {"x": -30, "y": 12} if use_table else {"x": -5, "y": 5}
    move = HoleMove(group="Mount", index=2, **destination)
    plan = svc.move_plate_holes(spec.name, [move], dry_run=True)
    assert plan["ok"] and plan["planned_dependents"] == [drawing.stem]
    if fault:
        error = {"ordinate": "did not save the planned ordinate dimensions", "note": "changed original drawing content",
                 "ambiguous": "legacy ordinate .* at 25 mm is missing or ambiguous",
                 "wrong_witness": "legacy ordinate .* at 65 mm is missing or ambiguous",
                 "unidentified_view": "missing the registered top ordinate view",
                 "table_cell": "row A2 differs from its planned coordinates",
                 "tag_position": "did not save the revised position of hole tag A2",
                 "pdf_payload": "export pdf returned an invalid file", "pdf_truncated": "working PDF .* failed print validation",
                 "pitch_retained": "changed original drawing content",
                 "no_room": "no free space for the plate hole table",
                 "table_moved": "placed the hole table outside free space",
                 "gtol_changed_before_save": "changed native tolerance frames before save",
                 "gtol_lost_after_replace": "changed saved native drawing annotations"}
        with pytest.raises(CadError, match=error[fault]) as rejected:
            svc.move_plate_holes(spec.name, [move])
        if fault == "pdf_truncated":
            assert "Cannot open or render drawing PDF" in rejected.value.hint
        if fault.startswith("gtol_"):
            reason = "annotation_missing" if fault == "gtol_lost_after_replace" else "tolerance_frame_changed"
            assert "GTOL1" in rejected.value.hint and reason in rejected.value.hint
            assert bool(revised_drawing_tokens) is (fault == "gtol_lost_after_replace")
            assert not list(drawing.parent.glob("cadmcp-sw-plate-*"))
        assert all(path.read_bytes() == data for path, data in original.items())
        assert svc.get_model(spec.name)["spec"]["features"][0]["position_overrides"] == {}
        if fault in {"ambiguous", "wrong_witness", "unidentified_view"}:
            assert len(saved_sheets) == 1 and not any(name == "EditOrdinate" for name, _ in live.calls)
    elif converting:
        result = svc.move_plate_holes(spec.name, [move])
        assert result["applied"] and result["rebuilt_dependents"] == [drawing.stem]
        native = adapter.read_native(drawing)
        rows = {tag: (float(x), float(y)) for tag, x, y, _ in native["hole_table_rows"]}
        assert len(rows) == 16 and {tag: rows[tag] for tag in ("A1", "A2", "A16")} == {
            "A1": (30, 25), "A2": (50, 33), "A16": (330, 25),
        }
        assert manual_text in native["note_texts"] and native["hole_row_pitches"] == []
        assert not any(row["kind"] == "ordinate" for row in native["dimensions"])
        assert any(row["kind"] == "diameter" and row["value_mm"] == 7 for row in native["dimensions"])
        model = svc.get_model(drawing.stem)
        assert len(model["plan"]["views"]) == len(views)
        placed = saved_tables[drawing.read_bytes()]["table"]["position"]
        assert model["plan"]["hole_table_box"][:2] == pytest.approx([1000 * p for p in placed[:2]])
        assert native["hole_table_box"] == model["plan"]["hole_table_box"]
        assert svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, y=0)])["applied"]
        assert sum(name == "InsertTableAnnotation2" for name, _ in live.calls) == 1
        assert adapter.read_native(drawing)["hole_table_rows"][1][:3] == ["A2", "50", "25"]
        assert svc.get_model(drawing.stem)["plan"]["hole_table_box"] == native["hole_table_box"]
    elif use_pitch:
        result = svc.move_plate_holes(spec.name, [move])
        assert result["applied"] and result["rebuilt_dependents"] == [drawing.stem]
        report = adapter.read_native(drawing)
        assert manual_text in report["note_texts"] and report["hole_row_pitches"] == []
        assert sorted(d["value_mm"] for d in report["dimensions"] if d["kind"] == "ordinate") == pytest.approx(
            [0, 0, 15, 25, 30, 35, 65])
        assert initial_recipe["pitches"]["Mount.pitch"]["name"] not in {d["name"] for d in report["dimensions"]}
        revived = svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, x=0, y=0)])
        assert revived["applied"]
        report = adapter.read_native(drawing)
        [pitch] = report["hole_row_pitches"]
        assert pitch["ref"] == "Mount.pitch" and pitch["value"] == 50 and pitch["prefix"] == "2×25(="
        assert pitch["name"] != initial_recipe["pitches"]["Mount.pitch"]["name"]
        assert manual_text in report["note_texts"]
        narrowed = svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=1, x=-20), HoleMove(group="Mount", index=3, x=20)])
        assert narrowed["applied"]
        [revised] = adapter.read_native(drawing)["hole_row_pitches"]
        assert revised["name"] == pitch["name"] and revised["value"] == 40 and revised["prefix"] == "2×20(="
        assert sum(name == "FeatureCut4" for name, _ in live.calls) == 1
        adapter.unload_generated([drawing, part])
        saved = drawing.read_bytes(), drawing.with_suffix(".pdf").read_bytes()
        untracked = json.loads(part.read_text())
        untracked["Hole2V"] += 0.005  # First-to-last distance remains 40 mm, but the row no longer has equal pitch.
        part.write_text(json.dumps(untracked))
        refresh = adapter.refresh(drawing)
        assert refresh["status"] == "errors" and "stale hole coordinates" in refresh["errors"][0]
        assert (drawing.read_bytes(), drawing.with_suffix(".pdf").read_bytes()) == saved
    elif use_table:
        result = svc.move_plate_holes(spec.name, [move])
        assert result["applied"] and result["rebuilt_dependents"] == [drawing.stem]
        assert result["drawing_pdfs"] == {drawing.stem: str(drawing.with_suffix(".pdf"))}
        assert result["drawing_verification"][drawing.stem]["tolerance_frames_verified_after_save"] == 1
        report = adapter.read_native(drawing)
        assert manual_text in report["note_texts"]
        assert {row[0]: row[1:3] for row in report["hole_table_rows"]} == {"A1": ["15", "25"], "A2": ["10", "37"]}
        assert [(row["tag"], row["index"]) for row in svc.get_model(drawing.stem)["plan"]["hole_table"]] == [("A1", 1), ("A2", 2)]
        assert report["hole_table_bindings"] == [{"tag": "A1", "group": "Mount", "index": 1},
                                                {"tag": "A2", "group": "Mount", "index": 2}]
        models = svc._models().copy()
        registration = models[drawing.stem]
        rebuilt = BuildResult(drawing, registration.regen, measured=report)
        svc._build_model(svc._session(), svc._target(), models, registration.spec, restored=rebuilt)
        assert models[drawing.stem].resolved.hole_table == registration.resolved.hole_table
        stored = saved_tables[drawing.read_bytes()]
        assert stored["table"]["position"] == table_original["table"]["position"]
        assert [row[-1] for row in stored["table"]["cells"]] == ["QC", "First", "Second"]
        assert stored["notes"]["A1"] == table_original["notes"]["A1"]
        x, y, z = table_original["notes"]["A2"]
        scale = next(scale for name, _, scale, *_ in positioned if name == top)
        assert stored["notes"]["A2"] == pytest.approx((x - 0.055 * scale, y + 0.012 * scale, z))
        assert sum(name == "InsertTableAnnotation2" for name, _ in live.calls) == 1
        adapter.unload_generated([drawing, part])
        changed = json.loads(part.read_text())
        draft = drawing.read_bytes(), drawing.with_suffix(".pdf").read_bytes()
        for control, message in (("Hole2V", "stale hole coordinates"), ("Hole1Diameter", "stale hole diameter")):
            adapter.unload_generated([drawing, part])
            part.write_text(json.dumps({**changed, control: changed[control] + 0.001}))
            refresh = adapter.refresh(drawing)
            assert refresh["status"] == "errors" and message in refresh["errors"][0]
            assert (drawing.read_bytes(), drawing.with_suffix(".pdf").read_bytes()) == draft
        adapter.unload_generated([drawing, part])
        part.write_text(json.dumps(changed))
        box[0] -= 0.001
        refresh = adapter.refresh(drawing)
        assert refresh["status"] == "errors" and "stale plate edge datum" in refresh["errors"][0]
        assert (drawing.read_bytes(), drawing.with_suffix(".pdf").read_bytes()) == draft
    else:
        result = svc.move_plate_holes(spec.name, [move])
        assert result["applied"] and result["rebuilt_dependents"] == [drawing.stem]
        assert result["drawing_verification"][drawing.stem]["tolerance_frames_verified_after_save"] == 1
        if select_datum_by_name:
            assert any(method == "SelectByID2" and args[1] == "DIMENSION" for method, args in live.calls)
        after = adapter.read_native(part)
        assert [row["center_mm"] for row in after["holes"]] == [pytest.approx([-25, 0]), pytest.approx([-5, 5])]
        assert after["bbox_mm"] == pytest.approx([80, 50, 8])
        assert after["holes"][1]["position_dimensions"] == {"x": controls["Hole2U"].FullName, "y": controls["Hole2V"].FullName}
        sheet_readback = adapter.read_native(drawing)
        ordinates = [d["value_mm"] for d in sheet_readback["dimensions"] if d["kind"] == "ordinate" and d["associative"]]
        assert sorted(ordinates) == pytest.approx([0, 0, 15, 25, 30, 35])
        assert manual_text in sheet_readback["note_texts"]
        groups = json.loads(saved_sheets[drawing.read_bytes()][0][DRAWING_MARKER])["groups"]
        assert [group["datum"] for group in groups] == [group["datum"] for group in old_groups]
        assert [(name, position) for name, position, *_ in saved_sheets[drawing.read_bytes()][1]] == [
            (name, position) for name, position, *_ in positioned]
        assert len(saved_sheets) == 2
        merged = svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, y=0)])
        assert merged["applied"] and sum(name == "DeleteSelection2" for name, _ in live.calls) == 1
        assert sum(name == "EditOrdinate" for name, _ in live.calls) == 1
        assert sum(name == "AddOrdinateDimension" for name, _ in live.calls) == 2
        assert sorted(d["value_mm"] for d in adapter.read_native(drawing)["dimensions"] if d["kind"] == "ordinate") \
            == pytest.approx([0, 0, 15, 25, 35])
        assert svc.get_model(spec.name)["spec"]["features"][0]["position_overrides"] == {"2": [-5, 0]}
        assert sum(name == "FeatureCut4" for name, _ in live.calls) == 1

        adapter.unload_generated([drawing, part])
        native_pdf, native_drawing = drawing.with_suffix(".pdf").read_bytes(), drawing.read_bytes()
        changed = json.loads(part.read_text())
        changed["Hole2V"] += 0.005  # The surviving ordinate is on hole 1, so its displayed value stays valid.
        part.write_text(json.dumps(changed))
        refresh = adapter.refresh(drawing)
        assert refresh["status"] == "errors" and "stale hole coordinates" in refresh["errors"][0]
        assert drawing.read_bytes() == native_drawing and drawing.with_suffix(".pdf").read_bytes() == native_pdf

        refreshed = adapter.refresh(drawing, preload=[part], accept_native_ordinates=True)
        assert refreshed["status"] == "errors" and "incomplete ordinate coverage" in refreshed["errors"][0]
        assert drawing.read_bytes() == native_drawing and drawing.with_suffix(".pdf").read_bytes() == native_pdf

        changed["Hole2V"] -= 0.005
        changed["Hole1U"] += 0.005
        part.write_text(json.dumps(changed))
        refreshed = adapter.refresh(drawing, preload=[part], accept_native_ordinates=True)
        assert refreshed["status"] == "ok"
        centers = refreshed["plate_ordinate_refresh"]
        assert centers["before_centers_mm"][0] == ["Mount", 1, -25, 0]
        assert centers["after_centers_mm"][0][2:] == pytest.approx([-20, 0])
        assert refreshed["plate_finish_refresh"]["weight"]["after"] == "0.087 kg"
        updated = adapter.read_native(drawing)["dimensions"]
        assert sorted(row["value_mm"] for row in updated if row["kind"] == "ordinate") == pytest.approx([0, 0, 20, 25, 35])
        assert sum(name == "DeleteSelection2" for name, _ in live.calls) == 1
        assert sum(name == "EditOrdinate" for name, _ in live.calls) == 1


def test_sw_ordinate_groups_select_datum_then_holes_and_check_native_values(sw_svc, monkeypatch):
    from scripts.win.accept_commercial import fixture
    from test_saved_hole_dimensions import circle

    svc, ad = sw_svc
    svc.change_begin("FixtureCoordinates")
    plate, _, _ = fixture("qa")
    svc.build(PartSpec.model_validate(plate))
    invoke = FakeMethod.__call__

    def saved_plate(self, *args):
        if self._name == "GetCustomInfoValue" and args == ("", "PartNo"):
            return plate["part_no"]
        result = invoke(self, *args)
        if self._name == "CreateDrawViewFromModelView3":
            object.__setattr__(result, "ReferencedDocument", SimpleNamespace(
                GetPathName=lambda: args[0], GetCustomInfoValue=lambda *_: plate["part_no"]))
            object.__setattr__(result, "GetOrientationName", lambda: args[1])
        if self._name == "OpenDoc6" and Path(args[0]).suffix.upper() == ".SLDDRW":
            top = next(v for v in reversed(list(ad.sw.drawing_views.values()))
                       if any(d.Type2 == 7 for d in v.dimensions))
            for display in top.dimensions:
                if display.Type2 not in (6, 7, 8):
                    continue
                value = display.GetDimension2(0).SystemValue * 1000
                ann = display.GetAnnotation()
                edge = circle(25 if value == 65 else -25, 0, 7) if value else SimpleNamespace(
                    GetPoint=lambda: (-.04, -.025, .008))
                ann.GetAttachedEntities3 = lambda e=edge: [e]
                ann.GetAttachedEntityTypes = lambda v=value: [1 if v else 3]
                text = f"2×Ø{value:g} 通" if display.Type2 == 6 else f"{value:g}"
                display.GetDisplayData = lambda t=text: SimpleNamespace(
                    GetTextCount=lambda: 1, GetTextAtIndex=lambda _: t,
                    GetTextPositionAtIndex=lambda _: (.05, .08, 0.), GetTextAngleAtIndex=lambda _: 0.,
                    GetTextHeightAtIndex=lambda _: .0035)
            views = list(ad.sw.drawing_views.values())[-4:]
            object.__setattr__(result, "GetViews", lambda: [(SimpleNamespace(), *views)])
        return result

    monkeypatch.setattr(FakeMethod, "__call__", saved_plate)
    monkeypatch.setattr("cadmcp.adapters.solidworks.pitch_print.verify_print",
                        lambda path, labels, digest: [dict(label, status="verified") for label in labels])
    spec = DrawingSpec.model_validate({"model": plate["name"], "title_block": {"designer": "QA"}})
    drawing = svc.build(spec)
    log = json.loads(Path(drawing["regen"]["oplog"]).read_text(encoding="utf-8"))
    diameter = next(op for op in log if op["op"] == "through_hole_diameter")
    assert diameter["ok"] and diameter["ref"] == "Mount"
    assert diameter["result"] == {"name": diameter["result"]["name"], "view": diameter["result"]["view"],
                                  "kind": "diameter", "value_mm": 7.0, "nominal": True, "associative": True,
                                  "prefix": "2×<MOD-DIAM>", "suffix": " 通"}
    groups = [op for op in log if op["op"] == "ordinate_dimensions"]
    assert diameter["args"]["anchor"] == groups[0]["args"]["targets"][0]["point"]
    assert [g["args"]["orient"] for g in groups] == ["h", "v"]
    assert groups[0]["args"]["datum_corner"] == groups[1]["args"]["datum_corner"]
    assert all(g["ok"] and g["args"]["view"] == "top" for g in groups)
    for group, values in zip(groups, ([0, 15, 65], [0, 25])):
        assert [d["value_mm"] for d in group["result"]["dimensions"]] == pytest.approx(values)
        assert all(t["arc"] for t in group["args"]["targets"])

    calls = ad.sw.calls
    native = [(i, args) for i, (name, args) in enumerate(calls) if name == "AddOrdinateDimension"]
    assert [args[0] for _, args in native] == [3, 2]
    assert any(name == "EditRebuild3" for name, _ in calls[:native[0][0]])
    for (i, _), group in zip(native, groups):
        start = max(j for j in range(i) if calls[j][0] == "ClearSelection2")
        hits = [args for name, args in calls[start:i] if name == "SelectByID2"]
        assert [a[1] for a in hits] == ["VERTEX"] + ["EDGE"] * len(group["args"]["targets"])
        assert [a[5] for a in hits] == [False] + [True] * len(group["args"]["targets"])
        expected = [group["args"]["datum_corner"]] + [t["point"] for t in group["args"]["targets"]]
        for a, point in zip(hits, expected):
            assert [a[2] * 1000, a[3] * 1000] == pytest.approx(point)
        assert [name for name, _ in calls[i + 1:i + 3]] == ["SetPickMode", "ClearSelection2"]

    pdf = Path(drawing["file"]).with_suffix(".pdf")
    pdf.write_bytes(pdf.read_bytes() + b"\n% previous checked output")
    original = pdf.read_bytes()
    part_drawing = Path(drawing["file"])
    part_drawing.write_bytes(b"previous checked drawing")

    def rejected_operations():
        failed = svc.build(spec)
        assert failed["regen"]["status"] == "warnings"
        assert pdf.read_bytes() == original
        assert part_drawing.read_bytes() == b"previous checked drawing"
        assert not svc.validate()["gates"]["drawings_no_error"]
        records = json.loads(Path(drawing["regen"]["oplog"]).read_text(encoding="utf-8"))
        assert records[-1]["op"] == "export" and not records[-1]["ok"]
        assert "已阻止导出" in records[-1]["error"]
        return [f["native_operation"] for f in failed["rules"]["findings"] if f["rule"] == "D024"]

    object.__setattr__(ad.sw, "ordinate_offset", 0.001)
    findings = rejected_operations()
    assert {f["ref"] for f in findings} == {"ord:top.x", "ord:top.y"}
    assert any("实测 16 mm，计划 15 mm" in f["error"] for f in findings)

    object.__setattr__(ad.sw, "ordinate_offset", 0.0)
    object.__setattr__(ad.sw, "hole_diameter", 0.008)
    findings = rejected_operations()
    assert [(f["op"], f["ref"]) for f in findings] == [("through_hole_diameter", "Mount")]


def _cosmetic_spec():
    return PartSpec.model_validate({
        "name": "CT1", "part_no": "CT-01", "title": "装饰螺纹板", "material": "AL6061-T6",
        "base": {"type": "extrude", "thickness": 10, "profile": {"shape": "rect", "width": 100, "height": 60, "center": [50, 30]}},
        "features": [
            {"feature": "hole", "name": "Tap", "face": "top", "type": "tapped", "size": "M6", "positions": [[10, 10], [30, 10]]},
            {"feature": "fillet", "name": "R2", "edges": "outer_vertical", "size": 2},
            {"feature": "chamfer", "name": "C1", "edges": "top_outer", "size": 1},
        ],
        "references": [
            {"name": "MP_Mid", "face": "top"},
            {"name": "AX_Tap", "hole": "Tap", "index": 0},
            {"name": "PT_Center", "origin": [50, 30, 5]},
        ],
    })


def _part_log(tmp_path, name):
    lg = next((tmp_path / "ws").rglob(f"{name}.oplog.json"))
    return {r["op"]: r for r in json.loads(lg.read_text(encoding="utf-8"))}


def test_sw_cosmetic_thread_and_named_refs(sw_svc, tmp_path):
    svc, ad = sw_svc
    svc.change_begin("CT1")
    svc.build(_cosmetic_spec())
    names = [c[0] for c in ad.sw.calls]
    # 螺纹孔 2 个实例 -> 2 次 InsertCosmeticThread3，实参个数由 ARITY 核对
    assert names.count("InsertCosmeticThread3") == 2
    edge_sel = [c[1] for c in ad.sw.calls if c[0] == "SelectByID2" and c[1][1] == "EDGE"]
    assert len(edge_sel) == 2
    # 命名参考：面/轴/点都创建并改名
    assert "InsertRefPlane" in names and "InsertAxis2" in names and "InsertReferencePoint" in names
    renamed = [v for k, v in ad.sw.sets if k.endswith(".Name")]
    for n in ("MP_Mid", "PT_Center"):
        assert n in renamed, renamed
    assert any(f.Name == "AX_Tap" and f.GetTypeName2() == "RefAxis" for f in ad.sw.datum_features)
    log = _part_log(tmp_path, "CT1")
    assert log["cosmetic_thread"]["ok"] and log["ref_plane_coincident"]["ok"] and log["ref_axis"]["ok"]


def test_sw_select_edges_rules_and_finish(sw_svc, tmp_path):
    svc, ad = sw_svc
    svc.change_begin("CT1")
    svc.build(_cosmetic_spec())
    sel_calls = [c[1] for c in ad.sw.calls if c[0] == "EdgeSelect4"]
    # outer_vertical：4 条竖边（孔内环不算）；top_outer：顶面外环 4 条边
    verts = [c for c in sel_calls if c[0][0][2] != c[0][1][2]]
    tops = [c for c in sel_calls if c[0][0][2] == c[0][1][2] == 0.01]
    assert len(verts) == 4 and len(tops) == 4
    assert all(c[0][0] != (0.05, 0.03, 0.01) for c in sel_calls)  # 孔内环未被选
    names = [c[0] for c in ad.sw.calls]
    assert "FeatureFillet3" in names and "InsertFeatureChamfer" in names


def _oplog(tmp_path, name):
    return json.loads(next((tmp_path / "ws").rglob(f"{name}.oplog.json")).read_text(encoding="utf-8"))


def test_sw_shaft_removed_sections_and_dims(sw_svc, tmp_path):
    """移出断面图：主视图竖直剖切线 → CreateSectionViewAt5（7 参）→ 解除对齐移到规划位置；
    断面图上槽宽（N9 后缀覆盖）与 d−t（圆弧条件"最大"）走原生 AddDimension2。"""
    svc, ad = sw_svc
    svc.change_begin("SHS")
    svc.build(PartSpec.model_validate(SHAFT))
    svc.build(DrawingSpec.model_validate({"model": "SH1", "title_block": {"designer": "AI"}}))
    calls = ad.sw.calls
    secs = [c[1] for c in calls if c[0] == "CreateSectionViewAt5"]
    assert len(secs) == 2 and len({s[3] for s in secs}) == 2 and all(len(s[3]) == 1 for s in secs)
    assert sum(1 for c in calls if c[0] == "RemoveAlignment") == 2
    log = _oplog(tmp_path, "SH1_DRW")
    sv = [r for r in log if r["op"] == "section_view"]
    assert len(sv) == 2 and all(r["ok"] for r in sv)
    for r in sv:  # 剖切线竖直、跨过主视图
        (ax, ay), (bx, by) = r["args"]["points"]
        assert ax == bx and ay > by
    sec_dims = [r for r in log if r["op"] == "shaft_dimension" and r["args"]["view"].startswith("section:")]
    assert len(sec_dims) == 4 and all(r["ok"] for r in sec_dims)
    assert any(c[0] == "SetFitValues" and tuple(c[1]) == ("N9", "") for c in calls)  # 槽宽 N9 走 SW 配合公差
    assert sum(1 for c in calls if c[0] == "SetArcEndCondition") == 2
    # 倒角/挡圈槽引出标注不再退回视图中心：有规划位置
    notes = [r for r in log if r["op"] == "leader_note" and r["args"]["ref"] in ("chamfer", "G1")]
    assert len(notes) == 2 and all(r["args"].get("text_pos") and r["args"].get("anchor") for r in notes)


def test_sw_flat_pattern_dims(sw_svc, tmp_path):
    """展开图总宽/总高走原生 AddDimension2（规划层给出外轮廓边上的点），折弯说明放到规划位置。
    （零件建模的边线法兰另行实现，这里直接对规划出图。）"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir.resolve import resolve_part
    _, ad = sw_svc
    sm = {"name": "SMB", "part_no": "SM-01", "title": "钣金支架", "material": "SPCC", "category": "sheet_metal",
          "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 120, "height": 80}, "thickness": 2,
                   "flanges": [{"edge": "front", "length": 40}, {"edge": "back", "length": 40}]}}
    r = resolve_part(PartSpec.model_validate(sm))
    plan = plan_part_drawing(DrawingSpec.model_validate({"model": "SMB", "views": [
        {"type": "front"}, {"type": "top"}, {"type": "flat_pattern"}]}), r)
    plan.name = "SMB_DRW"
    out = tmp_path / "ws"
    out.mkdir(exist_ok=True)
    ad.build_drawing(plan, tmp_path / "smb.sldprt", out, r)
    log = _oplog(tmp_path, "SMB_DRW")
    flat = [r for r in log if r["op"] == "overall_dimension" and r["args"]["view"] == "flat_pattern"]
    assert len(flat) == 4 and all(r["ok"] and r["args"]["pts"] for r in flat)
    bends = [r for r in log if r["op"] == "leader_note" and r["args"]["ref"].startswith("bend")]
    assert len(bends) == 2 and all(r["args"].get("text_pos") for r in bends)


def test_sw_gear_part_and_drawing(sw_svc):
    """齿轮：渐开线齿廓折线草图拉伸；出图端面视图 + 全剖主视图 + 参数表，规则检查通过。"""
    from test_gear import GEAR
    svc, ad = sw_svc
    svc.change_begin("GR")
    svc.build(PartSpec.model_validate(GEAR))
    r = svc.build(DrawingSpec.model_validate({"model": "GR1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]
    calls = [c[0] for c in ad.sw.calls]
    assert "CreateSectionViewAt5" in calls and "InsertTableAnnotation2" in calls


def test_sw_broken_shaft_view(sw_svc, monkeypatch):
    """细长轴：主视图插入断裂线并 BreakView，规则检查通过。"""
    from test_broken_view import LS
    from cadmcp.adapters.solidworks import part_drawing_geometry

    svc, ad = sw_svc
    original = FakeMethod.__call__
    native_breaks = []

    def api(method, *args):
        result = original(method, *args)
        if method._name == "CreateDrawViewFromModelView3":
            view = result
            object.__setattr__(view, "Position", args[2:4])

            def outline():
                x, y = getattr(view.Position, "value", view.Position)
                return x - .1, y - .02, x + .1, y + .02

            object.__setattr__(view, "GetOutline", outline)
            object.__setattr__(view, "IsBroken", lambda: bool(native_breaks))
            object.__setattr__(view, "GetBreakLines", lambda: native_breaks)
        if method._name == "InsertBreak3":
            native_breaks.append(SimpleNamespace(Orientation=args[0], Style=args[3], GetPosition=lambda i: args[i + 1]))
        return result

    monkeypatch.setattr(FakeMethod, "__call__", api)
    monkeypatch.setattr(part_drawing_geometry, "project_model_points_mm", lambda ex, view, points: [
        (view.Position[0] * 1000 + (p[2] - 326) * view.ScaleDecimal, view.Position[1] * 1000) for p in points])
    svc.change_begin("LS")
    svc.build(PartSpec.model_validate(LS))
    r = svc.build(DrawingSpec.model_validate({"model": "LS1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]
    calls = [c[0] for c in ad.sw.calls]
    assert "InsertBreak3" in calls and "BreakView" in calls
    assert native_breaks[0].Orientation == 2 and native_breaks[0].Style == 3


def test_sw_sleeve_full_section(sw_svc):
    """套类：内孔切除 + 主视图原位全剖（CreateBreakOutSection），规则检查通过。"""
    from test_shaft_bores import SL
    svc, ad = sw_svc
    svc.change_begin("SL")
    svc.build(PartSpec.model_validate(SL))
    r = svc.build(DrawingSpec.model_validate({"model": "SL1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]
    assert "CreateBreakOutSection" in [c[0] for c in ad.sw.calls]
    depth, = r["drawing_pdf_inspection"]["shaft_bore_depth_print_checks"]
    assert (depth["ref"], depth["status"], depth["printed"]) == ("BORE2_depth", "verified", "8")


def test_sw_registered_shaft_updates_named_controls_and_rolls_back_on_incorrect_saved_body(sw_svc, monkeypatch):
    from scripts.win.accept_commercial import hollow_shaft_fixture

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    adapter.sw.GetDocumentDependencies2 = lambda *_: []
    svc.change_begin("SwRegisteredShaft")
    spec = PartSpec.model_validate(hollow_shaft_fixture("RegisteredSw"))
    regen = {"status": "ok", "errors": [], "warnings": []}
    original = {"length": 20.0, "bore": 10.0, "SeatLength": 20.0, "BoreDiameter": 10.0}
    fault = False

    def build(part, resolved, work):
        path = work / f"{part.name}.SLDPRT"
        path.write_text(json.dumps(original))
        return BuildResult(path, regen)

    def native_names(path):
        return [f"{name}@{path.name}" for name in ("ShaftL1@SK_Shaft", BORE_DIM)]

    def inspect(path):
        state = json.loads(path.read_bytes())
        return {"kind": "part", "dimensions": [{"name": name, "value": state[key]} for name, key in zip(native_names(path), ("length", "bore"))],
                "variables": [{"name": name, "value": state[name]} for name in ("SeatLength", "BoreDiameter")]}

    def apply(path, edits):
        state = json.loads(path.read_bytes())
        keys = dict(zip(native_names(path), ("length", "bore")))
        for edit in edits:
            state[keys.get(edit.name, edit.name)] = edit.value
        path.write_text(json.dumps(state))
        return {"regen": regen, "after": inspect(path), "native_file": str(path)}

    def read(path):
        state = json.loads(path.read_bytes())
        steps = [(state["length"], 25), (38, 36), (24, 20)]
        controls = {f"Shaft{symbol}{index}@SK_Shaft": f"Shaft{symbol}{index}@SK_Shaft@{path.name}"
                    for index in range(1, 4) for symbol in "LR"}
        controls[BORE_DIM] = native_names(path)[1]
        volume = sum(math.pi / 4 * length * (diameter ** 2 - state["bore"] ** 2) for length, diameter in steps)
        return {"kind": "part", "source": "cad", "file": str(path), "references": [], "shaft_steps": steps,
                "shaft_bore_mm": state["bore"], "shaft_controls": controls,
                "volume_mm3": volume - int(fault and state["length"] != original["length"])}

    monkeypatch.setattr(adapter, "build_part", build)
    monkeypatch.setattr(adapter, "inspect", inspect)
    monkeypatch.setattr(adapter, "apply_edits", apply)
    monkeypatch.setattr(adapter, "read_native", read)
    part = svc.build(spec)
    model = Path(part["file"])
    initial = model.read_bytes()
    updates = {"SeatLength": 23, "BoreDiameter": 12}
    preview = svc.set_parameters(spec.name, updates, dry_run=True, preserve_native=True)
    assert {row["name"]: row["value"] for row in preview["native_edits"]} == {**updates, **dict(zip(native_names(model), (23, 12)))}
    assert model.read_bytes() == initial
    fault = True
    with pytest.raises(CadError, match="saved shaft differs from the revised specification"):
        svc.set_parameters(spec.name, updates, preserve_native=True)
    assert model.read_bytes() == initial and svc.get_model(spec.name)["spec"]["parameters"] == spec.parameters
    fault = False
    revised = svc.set_parameters(spec.name, updates, preserve_native=True)
    assert revised["file"] == str(model) and revised["preserved_native"] and revised["applied"]
    assert svc.get_model(spec.name)["spec"]["parameters"] == updates


def test_sw_assembly_occurrences_read_transform_and_placement_status(sw_svc):
    from cadmcp.adapters.solidworks.executor import _assembly_transform_data
    from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate

    _, adapter = sw_svc
    expected = matmul(translate(100, 33, 10), rotate_xyz(15, -20, 30))
    native = {"assembly_state": {"occurrences": [
        (12, "shaft-2", "shaft.sldprt", "Default", 2, _assembly_transform_data(expected)[:13], False),
        (15, "shaft-3", "shaft.sldprt", "Default", 0, (), None),
    ]}}
    shaft, suppressed = adapter.assembly_occurrences(native)
    for actual, planned in zip(shaft.transform, expected, strict=True):
        assert actual == pytest.approx(planned)
    assert shaft.model == "shaft" and shaft.id == 12
    assert shaft.identity == ("shaft-2", "shaft.sldprt", "Default", 2, False)
    assert suppressed.transform is None and suppressed.identity[-2:] == (0, None)


def test_sw_moves_only_fixed_assembly_components_without_mates(sw_svc, monkeypatch):
    from cadmcp.adapters.solidworks.executor import OpFailed, _assembly_transform_data
    from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate

    _, adapter = sw_svc
    ex = adapter._executor()
    calls = []
    fixed, has_mate = True, False
    component = SimpleNamespace(GetID=lambda: 7, IsFixed=lambda: fixed, GetMates=lambda: [None] if has_mate else (),
                                Select4=lambda *_args: calls.append("select") or True, Transform2=None)

    def set_fixed(state):
        nonlocal fixed
        fixed = state
        calls.append(state)

    ex.model = SimpleNamespace(GetComponents=lambda _top: [component], ClearSelection2=lambda _clear: calls.append("clear"),
                               FixComponent=lambda: set_fixed(True), UnfixComponent=lambda: set_fixed(False))
    ex.math = SimpleNamespace(CreateTransform=lambda values: SimpleNamespace(ArrayData=values))
    monkeypatch.setattr(ex, "_qi", lambda obj, _interface: obj)
    target = matmul(translate(80, -30, 5), rotate_xyz(5, -15, 25))
    ex.op_move_fixed_occurrences({7: target}, check_only=True)
    assert not calls and component.Transform2 is None
    ex.op_move_fixed_occurrences({7: target})
    assert calls == ["clear", "select", False, "clear", "select", True, "clear"]
    assert fixed and component.Transform2.ArrayData == _assembly_transform_data(target)
    ex.op_move_fixed_occurrences({7: target}, verify_only=True)
    with pytest.raises(OpFailed, match="did not keep"):
        ex.op_move_fixed_occurrences({7: translate(80, 30, 5)}, verify_only=True)
    has_mate = True
    with pytest.raises(OpFailed, match="outside its planned coordinate links"):
        ex.op_move_fixed_occurrences({7: target}, check_only=True)


def test_sw_moves_fixed_anchor_and_leaves_coordinate_mates_to_the_solver(sw_svc, monkeypatch):
    from cadmcp.adapters.solidworks.executor import OpFailed, _assembly_transform_data
    from cadmcp.ir.assembly_resolve import translate

    _, adapter = sw_svc
    ex = adapter._executor()
    selected = None

    def select(component):
        nonlocal selected
        selected = component
        return True

    def component(native_id, fixed):
        row = SimpleNamespace(Name2=f"part-{native_id}", fixed=fixed, mates=[], GetID=lambda: native_id, Transform2=None)
        row.IsFixed = lambda: row.fixed
        row.GetMates = lambda: row.mates
        row.Select4 = lambda *_: select(row)
        return row

    anchor, follower, other = component(10, True), component(20, False), component(30, True)
    link = SimpleNamespace(Type=ex.c.swMateCOORDINATE, GetMateEntityCount=lambda: 2,
                           MateEntity=lambda i: SimpleNamespace(ReferenceComponent=(anchor, follower)[i]))
    anchor.mates.append(link)
    follower.mates.append(link)
    ex.model = SimpleNamespace(GetComponents=lambda _: [anchor, follower, other], ClearSelection2=lambda _: None,
                               FixComponent=lambda: setattr(selected, "fixed", True), UnfixComponent=lambda: setattr(selected, "fixed", False))
    make_transform = lambda m: SimpleNamespace(ArrayData=m)
    ex.math = SimpleNamespace(CreateTransform=make_transform)
    monkeypatch.setattr(ex, "_qi", lambda obj, _interface: obj)
    moves = {10: translate(0, 0, 50), 20: translate(0, 0, 62)}
    assert ex.op_move_fixed_occurrences(moves, followers={20: 10}, check_only=True) == {20: 10}
    with pytest.raises(OpFailed, match="outside its planned coordinate links"):
        ex.op_move_fixed_occurrences(moves, followers={20: 30}, check_only=True)
    ex.op_move_fixed_occurrences(moves, followers={20: 10})
    assert anchor.fixed and anchor.Transform2.ArrayData == _assembly_transform_data(moves[10])
    assert follower.Transform2 is None and follower.mates == [link]
    with pytest.raises(OpFailed, match="did not follow"):
        ex.op_move_fixed_occurrences(moves, followers={20: 10}, verify_only=True)
    follower.Transform2 = make_transform(_assembly_transform_data(moves[20]))
    ex.op_move_fixed_occurrences(moves, followers={20: 10}, verify_only=True)


def test_sw_controlled_shaft_checks_native_profile_and_through_bore_before_writing(sw_svc, monkeypatch):
    from scripts.win.accept_commercial import hollow_shaft_fixture

    svc, adapter = sw_svc
    dimensions = []
    properties = {}
    fault = None
    save_count = 0
    original_call = FakeMethod.__call__
    original_transform = SwExecutor._to_sketch

    def transform(ex, p):
        if ex.sketch_ctx.get("plane") == "Right Plane":
            return -p[2] * 0.001, p[1] * 0.001
        return original_transform(ex, p)

    def native_dimension(name):
        short = "@".join(name.split("@")[:2])
        control = next((dim for dim in dimensions if dim.Name == short.split("@")[0]), None)
        if control is not None:
            control.FullName = short + "@mock_shaft.SLDPRT"

            def set_value(value, configuration, names):
                control.SystemValue = value
                return 0

            control.SetSystemValue3 = set_value
        return control

    def actual_geometry():
        by_name = {dim.Name: dim.SystemValue for dim in dimensions}
        cyls = []
        z = 0.
        for i in range(1, 4):
            length, radius = by_name[f"ShaftL{i}"], by_name[f"ShaftR{i}"]
            cyls.append((z, z + length, radius))
            z += length
        bore = by_name["Hole1Diameter"] / 2
        volume = sum(math.pi * (r * r - bore * bore) * (hi - lo) for lo, hi, r in cyls)
        caps = [(0, z - 0.002 if fault == "blind" else z, bore)]
        return cyls + caps, volume

    def cylinder(low, high, radius):
        axis_offset = 0.001 if fault == "offset" else 0.
        surface = SimpleNamespace(IsPlane=lambda: False, IsCylinder=lambda: True,
                                  CylinderParams=[axis_offset, 0., low, 0., 0., 1., radius])
        edges = []
        for z in (low, high):
            circ = SimpleNamespace(IsCircle=lambda: True, CircleParams=[0., 0., z, 0., 0., 1., radius])
            edges.append(SimpleNamespace(GetCurve=lambda c=circ: c))
        return SimpleNamespace(GetSurface=lambda: surface, GetEdges=lambda: edges)

    def native(self, *args):
        nonlocal save_count
        if self._root is not adapter.sw:
            return original_call(self, *args)
        name = self._name
        if name == "CreateLine" or name == "CreateCenterLine":
            from fake_sw import _SketchItem

            a, b = _SketchItem(adapter.sw, *args[:2]), _SketchItem(adapter.sw, *args[3:5])
            line = _SketchItem(adapter.sw, 0., 0.)
            object.__setattr__(line, "GetStartPoint2", lambda: a)
            object.__setattr__(line, "GetEndPoint2", lambda: b)
            original_call(self, *args)
            return line
        if name in {"AddHorizontalDimension2", "AddVerticalDimension2", "AddDiameterDimension2"} and adapter.sw.sketch_selection:
            result = original_call(self, *args)
            dimensions.append(result.GetDimension2(0))
            return result
        if name == "Add3" and args[0] == MARKER:
            properties[MARKER] = args[2]
        if name == "GetNames" and self._path.endswith("CustomPropertyManager().GetNames"):
            return list(properties)
        if name == "Get6" and args[0] == MARKER:
            return (0, "", properties[MARKER], True, False)
        if name == "Parameter":
            return native_dimension(args[0])
        if name == "FeatureByName" and args[0] == "MP_End1" and len(dimensions) == 7:
            z = sum(dim.SystemValue for dim in dimensions if dim.Name.startswith("ShaftL"))
            frame = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, z - 0.003 if fault == "datum" else z]
            return SimpleNamespace(GetTypeName2=lambda: "RefPlane",
                                   GetSpecificFeature2=lambda: SimpleNamespace(Transform=SimpleNamespace(ArrayData=frame)))
        if name == "GetBodies2" and len(dimensions) == 7:
            faces = [cylinder(*span) for span in actual_geometry()[0]]
            return [SimpleNamespace(GetFaces=lambda: faces)]
        if name == "CreateMassProperty" and len(dimensions) == 7:
            volume = actual_geometry()[1]
            return SimpleNamespace(Mass=volume * 7850, Volume=volume)
        if name == "Save3":
            save_count += 1
        return original_call(self, *args)

    monkeypatch.setattr(SwExecutor, "_to_sketch", transform)
    monkeypatch.setattr(FakeMethod, "__call__", native)
    svc.change_begin("shaft_work")
    built = svc.build(PartSpec.model_validate(hollow_shaft_fixture("mock")))
    path = Path(built["file"])
    assert built["regen"]["status"] == "ok" and built["rules"]["passed"], built
    ops = json.loads(Path(built["regen"]["oplog"]).read_text(encoding="utf-8"))
    assert next(row for row in ops if row["op"] == "driving_shaft_profile")["result"] == {
        "length_controls": 3, "radius_controls": 3}
    assert next(row for row in ops if row["op"] == "shaft_end_plane")["result"] == {"feature": "MP_End1"}
    through = next(args for name, args in adapter.sw.calls if name == "FeatureCut4")
    assert through[3] == adapter.constants.swEndCondThroughAll

    def read():
        return svc.open_existing(str(path), native_readback=True)

    before = read()
    assert before["bbox_mm"] == pytest.approx([36, 36, 82])
    assert before["holes"][0]["depth_bounds_mm"] == pytest.approx([0, 82])
    assert before["end_datum_mm"] == pytest.approx(82)
    controls = before["shaft_controls"]
    assert set(controls) == {BORE_DIM} | {f"Shaft{kind}{i}@SK_Shaft" for kind in "LR" for i in range(1, 4)}
    # The generic SolidWorks stand-in has no persisted feature tree for absorbed
    # sketches. Expose the already measured native dimensions for edit preflight.
    inspection = {"kind": "part", "features": [], "equations": [], "variables": [], "properties": [], "references": []}

    def inspect(p):
        return {**inspection, "dimensions": [{"name": full, "value": native_dimension(short).SystemValue * 1000,
                                               "unit": "mm", "driven": False} for short, full in controls.items()]}

    monkeypatch.setattr(adapter, "inspect", inspect)
    modified = svc.edit_existing(path.name, [
        {"op": "set_dimension", "name": controls["ShaftL1@SK_Shaft"], "value": 25},
        {"op": "set_dimension", "name": controls["ShaftR2@SK_Shaft"], "value": 16},
        {"op": "set_dimension", "name": controls[BORE_DIM], "value": 12},
    ])
    assert modified["applied"] and save_count == 1, modified
    after = read()
    assert after["bbox_mm"] == pytest.approx([32, 32, 87])
    assert after["end_datum_mm"] == pytest.approx(87)
    assert after["holes"][0]["depth_bounds_mm"] == pytest.approx([0, 87])
    assert after["holes"][0]["diameter_mm"] == pytest.approx(12)
    spans = sorted(tuple(span["axial_bounds_mm"]) for span in after["shaft_surfaces"])
    for measured, expected in zip(spans, [(0, 25), (0, 87), (25, 63), (63, 87)], strict=True):
        assert measured == pytest.approx(expected)
    assert after["shaft_controls"] == controls

    fault = "blind"
    with pytest.raises(CadError, match="through bore differ"):
        read()
    fault = "offset"
    with pytest.raises(CadError, match="off-axis cylinder"):
        read()
    fault = "datum"
    with pytest.raises(CadError, match="no longer coincides"):
        read()
    fault = None
    archived = path.read_bytes()
    rejected = svc.edit_existing(path.name, [{"op": "set_dimension", "name": controls[BORE_DIM], "value": 19}])
    assert not rejected["applied"] and any("radial wall" in error for error in rejected["regen"]["errors"])
    assert save_count == 1 and path.read_bytes() == archived


def test_sw_managed_shaft_drawing_keeps_original_dimensions_and_current_fit(sw_svc, tmp_path, monkeypatch):
    from cadmcp.adapters.solidworks import shaft_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir.resolve import resolve_part
    from scripts.win.accept_commercial import hollow_shaft_fixture, require_solidworks_shaft_section

    _, adapter = sw_svc
    raw = hollow_shaft_fixture("socket")
    model = resolve_part(PartSpec.model_validate(raw))
    plan = plan_part_drawing(DrawingSpec(model=model.name, broken_view=False), model)
    plan.name = "socket_drawing"
    part = tmp_path / "shaft.SLDPRT"
    part.write_bytes(b"solid")
    metrics = {"bbox_mm": [36, 36, 82], "shaft_bore_mm": 10, "shaft_steps": [list(row) for row in model.shaft_steps]}
    source = SimpleNamespace(GetPathName=lambda: str(part))
    props, dimensions, lines = {}, [], []
    sheet = SimpleNamespace(GetName2=lambda: "Sheet1", GetDisplayDimensions=lambda: (), GetFirstNote=lambda: None, GetAnnotations=lambda: ())
    section_data = SimpleNamespace(Depth=0, AccessSelections=lambda *_: True, ReleaseSelectionAccess=lambda: None)
    section_feature = SimpleNamespace(GetDefinition=lambda: section_data, ModifyDefinition=lambda *_: True)
    has_section = False
    active_view = None
    fault = None
    saves = 0
    call = FakeMethod.__call__
    monkeypatch.setattr(shaft_drawing, "read_shaft", lambda ex, *, model: metrics if model is source else None)

    def annotation():
        return SimpleNamespace(Visible=1, Layer="", IsDangling=lambda: False, GetAttachedEntities3=lambda: [object(), object()],
                               GetType=lambda: adapter.constants.swDisplayDimension)

    def geometry(mode):
        length, radius = metrics["bbox_mm"][2], metrics["bbox_mm"][0] / 2
        bore = metrics["shaft_bore_mm"] / 2
        if mode == 1:
            upper = [(0, bore), (length - 5 if fault == "short-wall" else length, bore)]
            paths = [upper, [(0, -bore), (length, -bore)], [(0, 0), (0, -radius), (length, -radius),
                     (length, radius), (0, radius)]]
        else:
            paths = [[(6, -radius), (12, -bore - 1)], [(8, radius), (11, bore + 1)]]
            if fault == "hatch-void":
                paths.append([(31, -1), (32, 1)])
        scale = active_view.scale
        return [value for path in paths for value in (
            0, 0, 0, 0, 0, 0, 0, 0, len(path), *(coord for x, y in path for coord in (x * scale / 1000, y * scale / 1000, 0.)),
        )]

    def wrapped(method, *args):
        nonlocal active_view, has_section, saves
        if method._root is not adapter.sw:
            return call(method, *args)
        name = method._name
        if name == "CreateDrawViewFromModelView3":
            active_view = call(method, *args)
            for key, val in {
                "ReferencedDocument": source,
                "ScaleDecimal": plan.views[0].scale,
                "GetBreakOutSections": lambda: [section_feature] if has_section else [],
                "GetCenterLines": lambda: lines,
                "GetCenterLineSketch": lambda: SimpleNamespace(GetSketchSegments=lambda: [
                    SimpleNamespace(GetLength=lambda: (metrics["bbox_mm"][2] + 6) * active_view.scale / 1000)]),
                "GetPolylines7": lambda mode: ((), tuple(geometry(mode))),
                "GetFirstNote": lambda: None,
                "GetAnnotations": lambda: [dim.GetAnnotation() for dim in active_view.dimensions],
            }.items():
                object.__setattr__(active_view, key, val)
            return active_view
        if name == "GetViews" and active_view is not None:
            return ((sheet, active_view),)
        if name == "GetSheetNames":
            return ["Sheet1"]
        if name == "CreateBreakOutSection":
            has_section = True
            section_data.Depth = args[0]
        if name == "InsertCenterLine2":
            line = SimpleNamespace(GetAnnotation=annotation)
            lines.append(line)
            return line
        if name in {"AddHorizontalDimension2", "AddVerticalDimension2"} and adapter.sw.active_view is active_view:
            axis = 0 if name.startswith("AddHorizontal") else 1
            a, b = [selected[0][axis] for selected in adapter.sw.selection]
            native = SimpleNamespace(FullName=f"D{len(dimensions) + 1}@{active_view.Name}@{plan.name}.SLDDRW",
                                     SystemValue=abs(b - a) / active_view.scale,
                                     Tolerance=SimpleNamespace(Type=0))
            fields = {}
            display = SimpleNamespace(GetDimension2=lambda _: native, GetAnnotation=annotation,
                                       SetText=fields.__setitem__, GetText=lambda field: fields.get(field, ""),
                                       ShowDimensionValue=True, GetOverride=lambda: False, ShowParenthesis=False)
            active_view.dimensions.append(display)
            dimensions.append(native)
            return display
        if name == "Add3" and args[0] == shaft_drawing.RECIPE:
            props[args[0]] = args[2]
        if name == "GetNames" and method._path.endswith("CustomPropertyManager().GetNames"):
            return list(props)
        if name == "Get6" and args[0] == shaft_drawing.RECIPE:
            return (0, "", props[args[0]], True, False)
        if name == "Save3":
            saves += 1
        return call(method, *args)

    monkeypatch.setattr(FakeMethod, "__call__", wrapped)
    built = adapter.build_drawing(plan, part, tmp_path, model)
    path = built.path
    initial = adapter.read_native(path)
    assert initial["references"] == [str(part)]
    require_solidworks_shaft_section(initial, 20, 10, 0.015)
    assert initial["section"]["hatch_counts"] == [1, 1]
    recipe = json.loads(props[shaft_drawing.RECIPE])
    refs = lambda readback: {row["ref"]: row for row in readback["dimensions"]}
    assert refs(initial)["bore0_dia"]["suffix"] == "H7(+0.015/0)"
    assert refs(initial)["step1_len"]["reference"] is True
    assert initial["centerlines"][0]["line_length_mm"] == pytest.approx(88)
    assert recipe["dimensions"].keys() == {dim.ref for dim in plan.dims}

    metrics["shaft_steps"][0][0] = 25
    metrics["shaft_steps"][1][1] = 34
    metrics["shaft_bore_mm"] = 12
    metrics["bbox_mm"] = [34, 34, 87]
    for ref, value in {"step0_len": 25, "step1_dia": 34, "overall_z": 87, "bore0_dia": 12}.items():
        key = recipe["dimensions"][ref]["native"]
        next(dim for dim in dimensions if dim.FullName.startswith(key + "@")).SystemValue = value / 1000
    with pytest.raises(CadError, match="no longer cuts through the shaft axis"):
        adapter.export(path, "pdf", tmp_path / "outdated.pdf")
    refreshed = adapter.refresh(path, preload=[part])
    assert refreshed["status"] == "ok" and saves == 1, refreshed
    after = adapter.read_native(path)
    assert refs(after)["bore0_dia"]["suffix"] == "H7(+0.018/0)"
    assert refs(after)["bore0_dia"]["name"] == refs(initial)["bore0_dia"]["name"]
    assert refs(after)["overall_z"]["value_mm"] == pytest.approx(87)
    assert after["centerlines"][0]["line_length_mm"] == pytest.approx(93)
    assert section_data.Depth == pytest.approx(0.017)

    bore_id = recipe["dimensions"]["bore0_dia"]["native"]
    bore = next(display for display in active_view.dimensions if display.GetDimension2(0).FullName.startswith(bore_id + "@"))
    bore.SetText(2, "H7(+0.015/0)")
    with pytest.raises(CadError, match="stale fit text"):
        adapter.export(path, "pdf", tmp_path / "outdated.pdf")
    assert adapter.refresh(path, preload=[part])["status"] == "ok"

    other = tmp_path / "other" / part.name
    wrong_copy = adapter.refresh(path, preload=[other])
    assert wrong_copy["status"] == "errors" and "resolved a different copy" in wrong_copy["errors"][0]
    fault = "short-wall"
    rejected = adapter.refresh(path, preload=[part])
    assert rejected["status"] == "errors" and "full-length visible bore wall" in rejected["errors"][0]
    fault = "hatch-void"
    with pytest.raises(CadError, match="hatching crosses the bore"):
        adapter.read_native(path)
    assert saves == 2 and not (tmp_path / "outdated.pdf").exists()


def test_sw_shaft_geometry_reads_documented_polylines_and_explicit_com_output():
    from cadmcp.adapters.solidworks.executor import OpFailed
    from cadmcp.adapters.solidworks.shaft_drawing import _native_polylines, polylines

    straight = [0, 0, *([0] * 6), 2, 0., 0., 0., 0.02, 0., 0.]
    arc = [1, 12, *([0] * 12), *([0] * 6), 2, 0., 0., 0., 0.01, 0.005, 0.]
    expected = [((0., 0.), (20., 0.)), ((0., 0.), (10., 5.))]
    assert polylines(straight + arc) == expected
    assert polylines(straight + arc + [0.] * 37) == expected
    assert polylines([0.] * 37) == []
    with pytest.raises(OpFailed):
        polylines(straight + [0.] * 37 + [1.])
    with pytest.raises(OpFailed, match="incomplete drawing polyline"):
        polylines(straight + arc[:-1])

    def variant(flags, value):
        assert flags == 0x400C
        return SimpleNamespace(value=value)

    def get_polylines(mode, result):
        assert mode == 1
        result.value = tuple(straight + arc)
        return None

    ex = SimpleNamespace(win32=SimpleNamespace(VARIANT=variant), pythoncom=SimpleNamespace(VT_BYREF=0x4000, VT_VARIANT=12))
    assert _native_polylines(ex, SimpleNamespace(GetPolylines7=get_polylines), 1) == expected


def test_sw_sleeve_bore_datum(sw_svc):
    """套类精度：内孔基准 A、外圆跳动、内孔粗糙度走原生符号，规则检查无 G004。"""
    from test_shaft_bores import SL
    svc, ad = sw_svc
    svc.change_begin("SL")
    svc.build(PartSpec.model_validate({**SL, "auto_precision": True}))
    r = svc.build(DrawingSpec.model_validate({"model": "SL1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]
    calls = [c[0] for c in ad.sw.calls]
    assert "InsertDatumTag2" in calls or any("Datum" in c for c in calls)


def test_sw_shaft_end_holes(sw_svc):
    """轴端螺孔：底孔切除 + 内螺纹装饰线 + 引线标注，规则检查通过。"""
    from test_end_holes import SP
    svc, ad = sw_svc
    svc.change_begin("EH")
    svc.build(PartSpec.model_validate(SP))
    r = svc.build(DrawingSpec.model_validate({"model": "EH1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]
    assert "InsertCosmeticThread3" in [c[0] for c in ad.sw.calls]


def test_sw_sleeve_hub_keyway(sw_svc):
    """套类内键槽：键槽切除、左视图（*Back 转 180°）+ 槽宽/d+t2 + 孔径引线，规则检查通过。"""
    from test_shaft_bores import SL
    svc, ad = sw_svc
    spec = {**SL, "base": {**SL["base"], "bores": [{"diameter": 30, "tolerance": "H7", "keyway": True}]}}
    svc.change_begin("SLK")
    svc.build(PartSpec.model_validate(spec))
    r = svc.build(DrawingSpec.model_validate({"model": "SL1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]


def test_sw_grinding_undercut_detail(sw_svc):
    """越程槽：环槽切除 + 局部放大图（CreateDetailViewAt4）+ 放大图内尺寸，规则检查通过。"""
    from test_grinding_undercut import GR
    svc, ad = sw_svc
    svc.change_begin("GR")
    svc.build(PartSpec.model_validate(GR))
    r = svc.build(DrawingSpec.model_validate({"model": "GR1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]
    assert [c for c in ad.sw.calls if c[0] == "CreateDetailViewAt4"]


def test_sw_heat_treatment_chain_line(sw_svc):
    """局部淬火：视图草图粗点画线（SetLineStyle/SetLineWidth），规则检查通过。"""
    from test_heat_treatment import HT
    svc, ad = sw_svc
    svc.change_begin("HT")
    svc.build(PartSpec.model_validate(HT))
    r = svc.build(DrawingSpec.model_validate({"model": "HT1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]
    assert len([c for c in ad.sw.calls if c[0] == "SetLineStyle"]) == 2


def test_sw_hollow_shaft_keyway(sw_svc):
    """空心轴键槽：键槽切除（Top Plane 翻转）+ 原位全剖 + 断面图，规则检查通过。"""
    from test_shaft_bores import SL
    svc, ad = sw_svc
    spec = {**SL, "features": [{"feature": "keyway", "name": "KW", "step": 1, "length": 28}]}
    svc.change_begin("HK")
    svc.build(PartSpec.model_validate(spec))
    r = svc.build(DrawingSpec.model_validate({"model": "SL1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]


def test_sw_flange_holes(sw_svc):
    """端盖均布孔：分布圆切孔 + 左视图引线标注，规则检查通过。"""
    from test_flange_holes import EC
    svc, ad = sw_svc
    svc.change_begin("EC")
    svc.build(PartSpec.model_validate(EC))
    r = svc.build(DrawingSpec.model_validate({"model": "EC1", "title_block": {"designer": "AI"}}))
    assert r["rules"]["passed"], r["rules"]


def test_sw_shoulder_fillets(sw_svc):
    from test_shoulder_fillet import SF
    svc, ad = sw_svc
    svc.change_begin("SF")
    svc.build(PartSpec.model_validate(SF))
    assert [c for c in ad.sw.calls if c[0] == "FeatureFillet3"]


def test_sw_executor_cross_holes(sw_svc):
    from test_cross_holes import XS
    svc, ad = sw_svc
    svc.change_begin("XS")
    svc.build(PartSpec.model_validate(XS))
    svc.build(DrawingSpec.model_validate({"model": "XS1", "title_block": {"designer": "AI"}}))
    cuts = [c[1] for c in ad.sw.calls if c[0] == "FeatureCut4"]
    assert len(cuts) == 4  # 键槽 + 通孔两半 + 盲螺孔


def test_sw_recycles_owned_idle_worker_by_count_and_memory(monkeypatch):
    from types import SimpleNamespace

    ad = SolidWorksAdapter.__new__(SolidWorksAdapter)
    open_docs = []
    ad.sw = SimpleNamespace(GetDocumentCount=lambda: len(open_docs))
    restarts = []
    monkeypatch.setattr(ad, "_restart", lambda: (restarts.append(1), setattr(ad, "_builds", 0)))
    memory = [1000.0]
    monkeypatch.setattr(ad, "_process_memory_mb", lambda: memory[0])

    ad._recycle_if_needed()  # 默认（__new__ 构造、未配置）不回收
    assert not restarts

    ad.memory_hard_limit_mb = 10000
    ad.recycle_memory_mb, ad.recycle_every, ad._builds = 6000, 3, 2
    ad._recycle_if_needed()
    assert not restarts
    ad._builds = 3
    open_docs.append("drawing")  # 有文档开着时不动 SolidWorks
    ad._recycle_if_needed()
    assert not restarts
    open_docs.clear()
    ad._recycle_if_needed()
    assert restarts == [1] and ad._builds == 0

    memory[0] = 7000.0
    ad._recycle_if_needed()
    assert restarts == [1, 1]
    memory[0] = None  # 读不到内存时只按次数
    ad._recycle_if_needed()
    assert restarts == [1, 1]


@pytest.mark.parametrize("exit_completed", [True, False])
def test_capped_sw_worker_waits_for_normal_exit_before_reconnecting(monkeypatch, exit_completed):
    ad = SolidWorksAdapter.__new__(SolidWorksAdapter)
    events = []
    budget = SimpleNamespace(pid=42, stop=lambda: events.append("release"),
                             wait_for_exit=lambda timeout: events.append(("wait", timeout)) or exit_completed)

    def exit_app():
        assert ad._memory_budget is budget
        events.append("exit")

    ad._memory_budget = budget
    ad.sw = SimpleNamespace(GetProcessID=lambda: 42, GetDocumentCount=lambda: 0, CommandInProgress=False, ExitApp=exit_app)
    monkeypatch.setattr(ad, "_connect", lambda: events.append("connect"))

    if exit_completed:
        ad._restart()
        assert events == ["exit", ("wait", 15_000), "release", "connect"]
        assert ad._memory_recycles == 1
    else:
        with pytest.raises(CadError, match="did not exit normally"):
            ad._restart()
        assert events == ["exit", ("wait", 15_000)]
        assert ad._memory_budget is budget


def test_capped_sw_worker_leaves_an_existing_cad_process_alone(monkeypatch):
    from cadmcp.adapters.solidworks import adapter as sw_adapter, memory

    ad = SolidWorksAdapter.__new__(SolidWorksAdapter)
    ad.version = "2024"
    ad.memory_hard_limit_mb = 10240
    monkeypatch.setattr(memory, "available_memory_mb", lambda: {"available_ram_mb": 22000, "available_commit_mb": 38000})
    monkeypatch.setattr(memory, "cad_processes", lambda: {42: "sldworks.exe"})
    monkeypatch.setattr(sw_adapter, "_connect_application", lambda _version: pytest.fail("connected to a desktop process"))

    with pytest.raises(CadError, match="desktop CAD process is already running"):
        ad._connect()


@pytest.mark.parametrize("fault", [None, "missing", "changed", "unresolved", "closed", "pid"])
def test_sw_project_pdf_checks_live_references_without_reopening(sw_svc, tmp_path, monkeypatch, fault):
    from contextlib import nullcontext
    from unittest.mock import Mock

    _, adapter = sw_svc
    drawing = tmp_path / "one.SLDDRW"
    drawing.touch()
    part = tmp_path / "one.SLDPRT"
    out = tmp_path / "one.pdf"
    ex = Mock()
    ex.model.GetPathName.return_value = str(drawing)
    adapter.sw = Mock()
    adapter.sw._app.GetProcessID.return_value = 8 if fault == "pid" else 7
    adapter.sw.GetOpenDocumentByName.return_value = None if fault == "closed" else ex.model
    monkeypatch.setattr(adapter, "_project_pid", 7, raising=False)
    monkeypatch.setattr(adapter, "_open_documents", lambda: {})
    monkeypatch.setattr(adapter, "_unload_release_documents", lambda paths: None)
    opened = Mock(return_value=nullcontext(ex))
    monkeypatch.setattr(adapter, "_native_document", opened)
    valid = ([part], [])
    after = ([], []) if fault == "changed" else ([part], ["missing"]) if fault == "unresolved" else valid
    ex.native_references.side_effect = [([], []) if fault == "missing" else valid, after]
    if fault:
        with pytest.raises(CadError):
            adapter.export_working_pdf(drawing, out, (), {drawing: {part}})
    else:
        output, graph = adapter.export_working_pdf(drawing, out, (), {drawing: {part}})
        assert output == out and graph.loaded == {drawing: {part}}
    opened.assert_called_once_with(drawing)
    ex.op_open_document.assert_not_called()
    if fault in ("missing", "closed", "pid"):
        ex.export_copy.assert_not_called()
    else:
        ex.op_verify_shaft_drawing.assert_called_once_with()
        ex.op_verify_plate_drawing.assert_called_once_with()
        ex.export_copy.assert_called_once_with(out, "pdf")
        assert ex.native_references.call_count == 2


def test_slot_capture_workspace_digests_and_assembly_budget(sw_svc, tmp_path, monkeypatch):
    from cadmcp.changeset import _sha256
    from cadmcp.gateway import drawing_pool

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    source = tmp_path / "source"
    svc.policy.read_allow.append(source)
    part = _write_native_references(source / "rod.SLDPRT")
    plate = _write_native_references(source / "plate.SLDPRT")
    master = _write_native_references(source / "trial.SLDASM", part, plate)
    session = svc.change_begin("SlotObservation", [str(source)])
    work = Path(session["workspace"]) / "work"
    refs = [work / part.name, work / plate.name]
    calls = []
    def capture(path):
        calls.append(path)
        return dict(file=str(path), references=list(map(str, refs)), interferences=[], slot_observation={},
                    occurrences={r.stem: dict(file=str(r), configuration="A") for r in refs})
    monkeypatch.setattr(adapter, "measure_slot_observation", capture)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_commit_mb=8000))
    with pytest.raises(CadError, match="insufficient memory"):
        svc.interference(file=master.name, capture_slot_pose=True)
    assert not calls
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_commit_mb=12000))
    result = svc.interference(file=master.name, capture_slot_pose=True)
    assert calls == [work / master.name]
    assert result["slot_observation"]["parts"]["plate"] == dict(configuration="A", sha256=_sha256(refs[1]))


@pytest.mark.parametrize("dependency", ["Station.SLDASM", "Stock.SLDPRT"])
def test_sw_complete_import_checks_nested_part_before_rebinding(sw_svc, tmp_path, dependency):
    from cadmcp.errors import CAPABILITY_UNSUPPORTED

    svc, adapter = sw_svc
    source = tmp_path / "source"
    part = _write_native_references(source / "Plate.SLDPRT", source / dependency)
    root = _write_native_references(source / "Station.SLDASM", part)
    originals = {p: p.read_bytes() for p in (part, root)}
    svc.policy.read_allow.append(source)
    adapter.sw = _reference_com(lambda _: pytest.fail("must not rebind"))
    with pytest.raises(CadError) as exc:
        svc.change_begin("ExternalLinks", sources=[str(root)], include_references=True)
    assert exc.value.code == CAPABILITY_UNSUPPORTED
    assert exc.value.details["part"] == str(part)
    assert exc.value.details["references"][0]["saved_path"] == str(source / dependency)
    assert {p: p.read_bytes() for p in originals} == originals


@pytest.mark.parametrize("fault", [None, "missing", "reversed", "changed", "extra_sheet"])
def test_bilateral_print_before_publication(sw_svc, tmp_path, monkeypatch, fault):
    from contextlib import closing

    import pypdfium2 as pdfium
    from fake_pdf import add_pdf_balloon_text

    _, adapter = sw_svc
    ex = adapter._executor()
    ex.saved_path = tmp_path / "seat.SLDDRW"
    destination = ex.saved_path.with_suffix(".pdf")
    destination.write_bytes(b"prior PDF")
    ex.saved_path.write_bytes(b"prior drawing")
    events = []
    monkeypatch.setattr(ex, "op_close_document", lambda: events.append("close"))
    ex.sw = SimpleNamespace(GetOpenDocumentByName=lambda path: None)
    monkeypatch.setattr(ex, "op_open_document", lambda path, readonly: events.append(readonly))

    def save(path, *_):
        low, high = ("-0.03", "-0.05") if fault == "reversed" else ("-0.05", "-0.03")
        with closing(pdfium.PdfDocument.new()) as doc:
            with closing(doc.new_page(240, 240)) as page:
                if fault != "missing":
                    add_pdf_balloon_text(page, low, (32, 18.8))
                add_pdf_balloon_text(page, "40", (26, 20))
                add_pdf_balloon_text(page, "-0.02" if fault == "changed" else high, (32, 21.2))
                page.gen_content()
            if fault == "extra_sheet":
                doc.new_page(240, 240).close()
            doc.save(Path(path))
        return 0

    properties = SimpleNamespace(GetNames=lambda: ())
    ex.model = SimpleNamespace(SaveAs3=save, GetType=lambda: ex.c.swDocDRAWING,
                               Extension=SimpleNamespace(CustomPropertyManager=lambda _: properties))
    monkeypatch.setattr(ex, "drawing_hole_notes", lambda: [])

    def run(ops, out_dir, name):
        ex.saved_path.write_bytes(b"new drawing")
        ex.op_export(**ops[-1].args)
        return ex, {}

    limits = [dict(ref="Seat", nominal=40, lower=-.05, upper=-.03)]
    ops = [SimpleNamespace(op="export", args=dict(format="pdf", reopen_saved=True, required=True,
                                                 expected_deviations=limits))]
    monkeypatch.setattr(adapter, "_drawing_ops", lambda *args: ops)
    monkeypatch.setattr(adapter, "_run", run)

    def export():
        plan = SimpleNamespace(name="seat", model_kind="part")
        return adapter.build_drawing(plan, tmp_path / "seat.SLDPRT", tmp_path, SimpleNamespace(base_type="plate"))

    if fault:
        with pytest.raises(OpFailed, match="numeric deviation print validation"):
            export()
        assert destination.read_bytes() == b"prior PDF"
        assert ex.saved_path.read_bytes() == b"prior drawing"
    else:
        export()
        checks = ex.readback["drawing_pdf_inspection"]["deviation_print_checks"]
        assert checks["groups"][0]["refs"] == ["Seat"] and not checks["native_binding_verified"]
        assert destination.read_bytes().startswith(b"%PDF")
        assert events == ["close", True]


def test_sw_pilot_release_rechecks_saved_rim_before_commit_and_reexport(sw_svc, monkeypatch):
    from test_drill_walls import _model
    from cadmcp.detailing import pilot_note_plan

    svc, adapter = sw_svc
    svc.change_begin("PilotDrawing")
    regen = {"status": "ok", "errors": [], "warnings": []}
    monkeypatch.setattr(adapter, "build_part", lambda spec, model, work: BuildResult(
        _write_native_references(work / f"{spec.name}.SLDPRT"), regen))
    monkeypatch.setattr(adapter, "build_drawing", lambda plan, source, work, model: BuildResult(
        _write_native_references(work / f"{plan.name}.SLDDRW", source), regen,
        extra={"rendered": {"dim_refs": [dimension.ref for dimension in plan.dims]}}))
    part = svc.build(_model(True))
    drawing = svc.build(DrawingSpec(model=part["name"], sections=[], title_block={"designer": "AI"},
                                    views=[dict(type=v) for v in ("front", "back", "top")]))
    plan = svc.get_model(drawing["name"])["plan"]
    output = drawing_pdf_views(plan["sheet_size"], plan["views"])
    adapter.sw = _reference_com(lambda _: True)
    adapter.sw.GetMathUtility = lambda: None
    release = svc.policy.release_root / "PilotDrawing" / "A"
    rows = []

    def stamp(path, planned, refs):
        (path.parent / f"{planned.name}.pdf").write_bytes(output)
        pilot, = pilot_note_plan(planned)
        rows[:] = [dict(view="View1", view_role="back", name="Note1", text=pilot["text"],
                       printed=pilot["text"], fragments=[dict(text=pilot["text"])],
                       symbols=[dict(symbol="↧", status="verified") for _ in range(2)],
                       status="verified", layout_status="clear", leader_attached=True, leader_circle=pilot["rim"])]

    def export(source, fmt, target, root, references):
        target.write_bytes(output)
        return target

    monkeypatch.setattr(adapter, "stamp_release_drawing", stamp)
    monkeypatch.setattr(adapter, "export_published", export)
    monkeypatch.setattr(adapter, "read_saved_pilot_notes", lambda *a: [])
    monkeypatch.setattr("cadmcp.gateway.service.verify_hole_note_print", lambda path, notes, **kw: notes)
    sign_release(svc)
    with pytest.raises(CadError, match="side pilot"):
        svc.commit("A")
    assert not release.exists()
    monkeypatch.setattr(adapter, "read_saved_pilot_notes", lambda *a: rows)
    svc.commit("A")
    source = release / Path(drawing["file"]).name
    prior = Path(svc.export_release(str(source), "pdf")["file"])
    prior.write_bytes(b"keep")
    rows[0]["view_role"] = "front"
    with pytest.raises(CadError, match="side pilot"):
        svc.export_release(str(source), "pdf")
    assert prior.read_bytes() == b"keep"


@pytest.mark.parametrize("actual", ["", "技术要求\n允许投产", "技术要求\r\n禁止投产"])
def test_review_pdf_requires_planned_warning_before_publish(sw_svc, tmp_path, monkeypatch, actual):
    from cadmcp.adapters.solidworks import executor

    _, adapter = sw_svc
    ex = adapter._executor()
    ex.saved_path = tmp_path / "review.SLDDRW"
    props = SimpleNamespace(GetNames=lambda: ())
    ex.model = SimpleNamespace(SaveAs3=lambda *args: 1, GetType=lambda: ex.c.swDocDRAWING,
                               Extension=SimpleNamespace(CustomPropertyManager=lambda _: props))
    destination = tmp_path / "review.pdf"
    destination.write_bytes(b"prior PDF")
    monkeypatch.setattr(ex, "_print_drawing_pdf", lambda path: path.write_bytes(b"%PDF-1.7\n%%EOF\n"))
    monkeypatch.setattr(ex, "drawing_technical_notes", lambda: [dict(page=1, text=actual)] if actual else [])
    monkeypatch.setattr(executor, "verify_technical_note_print",
                        lambda path, notes: [dict(row, status="verified") for row in notes])
    args = dict(inspect_notes=True, expected_notes=["技术要求", "禁止投产"])
    if "禁止投产" in actual:
        ex.export_copy(destination, "pdf", **args)
        assert destination.read_bytes().startswith(b"%PDF")
    else:
        with pytest.raises(OpFailed, match="technical note"):
            ex.export_copy(destination, "pdf", **args)
        assert destination.read_bytes() == b"prior PDF"


def test_pair_capture_bound_to_files_and_memory(sw_svc, tmp_path, monkeypatch):
    from cadmcp.changeset import _sha256
    from cadmcp.gateway import drawing_pool
    from cadmcp.ir.assembly_resolve import identity
    from cadmcp.pair_regions import PairSnapshot

    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    source = tmp_path / "source"
    svc.policy.read_allow.append(source)
    part = _write_native_references(source / "body.SLDPRT")
    cover = _write_native_references(source / "cover.SLDPRT")
    master = _write_native_references(source / "trial.SLDASM", part, cover)
    session = svc.change_begin("PairCapture", [str(source)])
    work = Path(session["workspace"]) / "work"
    refs = [work / part.name, work / cover.name]
    adapter.sw.GetDocumentCount = lambda: 0
    pair = ("body-1", "cover-1")
    tree = {key: dict(file=str(path), configuration="A", pose=identity(), extrema_mm=[0, 1]*3)
            for key, path in zip(pair, refs)}
    calls = []

    def capture(path, names):
        calls.append(names)
        return dict(file=str(path), references=list(map(str, refs)), interferences=[],
                    unconfirmed_interferences=[], pair_tree=tree)

    monkeypatch.setattr(adapter, "measure_pair_regions", capture)
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_commit_mb=100))
    with pytest.raises(CadError, match="insufficient memory"):
        svc.interference(file=master.name, capture_pair=pair)
    assert not calls
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_commit_mb=64000))
    with pytest.raises(CadError, match="pair capture"):
        svc.interference(file=master.name, capture_pair=pair, capture_slot_pose=True)
    adapter.sw.GetDocumentCount = lambda: 1
    with pytest.raises(CadError, match="idle SolidWorks"):
        svc.interference(file=master.name, capture_pair=pair)
    adapter.sw.GetDocumentCount = lambda: 0
    result = svc.interference(file=master.name, capture_pair=pair)
    snap = PairSnapshot.model_validate(result["pair_snapshot"])
    assert snap.anchor.sha256 == _sha256(refs[0]) and snap.mate.sha256 == _sha256(refs[1])
    assert snap.report["count"] == 0 and "pair_tree" not in snap.report
    assert calls == [pair]
    tree["body-1"]["file"] = str(part)
    with pytest.raises(CadError, match="unverified pair reference"):
        svc.interference(file=master.name, capture_pair=pair)


def test_sw_imported_assembly_and_pdf_without_native_drawing_need_check_and_signature(sw_svc, tmp_path):
    svc, ad = sw_svc
    src = tmp_path / "source"
    part = _write_native_references(src / "base" / "plate.SLDPRT")
    _write_native_references(src / "fixture.SLDASM", part)
    (src / "fixture.pdf").write_bytes(b"%PDF-1.4 drawing exported elsewhere")
    svc.policy.read_allow.append(src)
    ad.sw = _reference_com(lambda _owner: True)
    svc.change_begin("Copied", sources=[str(src)])
    with pytest.raises(CadError, match="没有做过实体干涉检查"):
        svc.commit("A")
    ad.measure_edit_interference = lambda path, preload: {
        "file": str(path), "references": _native_references(path), "interferences": []}
    svc.interference(file=str(svc._session().work / "fixture.SLDASM"))
    with pytest.raises(CadError, match="图纸签署门"):
        svc.commit("A")


@pytest.mark.parametrize("where", ["library", "other_session"])
def test_sw_external_references_are_signed_with_hashes_and_cannot_borrow_other_sessions(sw_svc, tmp_path, where):
    svc, ad = sw_svc
    ad.sw = _reference_com(lambda _owner: True)
    library = _write_native_references(tmp_path / "library" / "shim.SLDPRT")
    svc.policy.read_allow.append(library.parent)
    other = svc.change_begin("Other")
    trial = _write_native_references(Path(other["workspace"]) / "work" / "trial.SLDPRT")
    src = tmp_path / "source"
    target = library if where == "library" else trial
    _write_native_references(src / "fixture.SLDASM", target)
    svc.policy.read_allow.append(src)
    svc.change_begin("Borrow", sources=[str(src)])
    ad.measure_edit_interference = lambda path, preload: {"file": str(path), "references": [], "interferences": []}
    s = svc._session()
    svc.interference(file=str(s.work / "fixture.SLDASM"))
    if where == "other_session":
        with pytest.raises(CadError, match="其他会话"):
            svc.commit("A")
        return
    assert release_gates.external_files(s, ad) == {str(library): _sha256(library)}
    sign_release(svc)
    library.write_bytes(library.read_bytes() + b"\n")
    with pytest.raises(CadError, match="图纸签署门"):
        svc.commit("A")


def _plain_part(name="Good", thickness=10):
    return PartSpec.model_validate(dict(name=name, part_no=name + "-1", title="件", material="AL6061", base=dict(
        type="extrude", thickness=thickness, profile=dict(shape="rect", width=40, height=30))))


def test_sw_pure_part_with_failed_build_and_refresh_releases_without_signature(sw_svc, monkeypatch):
    svc, adapter = sw_svc
    svc.change_begin("PurePart")
    svc.build(_plain_part())
    work = svc._session().work
    real = adapter._executor

    def failing():
        executor = real()

        def fail(**_):
            raise RuntimeError("save failed")

        executor.op_save_document = executor.op_save_as = fail
        return executor

    monkeypatch.setattr(adapter, "_executor", failing)
    with pytest.raises(CadError) as error:
        svc.build(_plain_part("Bad"))
    assert not (work / "Bad.oplog.json").exists()  # 失败记录移出工作区
    assert (svc._session().out / "failed-logs" / "Bad.oplog.json").is_file()
    assert "failed-logs" in error.value.hint
    monkeypatch.setattr(adapter, "_executor", real)
    adapter.refresh(work / "Good.SLDPRT")
    assert svc.commit("A")["drawing_signoff"]["status"] == "unsigned"


def test_sw_rewritten_operation_log_is_refused(sw_svc):
    svc, _ = sw_svc
    svc.change_begin("PurePart")
    svc.build(_plain_part())
    (svc._session().work / "Good.oplog.json").write_text("[]", encoding="utf-8")
    with pytest.raises(CadError, match="平台写出的文件被改过"):
        svc.commit("A")


def test_sw_delivered_parts_stay_foreign_in_later_revisions(sw_svc, monkeypatch):
    svc, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)

    def build_part(spec, resolved, work):
        file = _write_native_references(work / f"{spec.name}.SLDPRT")
        return BuildResult(file, dict(status="ok", errors=[], warnings=[]))

    def read(file, references=()):
        return dict(kind="part", source="cad", file=str(file), references=[], bbox_mm=[40, 30, 10],
                    volume_mm3=12000.)

    monkeypatch.setattr(adapter, "build_part", build_part)
    monkeypatch.setattr(adapter, "read_cold_native", read)
    monkeypatch.setattr(adapter, "read_native", read, raising=False)
    svc.change_begin("Delivered")
    svc.build(_plain_part())
    svc.commit("A")
    packed = svc.pack_release("Delivered", "A")["directory"]
    incoming = shutil.copytree(packed, Path(packed).with_name("incoming"))
    received = svc.receive_delivery(str(incoming))
    svc.change_begin("Delivered", base_delivery=received["directory"])
    sign_release(svc)
    svc.commit("B")
    svc.change_begin("Delivered", base_revision="B")
    assert release_gates.imported(svc, svc._session(), adapter) == ["Good.SLDPRT"]
