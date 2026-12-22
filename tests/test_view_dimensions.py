"""Independently check CAD association, planned locations, and visible PDF numbers."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import anyio
import pypdfium2 as pdfium
import pytest
from fake_pdf import add_pdf_balloon_text
from legacy import write_legacy
from pydantic import ValidationError

from cadmcp.pdf_delivery import MM_PER_POINT
from cadmcp.view_dimensions import ViewDimensionCheck, verify_view_dimensions


def test_read_dimensions_uses_tab_order_and_rejects_custom_units(monkeypatch):
    from cadmcp.adapters.solidworks.executor import OpFailed
    from cadmcp.adapters.solidworks.view_dimensions import read

    sheet = SimpleNamespace(GetName=lambda: "One", GetSize=lambda: (0, .297, .21))
    data = SimpleNamespace(GetTextCount=lambda: 1, GetTextAtIndex=lambda i: "6",
                           GetTextPositionAtIndex=lambda i: (.03, .05, 0), GetTextAngleAtIndex=lambda i: 0,
                           GetTextHeightAtIndex=lambda i: .003)
    display = SimpleNamespace(GetAnnotation=lambda: SimpleNamespace(Layer=""), GetUseDocUnits=lambda: True,
                              GetDisplayData=lambda: data)
    view = SimpleNamespace(Name="Side", ReferencedConfiguration="Default", GetDisplayDimensions=lambda: [display],
                           ReferencedDocument=SimpleNamespace(GetPathName=lambda: "part.sldprt"))
    groups = [[SimpleNamespace(GetName2=lambda: "Two"), view], [SimpleNamespace(GetName2=lambda: "One"), view]]

    def activate(name):
        sheet.GetName = lambda: name
        return True

    drawing = SimpleNamespace(GetViews=lambda: groups, GetSheetNames=lambda: ["One", "Two"],
                              GetCurrentSheet=lambda: sheet, ActivateSheet=activate)
    ex = SimpleNamespace(_qi=lambda obj, kind: obj, model=drawing, _drawing_length_to_mm=lambda: 1,
                         _native_view_dimension=lambda *args: {"name": "D1"})
    measured, = read(ex, [("Two", "Side")])["views"]
    assert sheet.GetName() == "One"
    assert measured["dimensions"][0]["print_nominal"]["page"] == measured["page"] == 2
    display.GetUseDocUnits = lambda: False
    with pytest.raises(OpFailed, match="custom-unit"):
        read(ex, [("Two", "Side")])
    assert [v["dimensions"] for v in read(ex, None)["views"]] == [[{"status": "unsupported"}]] * 2
    assert all(v["model_projection"] is None for v in read(ex, None)["views"])
    monkeypatch.setattr("cadmcp.adapters.solidworks.view_dimensions.project_model_points_mm",
                        lambda ex, view, pts: [(10 + x/2, 20 - y/2) for x, y, z in pts])
    projection = read(ex, None)["views"][0]["model_projection"]
    assert projection["origin_mm"] == (10, 20)
    assert projection["axes_xy_per_mm"] == [[.5, 0], [0, -.5], [0, 0]]


def _plan():
    return ViewDimensionCheck(views=[
        dict(sheet="Sheet1", view=name, model="Bracket.mprt", configuration="Default",
             dimensions=[dict(value_mm=value, region_mm=[x - 4, 45, x + 6, 55])])
        for name, x, value in [("A", 30, 6), ("B", 70, 7)]])


def _data(model):
    views = []
    for name, x, value in [("A", 30, 6), ("B", 70, 7)]:
        nominal = dict(page=1, text=str(value), anchor_mm=[x, 51], angle_rad=0, height_mm=3.5)
        dim = dict(name="D1", kind="linear", nominal=True, associative=True, value_mm=value, print_nominal=nominal)
        views.append(dict(page=1, sheet="Sheet1", view=name, model=str(model), configuration="Default", dimensions=[dim]))
    return dict(sizes_mm=[[100, 100]], views=views)


def _pdf(path, values=("6", "7"), *, visible=True, duplicate=False, rotate=0):
    with closing(pdfium.PdfDocument.new()) as document, closing(document.new_page(100 / MM_PER_POINT, 100 / MM_PER_POINT)) as page:
        for x, text in zip((30, 70), values, strict=True):
            if text:
                center = (x + len(text) * 8 * .28 * MM_PER_POINT, 50 + 8 * .34 * MM_PER_POINT)
                add_pdf_balloon_text(page, text, center, visible=visible or x == 70)
                if duplicate and x == 30:
                    add_pdf_balloon_text(page, text, center)
        page.set_rotation(rotate)
        page.gen_content()
        document.save(path)


def _verify(path, plan, data):
    return verify_view_dimensions(path, plan, {"Bracket.mprt": path.parent / "Bracket.mprt"}, data)


def test_native_chamfer_uses_both_parameters_and_preserves_display_text():
    from cadmcp.adapters.solidworks.view_dimensions import _chamfer
    from math import pi

    drawing = SimpleNamespace(GetSheetNames=lambda: ["A"])
    text = SimpleNamespace(GetTextCount=lambda: 1, GetTextAtIndex=lambda i: "4-C1",
                           GetTextPositionAtIndex=lambda i: (.02, .07, 0), GetTextAngleAtIndex=lambda i: 0,
                           GetTextHeightAtIndex=lambda i: .003)
    ex = SimpleNamespace(_qi=lambda x, _: x, _drawing_length_to_mm=lambda: 1,
                         _native_annotation_visible=lambda a: True, _native_annotation_targets=lambda a: (),
                         _k=lambda k, i: i)
    dim = SimpleNamespace(SystemValue=pi/4, GetSystemChamferValues=lambda *_: (True, .001, pi/4),
                          ReferencePoints=(), FullName="RD5", Tolerance=SimpleNamespace(Type=0))
    ann = SimpleNamespace(GetName=lambda: "RD5", Layer="", IsDangling=lambda: True)
    display = SimpleNamespace(GetDimension2=lambda i: dim, GetUseDocUnits=lambda: True, GetText=lambda i: "4-",
                              ShowDimensionValue=True, GetOverride=lambda: False, GetDisplayData=lambda: text)

    def measure():
        return _chamfer(ex, display, ann, SimpleNamespace(Name="V"), drawing, "A")

    row = measure()
    assert row["value_mm"] == 1 and row["angle_deg"] == 45 and row["nominal"]
    assert not row["associative"] and row["dangling"]
    assert row["print_nominal"]["text"] == "4-C1" and row["print_nominal"]["anchor_mm"] == [20, 70]
    display.GetUseDocUnits = lambda: False
    assert not measure()["nominal"]
    display.GetUseDocUnits = lambda: True
    dim.Tolerance.Type = 1
    assert not measure()["nominal"]
    dim.GetSystemChamferValues = lambda *_: (False, .001, pi/4)
    with pytest.raises(ValueError):
        measure()


def _chamfers(path, *, span=5, text="2-C1"):
    _pdf(path, values=(text, "7"))
    data = _data(path.parent / "Bracket.mprt")
    v = data["views"][0]
    del data["views"][1:]
    a, b = (0, 1, 0), (1, 0, 0)
    c, d = (9, 0, 0), (10, 1, 0)
    lines = [(b, a), (c, d), (a, (0, 7, 0)), (c, b), (d, (10, 7, 0))]
    v.update(profile_lines_mm=lines, chamfer_faces=[])
    for i, (p, q) in enumerate(lines[:2]):
        r, s = [(*pt[:2], 5) for pt in (p, q)]
        v["chamfer_faces"].append(dict(line_index=i, kind="plane", area_mm2=5*2**.5,
                                        lines=[(s, r), (p, r), (s, q), (p, q)]))
    dim = v["dimensions"][0]
    dim.update(kind="chamfer", prefix="2-", value_mm=1, angle_deg=45, dangling=False,
               attachments_mm=[lines[3], lines[0]], model_reference_mm=(a, b))
    dim["print_nominal"]["text"] = "2-C1"
    v["dimensions"].append(dict(kind="ordinate", name="RD2"))
    plan = dict(views=[dict(sheet="Sheet1", view="A", model="Bracket.mprt", configuration="Default",
                            scope="chamfers", dimensions=[dict(value_mm=1, region_mm=[27, 45, 41, 55],
                            chamfer_edges_mm=[(a, b), (d, c)], chamfer_span_mm=span)])])
    return plan, data


@pytest.mark.parametrize("span", [None, 5])
def test_chamfer_print_binds_count_to_visible_corners_and_optional_faces(tmp_path, span):
    path = tmp_path / "check.pdf"
    plan, data = _chamfers(path, span=span)
    if not span:
        del data["views"][0]["chamfer_faces"]
    result = _verify(path, ViewDimensionCheck.model_validate(plan), data)
    check, = result["view_dimension_checks"]
    assert check["printed"] == "2-C1" and check["visible_count"] == 2 and check["attached_index"] == 0
    assert check["span_verified"] == bool(span)
    assert result["excluded_dimensions"] == [dict(sheet="Sheet1", view="A", name="RD2", kind="ordinate")]


@pytest.mark.parametrize("change", [
    "prefix", "quantity", "angle", "native_size", "printed_size", "override", "dangling", "wrong_attach",
    "ref", "duplicate", "missing", "side", "span", "direction", "area", "missing_face", "extra_face",
    "trimmed", "curved", "wrong_plane", "unsupported", "extra", "no_profile", "missing_leg",
    "wrong_legs", "repeat", "bad_scope", "pdf_quantity", "pdf_size",
])
def test_chamfer_mismatch_blocks_export(tmp_path, change):
    path = tmp_path / "check.pdf"
    labels = {"pdf_quantity": "3-C1", "pdf_size": "2-C2"}
    plan, data = _chamfers(path, text=labels.get(change, "2-C1"))
    view = data["views"][0]
    dim = view["dimensions"][0]
    lines = view["profile_lines_mm"]
    faces = view["chamfer_faces"]
    target = plan["views"][0]["dimensions"][0]
    edits = dict(prefix=dict(prefix="3-"), angle=dict(angle_deg=44), native_size=dict(value_mm=1.01),
                 override=dict(nominal=False), dangling=dict(dangling=True), ref=dict(model_reference_mm=lines[1]),
                 wrong_attach=dict(attachments_mm=[lines[0], lines[4]]))
    if change in edits:
        dim.update(edits[change])
    elif change == "quantity":
        target["chamfer_edges_mm"].pop()
    elif change == "printed_size":
        dim["print_nominal"]["text"] = "2-C2"
    elif change == "duplicate":
        lines.append(lines[1][::-1])
    elif change == "missing":
        lines.pop(1)
    elif change == "side":
        lines.pop()
    elif change == "span":
        target["chamfer_span_mm"] = 4
    elif change == "direction":
        target["chamfer_span_mm"] = -5
    elif change == "area":
        faces[1]["area_mm2"] = 5.
    elif change == "missing_face":
        faces.pop()
    elif change == "extra_face":
        faces.append(faces[1])
    elif change == "trimmed":
        faces[1]["lines"].pop()
    elif change == "curved":
        faces[1]["kind"] = "cylinder"
    elif change == "wrong_plane":
        target["chamfer_edges_mm"][1] = [(9, 0, 1), (10, 1, 1)]
    elif change == "unsupported":
        view["dimensions"][0] = dict(kind="chamfer", name="RD5", status="unsupported")
    elif change == "extra":
        view["dimensions"].append(dim)
    elif change == "no_profile":
        view["profile_lines_mm"] = None
    elif change == "missing_leg":
        target["chamfer_edges_mm"] = None
    elif change == "wrong_legs":
        target["chamfer_edges_mm"][0] = [(0, 1, 0), (2, 0, 0)]
    elif change == "repeat":
        target["chamfer_edges_mm"][1] = lines[0]
    elif change == "bad_scope":
        plan["views"][0]["scope"] = "ordinates"
    else:
        assert change in labels
    with pytest.raises(ValueError):
        _verify(path, ViewDimensionCheck.model_validate(plan), data)


@pytest.mark.parametrize("options", [
    dict(values=("7", "6")), dict(values=("6", "")), dict(values=("60", "7")), dict(duplicate=True),
    dict(visible=False), dict(rotate=90), dict(values=("6.0", "7")),
])
def test_printed_numbers_must_be_unique_visible_and_in_position(tmp_path, options):
    path = tmp_path / "check.pdf"
    _pdf(path, **options)
    with pytest.raises(ValueError):
        _verify(path, _plan(), _data(tmp_path / "Bracket.mprt"))


@pytest.mark.parametrize("change", [
    "missing", "duplicate", "model", "configuration", "sheet", "page", "value", "position", "text", "detached",
    "override", "kind", "empty", "extra", "unmeasured", "bounds", "paper", "reused", "ambiguous",
])
def test_native_view_or_plan_disagrees(tmp_path, change):
    path = tmp_path / "check.pdf"
    _pdf(path)
    plan = _plan()
    data = _data(tmp_path / "Bracket.mprt")
    view = data["views"][0]
    dim, = view["dimensions"]
    nominal = dim["print_nominal"]
    if change == "missing":
        data["views"].pop()
    elif change == "duplicate":
        data["views"].append(view)
    elif change in {"model", "configuration", "sheet"}:
        view[change] = "other"
    elif change == "page":
        view["page"] = 2
    elif change == "value":
        dim["value_mm"] = 6.001
    elif change == "position":
        nominal["anchor_mm"][0] = 70
    elif change == "text":
        nominal["text"] = "7"
    elif change == "detached":
        dim["associative"] = False
    elif change == "override":
        dim["nominal"] = False
    elif change == "kind":
        dim["kind"] = "diameter"
    elif change == "empty":
        view["dimensions"].clear()
    elif change == "extra":
        view["dimensions"].append(dim)
    elif change == "unmeasured":
        dim.pop("print_nominal")
    elif change == "bounds":
        plan.views[0].dimensions[0].region_mm[2] = 30.1
    elif change == "paper":
        data["sizes_mm"] = [[100, 100]] * 2
    elif change == "reused":
        plan.views[1].dimensions = [plan.views[0].dimensions[0].model_copy(deep=True)]
        data["views"][1]["dimensions"] = [dim]
    elif change == "ambiguous":
        plan.views[0].dimensions *= 2
        view["dimensions"].append(dict(dim, name="D2"))
    with pytest.raises(ValueError):
        _verify(path, plan, data)


def test_reject_invalid_print_plans():
    first = _plan().views[0].model_dump()
    for views in ([], [first, first], [dict(first, dimensions=[])], [dict(first, configuration=" ")],
                  [dict(first, dimensions=[dict(value_mm=True, region_mm=[1, 1, 3, 4])])],
                  [dict(first, dimensions=[dict(value_mm=6, region_mm=[3, 1, 2, 4])])]):
        with pytest.raises(ValidationError):
            ViewDimensionCheck(views=views)


def test_title_text_must_fit_without_crossing_into_other_cells(tmp_path):
    from fake_pdf import draw_bom_pdf
    from cadmcp.pdf_delivery import inspect_title_block_print

    left, right = (42, 10, 55, 18), (55, 10, 71, 18)
    cells = [dict(page=1, property="Date", text="12/12", bounds_mm=left),
             dict(page=1, property="Weight", text="Mass", bounds_mm=right)]
    src = tmp_path / "title.pdf"
    draw_bom_pdf(src, table_cells=((left, None), (right, "Mass")), sheet_size=(100, 100))
    plan = ViewDimensionCheck(views=_plan().views, title_cells=cells)
    data = _data(tmp_path / "Bracket.mprt")
    for name, center in [("overflow", 54), ("inside", 48)]:
        path = tmp_path / f"{name}.pdf"
        with closing(pdfium.PdfDocument(src)) as doc, closing(doc[0]) as page:
            add_pdf_balloon_text(page, "12/12", (center, 14))
            for x, label in ((30, "6"), (70, "7")):
                add_pdf_balloon_text(page, label, (x + 8 * .28 * MM_PER_POINT, 50 + 8 * .34 * MM_PER_POINT))
            page.gen_content()
            doc.save(path)
        if name == "overflow":
            with pytest.raises(ValueError, match="text crosses"):
                _verify(path, plan, data)
            a, b = inspect_title_block_print(path, cells)
            assert a["status"] == b["status"] == "mismatch"
            assert b["printed"] == "Mass" and b["crossing_text"][0]["text"] == "12/12"
        else:
            checks = _verify(path, plan, data)["title_cell_checks"]
            assert [row["printed"] for row in checks] == ["12/12", "Mass"]
            assert all(row["pdf_minimum_clearance_mm"] > 0 for row in checks)
    for bad in ([cells[0], cells[0]], [dict(cells[0], bounds_mm=[12, 10, 11, 18])]):
        with pytest.raises(ValidationError):
            ViewDimensionCheck(views=_plan().views, title_cells=bad)


def test_verified_export_preserves_last_pdf_on_failure(svc, tmp_path, monkeypatch):
    from cadmcp.gateway.server import init

    src = write_legacy(tmp_path / "designs" / "OLD")
    svc.policy.read_allow.append((tmp_path / "designs").resolve())
    svc.change_begin("OLD", sources=[str(src)])
    adapter = svc.targets[svc._session().target_id].adapter
    server = init(svc)
    mode = "pass"

    def export(drawing, staged, selected):
        assert selected == [("Sheet1", "A"), ("Sheet1", "B")]
        _pdf(staged, ("7", "6") if mode == "swapped" else ("6", "7"))
        model = drawing.with_suffix(".mprt")
        if mode == "changed":
            model.write_bytes(b"changed")
        return _data(model)

    async def run():
        nonlocal mode

        async def discover():
            response = await server.call_tool("cad_inspect_existing", {"file": "Bracket.mdrw", "view_layout": True})
            return response.structured_content

        assert not (await discover())["ok"]
        monkeypatch.setattr(adapter, "inspect_with_view_layout", lambda p: {"kind": "drawing",
                            "view_layout": _data(p.with_suffix(".mprt"))}, raising=False)
        assert (await discover())["view_layout"]["views"][1]["view"] == "B"

        async def check(fmt="pdf", plan=None, file="Bracket.mdrw"):
            response = await server.call_tool("cad_doc_export", {
                "file": file, "format": fmt, "view_dimensions": (plan or _plan()).model_dump()})
            return response.structured_content

        assert not (await check())["ok"]
        monkeypatch.setattr(adapter, "export_with_view_dimensions", export, raising=False)
        assert not (await check("step"))["ok"]
        bad = _plan()
        bad.views[0].model = "../missing.mprt"
        assert not (await check(plan=bad))["ok"]
        result = await check()
        assert result["ok"], result
        evidence = result["pdf_inspection"]
        assert [c["printed"] for c in evidence["view_dimension_checks"]] == ["6", "7"]
        assert len(evidence["input_sha256"]) == 2
        path = Path(result["file"])
        original = path.read_bytes()
        work = svc._session().work
        for suffix in ("mdrw", "mprt"):
            (work / f"Bracket.02.{suffix}").write_bytes((work / f"Bracket.{suffix}").read_bytes())
        variant = _plan()
        for view in variant.views:
            view.model = "Bracket.02.mprt"
        other = await check(plan=variant, file="Bracket.02.mdrw")
        assert Path(other["file"]).name == "Bracket.02.pdf"
        for mode in ("swapped", "changed"):
            error = await check()
            assert not error["ok"], error
            assert path.read_bytes() == original

    anyio.run(run)
