from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks import sheet_format, title_metadata
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.gateway import server
from cadmcp.ir import DrawingSpec
from inspection_stand import project
import retired_entries as retired


def test_title_replay_skips_unlinked_geometry_but_preserves_duplicate_candidates(monkeypatch):
    opened = []

    def note(link, text):
        def annotation():
            opened.append(text)
            return SimpleNamespace(GetPosition=lambda: (0.1, 0.2, 0), GetName=lambda: "N")

        return SimpleNamespace(PropertyLinkedText=link, GetAnnotation=annotation, GetText=lambda: text)

    link = '$PRP:"DesignedBy"'
    notes = [note(None, "mm"), note(link, "AI"), note('$PRP:"Other"', "AI"), note(link, "AI")]
    monkeypatch.setattr(title_metadata, "view_notes", lambda ex, view: notes)
    ex = SimpleNamespace(_qi=lambda item, _: item, _native_annotation_visible=lambda _: True)
    assert list(title_metadata._sheet_notes(ex, None, {link})) == [("N", link, "AI", (0.1, 0.2))] * 2
    assert opened == ["AI", "AI"]
    assert [item[2] for item in title_metadata._sheet_notes(ex, None)] == ["mm", "AI", "AI", "AI"]


def test_direct_and_missing_drawing_keep_reviewers_and_original(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Trial")
    _, parts, _ = project()
    for job in parts:
        svc.build(job.part)
    title = {"designer": "Earlier", "DrawnBy": "Original", "checker": "Reviewer", "approver": "QA"}
    spec = DrawingSpec(model="StandBase", title_block=title)
    signatures = dict.fromkeys(["设计人", "制图", "审核", "校核", "checker", "approver",
                                "CheckedBy", " ApprovedBy ", "批准", "绘图"], "X")
    monkeypatch.setattr(svc, "learned", SimpleNamespace(drawing_defaults=lambda: {"title_block": signatures}))
    result = server.cad_build_drawing(spec)
    assert result["ok"], result
    stored = svc._models()[result["name"]].spec.title_block
    assert stored == dict(title, designer="AI", DrawnBy="AI")
    assert spec.title_block == title
    preview = server.cad_build_missing_part_drawings(dry_run=True)
    assert preview["planned"][0]["spec"]["title_block"] == {"designer": "AI"}
    result = server.cad_build_missing_drawings()
    assert result["ok"] and svc._models()["StandSleeve_DRW"].spec.title_block["designer"] == "AI"


def test_brief_and_batch_stamp_assembly_and_parts_before_scheduling(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    request, jobs, template = project()
    template.drawing.title_block["designer"] = "historical"
    jobs[0].drawing.title_block["designer"] = "CADMCP"
    del jobs[1].drawing.title_block["designer"]
    result = retired.cad_compile_project_brief(request, jobs, template)
    assert result["ok"] and result["assembly_drawing"]["title_block"]["designer"] == "AI"
    assert all(row["drawing"]["title_block"]["designer"] == "AI" for row in result["jobs"])
    assert result["assembly_review"]["size_mm"] == [136, 40, 50]
    assert [row["qty"] for row in result["assembly_review"]["bom"]] == [1, 2]

    def capture(service, items, asm, sheet, **kwargs):
        return {"ok": True, "authors": [s.title_block["designer"] for s in [sheet, *(j.drawing for j in items)]]}

    monkeypatch.setattr(svc.drawing_pool, "run", capture)
    batch = server.cad_draw_parallel(jobs, False, template.assembly, template.drawing)
    assert batch["authors"] == ["AI"] * 3
    assert template.drawing.title_block["designer"] == "historical"
    assert jobs[0].drawing.title_block["designer"] == "CADMCP"


def test_embedded_gb_template_requires_printable_designer(monkeypatch):
    assert sheet_format.IDENTITY_FIELDS["设计"] == "DrawnBy"
    ex = SimpleNamespace(_qi=lambda view, name: view)
    model = SimpleNamespace(GetFirstView=lambda: None)
    monkeypatch.setattr(title_metadata, "_sheet_notes", lambda *_: [])
    with pytest.raises(OpFailed, match="AI designer"):
        title_metadata._record(ex, model, "Sheet1", {"DrawnBy": "AI"})


def test_separate_design_and_drafting_cells_are_bound_and_checked():
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir.resolve import resolve_part

    _, jobs, _ = project()
    job = jobs[0]
    job.drawing.title_block.update(DesignedBy="Historical", DrawnBy="Old", revision="T1")
    plan = plan_part_drawing(job.drawing.for_ai(), resolve_part(job.part))
    ops = compile_drawing(plan, "StandBase.SLDPRT")
    properties = next(o.args["properties"] for o in ops if o.op == "set_custom_properties")
    expected = next(o.args["expected"] for o in ops if o.op == "record_title_metadata")
    assert ops[0].args["bind_revision"]
    assert properties["Revision"] == expected["Revision"] == "T1"
    for key in ("DesignedBy", "DrawnBy"):
        assert properties[key] == expected[key] == "AI"


def test_embedded_revision_uses_drawing_property_only_on_request(monkeypatch):
    fields = []
    monkeypatch.setattr(sheet_format, "_bind_gb_notes", lambda ex, mapping: fields.append(mapping) or set(mapping))
    assert sheet_format.bind_embedded_identity(None, "GB_A3.drwdot", bind_revision=True)
    assert sheet_format.bind_embedded_identity(None, "gb_a3.drwdot")
    assert fields[0]["版本"] == "Revision" and "版本" not in fields[1]
    assert not sheet_format.bind_embedded_identity(None, "custom.drwdot", bind_revision=True)


def test_stock_revision_tracks_label_and_rejects_missing_duplicate_and_stale_notes(monkeypatch):
    ex = SimpleNamespace(require_revision_link=True, _qi=lambda x, _: x)
    drawing = SimpleNamespace(GetFirstView=lambda: None, GetCurrentSheet=lambda: None)
    notes = [("label", "版本", "版本", (.345, .012))]
    monkeypatch.setattr(title_metadata, "_sheet_notes", lambda *_: notes)
    monkeypatch.setattr(title_metadata, "_sheet_format_lines", lambda *_: [])
    monkeypatch.setattr(title_metadata, "_cell_at", lambda *_: (.341, .005, .365, .014))

    def collect():
        return title_metadata._record(ex, drawing, "S", {"Revision": "T1"})

    with pytest.raises(OpFailed, match="Revision"):
        collect()
    notes.append(("value", '$PRP:"Revision"', "T1", (.350, .012)))
    assert collect()[0]["text"] == "版本 T1"
    notes.append(notes[-1])
    with pytest.raises(OpFailed, match="exactly one"):
        collect()
    notes.pop()
    notes[-1] = ("value", '$PRP:"Revision"', "T0", (.350, .012))
    with pytest.raises(OpFailed, match="resolve"):
        collect()


def test_release_stamp_retains_other_cells_and_rechecks_revision_identity(monkeypatch):
    old = dict(sheet="S", name="r", link='$PRP:"Revision"', property="Revision",
               native_value="T1", text="版本 T1", bounds_mm=[341, 5, 365, 14])
    designer = dict(property="DrawnBy", native_value="AI")
    fresh = dict(old, native_value="A", text="版本 A")
    previous = [dict(old, page=1), dict(designer, page=1)]
    saved = []
    monkeypatch.setattr(title_metadata, "_collect", lambda ex, expected: [fresh])
    monkeypatch.setattr(title_metadata, "_save", lambda ex, cells: saved.extend(cells))
    title_metadata.restamp_revision(None, previous, "A")
    assert saved == [fresh, designer]
    fresh["name"] = "other"
    with pytest.raises(OpFailed, match="Revision"):
        title_metadata.restamp_revision(None, previous, "A")


def test_missing_saved_designer_links_do_not_silently_disable_verification():
    props = SimpleNamespace(GetNames=lambda: ["DesignedBy", "DrawnBy"], Get6=lambda *_: (None, "AI"))
    ex = SimpleNamespace(model=SimpleNamespace(Extension=SimpleNamespace(CustomPropertyManager=lambda _: props)))
    with pytest.raises(OpFailed, match="AI designer"):
        title_metadata.read(ex)


def test_registered_revision_cannot_pass_an_unmeasured_print(tmp_path):
    from fake_pdf import draw_bom_pdf
    from cadmcp.pdf_delivery import TitleMetadataPrintError, verify_title_metadata_print

    path = tmp_path / "rev.pdf"
    bounds = (214, 20, 229, 30)
    draw_bom_pdf(path, table_cells=((bounds, "T1"),))
    cell = dict(page=1, property="Revision", name="version", link='$PRP:"Revision"',
                native_value="T1", text="T1", bounds_mm=bounds)
    assert verify_title_metadata_print(path, [cell])[0]["printed"] == "T1"
    for changes in (dict(bounds_mm=(3, 3, 10, 15)), dict(text="T2", native_value="T2")):
        with pytest.raises(TitleMetadataPrintError):
            verify_title_metadata_print(path, [dict(cell, **changes)])


@pytest.mark.parametrize("field", ["DrawnBy", "DesignedBy"])
def test_ai_review_requires_visible_signature_at_native_cell(tmp_path, field):
    from fake_pdf import draw_bom_pdf
    from cadmcp.pdf_delivery import TitleMetadataPrintError, verify_title_metadata_print

    path = tmp_path / "designer.pdf"
    bounds = (214, 20, 229, 30)
    draw_bom_pdf(path, table_cells=((bounds, "AI"),))
    cell = dict(page=1, property=field, name="author", link=f'$PRP:"{field}"',
                native_value="AI", text="AI", bounds_mm=bounds)
    check, = verify_title_metadata_print(path, [cell])
    assert check["status"] == "verified" and check["printed"] == "AI"
    for invalid in [dict(cell, link='$PRP:"CheckedBy"'), dict(cell, native_value="old"),
                    dict(cell, bounds_mm=(3, 3, 10, 15))]:
        with pytest.raises(TitleMetadataPrintError):
            verify_title_metadata_print(path, [invalid], require_ai=True)
    draw_bom_pdf(path, table_cells=((bounds, None), ((214, 35, 229, 45), "AI")))
    with pytest.raises(TitleMetadataPrintError, match="missing"):
        verify_title_metadata_print(path, [cell])


def test_missing_signature_page_is_reported_even_when_all_links_are_lost(tmp_path, svc):
    from fake_pdf import drawing_pdf_pages
    from cadmcp.errors import CHECKS_NOT_PASSED, CadError

    path = tmp_path / "two.pdf"
    path.write_bytes(drawing_pdf_pages(((420, 297), False), ((297, 210), False)))
    inspect = svc._inspect_drawing_print_details
    review = inspect(path, "trial", [], [], require_ai=True, review_content=True)
    rows = review["title_metadata_print_checks"]
    assert [(r["page"], r["status"]) for r in rows] == [(1, "missing"), (2, "missing")]
    with pytest.raises(CadError) as exc:
        inspect(path, "trial", [], [], require_ai=True)
    assert exc.value.code == CHECKS_NOT_PASSED
    assert inspect(path, "historical", [], []) == {}


def test_ai_link_on_first_page_cannot_cover_a_second_sheet(tmp_path):
    from contextlib import closing

    import pypdfium2 as pdfium
    from fake_pdf import draw_bom_pdf
    from cadmcp.pdf_delivery import TitleMetadataPrintError, verify_title_metadata_print

    pdf, two = tmp_path / "one.pdf", tmp_path / "two.pdf"
    bounds = (214, 20, 229, 30)
    draw_bom_pdf(pdf, table_cells=((bounds, "AI"),))
    with closing(pdfium.PdfDocument(pdf)) as src, closing(pdfium.PdfDocument.new()) as doc:
        doc.import_pages(src)
        doc.import_pages(src)
        doc.save(two)
    first = dict(page=1, property="DrawnBy", name="author", link='$PRP:"DrawnBy"',
                 native_value="AI", text="AI", bounds_mm=bounds)
    with pytest.raises(TitleMetadataPrintError, match="page 2"):
        verify_title_metadata_print(two, [first])
    checks = verify_title_metadata_print(two, [first, dict(first, page=2)])
    assert [item["status"] for item in checks] == ["verified", "verified"]


def test_embedded_part_material_follows_model(monkeypatch):
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks import sheet_format

    links = []
    note = SimpleNamespace(PropertyLinkedText='$PRPSHEET:"材料"', GetAnnotation=lambda: None,
                           SetText=lambda value: links.append(value) or True, GetNext=lambda: None)
    view = SimpleNamespace(GetFirstNote=lambda: note)
    model = SimpleNamespace(GetFirstView=lambda: view, EditTemplate=lambda: None, EditSheet=lambda: None)
    monkeypatch.setattr(sheet_format, "set_font", lambda *args: None)
    ex = SimpleNamespace(model=model)
    assert not sheet_format.bind_embedded_identity(ex, "gb_a3.drwdot")
    assert sheet_format.bind_embedded_identity(ex, "gb_a3.drwdot", model_material=True)
    assert links == ['$PRPSHEET:"Material"']
