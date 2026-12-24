import json
import math
import os
import re
from copy import deepcopy
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from cadmcp.adapters.base import ReboundFile
from cadmcp.adapters.creo.shaft import BORE as CREO_BORE, SECTION as CREO_SHAFT_SECTION
from cadmcp.adapters.creo.shaft_drawing import AXIAL_PREFIX as CREO_SHAFT_LENGTH_PREFIX, OVERALL as CREO_SHAFT_TOTAL
from cadmcp.adapters.creo.shaft_drawing import VIEW as CREO_SHAFT_VIEW
from cadmcp.adapters.solidworks.shaft import BORE_DIM
from cadmcp.bom_export import PROFILES, table, write_xlsx
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.plate_revision import HoleMove
from cadmcp.pdf_delivery import MM_PER_POINT, inspect_drawing_pdf
from cadmcp.release import assembly_bom_filename
from cadmcp.versioning import decide_open, sw_version_from_file_history
from scripts.win.accept_commercial import (ASSEMBLY_PLANAR_DIMENSIONS, CREO_SHAFT_EDIT, collect_release_export, copy_released_package, copy_thickness_pdf,
                                           _revision_hashes, exercise_native_edit, file_digest, fixture, hollow_shaft_fixture, inspect_deliverable_pdfs,
                                           inspect_reissued_pdfs, inspect_thickness_pdfs, inspect_work_order_shaft_print, planned_plate_tolerances,
                                           require_bbox, require_clear_assembly_measurement, require_creo_bom, require_creo_hole_note,
                                           require_creo_hollow_shaft, require_creo_shaft_section, require_dimensions, require_inventor_bom,
                                           require_drawing_revisions, require_native, require_native_plate_tolerances, require_plate_holes, require_published_file,
                                           require_references, require_solidedge_assembly_drawing,
                                           require_solidworks_shaft_section,
                                           require_stepped_shaft, verify_delivered_package, verify_plate_thickness_drawing,
                                           verify_published_assembly_bom, verify_published_drawing_pdfs,
                                           verify_updated_dimension)


def test_precision_plate_drawing_respects_the_native_binding_margin(tmp_path):
    from dataclasses import replace

    from cadmcp.detailing import view_overlaps
    from cadmcp.render_svg import render

    node = tmp_path / "node.yaml"
    node.write_text("workers:\n- id: sw\n  adapter: mock\n  cad: solidworks\n  version: '2024'\n"
                    "  part_drawing_frame_left_mm: 25\n", encoding="utf-8")
    service = CadService.from_config(str(node), workspace_root=str(tmp_path / "workspace"))
    service.change_begin("BindingMargin")
    plate = PartSpec.model_validate(fixture("frame", precision=True, surface_finish=True)[0])
    service.build(plate)
    drawing = service.build(DrawingSpec(model=plate.name, title_block={"designer": "CADMCP"}))
    model = service.models[service._session().id]
    plan = model[drawing["name"]].resolved
    part = model[plate.name].resolved
    assert drawing["rules"]["passed"]
    assert plan.frame_left_mm == 25 and plan.sheet == "A3" and plan.scale == 1
    assert not view_overlaps(plan)
    _, layout = render(plan, part)
    assert not layout["outside"] and not layout["collisions"]

    service.targets["sw"].part_drawing_frame_left_mm = 5
    old = service.build(DrawingSpec(model=plate.name, name="OldFrame", title_block={"designer": "CADMCP"}))
    old_plan = model[old["name"]].resolved
    # 视图组在图框内居中：装订边宽 20 mm，视图右移一半；图框压到标注时仍要报出界
    left, before = (next(v for v in item.views if v.type == "top").origin_on_sheet[0] for item in (plan, old_plan))
    assert left - before == pytest.approx(10, abs=.2)
    _, crowded = render(replace(old_plan, frame_left_mm=120), part)
    assert crowded["outside"]


@pytest.mark.parametrize(("configured", "measured"), [(25., None), (5., 25.), (25., 18.)])
def test_assembly_drawing_uses_binding_margin_for_views_and_balloons(tmp_path, monkeypatch, configured, measured):
    from cadmcp.adapters.base import BuildResult
    from cadmcp.detailing import BALLOON_R
    from cadmcp.render_svg import render

    node = tmp_path / "node.yaml"
    node.write_text("workers:\n- id: sw\n  adapter: mock\n  cad: solidworks\n  version: '2024'\n"
                    f"  drawing_frame_left_mm: {configured}\n  part_drawing_frame_left_mm: 8\n", encoding="utf-8")
    service = CadService.from_config(str(node), workspace_root=str(tmp_path / "workspace"))
    service.change_begin("AssemblyBindingMargin")
    plate, pad, assembly = fixture("assemblyframe")
    service.build(PartSpec.model_validate(plate))
    service.build(PartSpec.model_validate(pad))
    service.build(AssemblySpec.model_validate(assembly))
    target = service.targets["sw"]
    if measured is not None:
        monkeypatch.setattr(target.adapter, "measure_drawing_frame_left", lambda *_: measured, raising=False)
    draft = DrawingSpec(model=assembly["name"])
    drawing = service.build(draft)
    models = service.models[service._session().id]
    plan = models[drawing["name"]].resolved
    assert plan.frame_left_mm == 25 and service.targets["sw"].part_drawing_frame_left_mm == 8
    assert len(plan.balloons) == 2 and all(not item.get("overflow") for item in plan.balloons)
    assert min(item["pos"][0] - BALLOON_R for item in plan.balloons) > 25
    _, layout = render(plan, models[assembly["name"]].resolved)
    assert not layout["outside"]
    if measured is not None:
        assert drawing["drawing_frame_inspection"] == {
            "configured_left_mm": configured, "applied_left_mm": 25.,
            "observed_sheets": {plan.sheet: measured},
        }
        target.drawing_frame_left_mm = 5.
        monkeypatch.setattr(target.adapter, "measure_drawing_frame_left", lambda *_: pytest.fail("probed a restored drawing"))
        saved = BuildResult(Path(drawing["file"]), drawing["regen"], {"assembly_frame_left_mm": 25.})
        restored, evidence = service._plan_assembly_with_frame(target, draft, models[assembly["name"]].resolved, saved)
        assert restored.frame_left_mm == 25 and evidence is None


@pytest.mark.parametrize("fault", [None, "missing", "value", "datum_order", "diameter", "leader", "hidden", "identity"])
def test_plate_tolerance_evidence_checks_specification_and_archive_identity(tmp_path, fault):
    expected = planned_plate_tolerances(fixture("precision", precision=True)[0])
    assert expected == [{"type": "flatness", "value_mm": .01, "diameter": False, "datums": [], "attached": True},
                        {"type": "parallelism", "value_mm": .02, "diameter": False, "datums": ["A"], "attached": True},
                        {"type": "position", "value_mm": .05, "diameter": True, "datums": ["A", "B"], "attached": False}]
    source, revised = tmp_path / "plate.drw.5", tmp_path / "plate.drw.9"
    source.write_bytes(b"checked A drawing")
    revised.write_bytes(b"checked B drawing")
    rows = []
    for number, plan in enumerate(expected, 1):
        measured = {key: value for key, value in plan.items() if key != "attached"}
        targets = [f"edge:{number}"] if plan["attached"] else []
        rows.append({"kind": "gtol", "sheet": 1, "id": number, "references": len(targets), "targets": targets,
                     "dangling": False, "content": {"native_id": number, "value": plan["value_mm"]}, "tolerance": measured})
    initial = {"source": "cad", "kind": "drawing", "readonly": True, "file": str(source), "tolerance_frames": rows}
    baseline = require_native_plate_tolerances(initial, expected)
    current = deepcopy({**initial, "file": str(revised)})
    visible, attached, position = current["tolerance_frames"]
    if fault == "missing":
        current["tolerance_frames"].pop()
    elif fault == "value":
        position["tolerance"]["value_mm"] = .5
    elif fault == "datum_order":
        position["tolerance"]["datums"].reverse()
    elif fault == "diameter":
        position["tolerance"]["diameter"] = False
    elif fault == "leader":
        attached.update(references=0, targets=[])
    elif fault == "hidden":
        visible["dangling"] = True
    elif fault == "identity":
        position["id"] += 20
    if fault:
        with pytest.raises(RuntimeError, match="native tolerance|Native tolerance"):
            require_native_plate_tolerances(current, expected, baseline=baseline)
    else:
        current["tolerance_frames"].reverse()
        evidence = require_native_plate_tolerances(current, expected, baseline=baseline)
        assert evidence["sha256"] == file_digest(revised) and evidence["sha256"] != baseline["sha256"]


def test_creo_commercial_acceptance_requires_native_bom_evidence():
    expected = {"ACP-01": "base", "ACP-02": "pad"}
    drawing = {"file": "fixture.drw.1", "native_bom": {
        "rows": [{"item": 2, "part_no": "ACP-01", "title": "验收安装板", "qty": 1, "material": "AL6061-T6"},
                 {"item": 1, "part_no": "ACP-02", "title": "验收垫块", "qty": 1, "material": "AL6061-T6"}],
        "balloons": [{"item": 2, "part_no": "ACP-01", "instance": "base", "view": "V_FRONT"},
                     {"item": 1, "part_no": "ACP-02", "instance": "pad", "view": "V_FRONT"}],
    }}
    require_creo_bom(drawing, expected)
    with pytest.raises(RuntimeError, match="repeat-region BOM"):
        require_creo_bom({"file": drawing["file"], "note_texts": ["1", "2"]}, expected)
    drawing["native_bom"]["balloons"][1]["instance"] = "pad#2"
    with pytest.raises(RuntimeError, match="instance-linked balloons"):
        require_creo_bom(drawing, expected)


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_commercial_bom_deliverables_match_both_releases(tmp_path, cad):
    parts = {"ACP-01": ("plate", 1), "ACP-02": ("pad", 1)}
    names = {"fixture": ".SLDASM", "draft": ".SLDDRW", "plate": ".SLDPRT", "pad": ".SLDPRT"}
    creo_ext = {".SLDASM": ".asm", ".SLDDRW": ".drw", ".SLDPRT": ".prt"}

    def issue(revision, version, item, previous=None):
        release = tmp_path / "archive" / revision
        release.mkdir(parents=True)
        published = {name: name + (f"{creo_ext[ext]}.{version}" if cad == "creo" else ext) for name, ext in names.items()}
        for relative in published.values():
            (release / relative).write_text(f"{revision} {relative}", encoding="utf-8")
        assembly, drawing = published["fixture"], published["draft"]
        files = {relative: file_digest(release / relative) for relative in published.values()}
        rows = [{"item": 7, "part_no": "ACP-02", "file": published["pad"], "qty": 1, "title": "验收垫块", "material": "AL6061-T6"},
                {"item": item, "part_no": "ACP-01", "file": published["plate"], "qty": 1, "title": "验收安装板", "material": "AL6061-T6"}]
        workbook = assembly_bom_filename(drawing)
        (release / workbook).parent.mkdir()
        sheet = [{"part_no": "ACP-00", "qty": 1}, *({"seq": str(row["item"]), **row} for row in rows)]
        write_xlsx(release / workbook, [("多级BOM", table(sheet, PROFILES["default"]["columns"]))])
        configuration = None if cad == "creo" else "Default"
        proof = {"assembly": assembly, "configuration": configuration, "rows": rows, "native_sha256": files,
                 "external_native_sha256": {}, "workbook": {"file": workbook, "sha256": file_digest(release / workbook)}}
        references = {drawing: {"internal": [assembly]}, assembly: {"internal": [published["plate"], published["pad"]]}}
        record = {"native_sha256": files, "release_references": references, "published_files": published,
                  "assembly_bom_verifications": {drawing: proof}}
        commit = {"release": str(release), "published_files": published, "published_boms": {drawing: workbook}}
        work_rows = [{**row, "file": str(tmp_path / "work" / (re.sub(r"\.\d+$", ".99", row["file"]) if cad == "creo" else row["file"]))}
                     for row in rows]
        working = {"configuration": configuration, "drawing_bom_verification": {"rows": work_rows}}
        output = tmp_path / "evidence" / revision
        evidence = verify_published_assembly_bom(commit, record, output, "fixture", "draft", parts, working, previous=previous)
        assert (output / evidence["file"]).read_bytes() == (release / workbook).read_bytes()
        return evidence

    a = issue("A", 2, 14)
    issue("B", 10, 14, previous=a)
    with pytest.raises(RuntimeError, match="changed the A assembly BOM item numbers"):
        issue("Changed", 13, 15, previous=a)


def test_solidedge_acceptance_matches_windows_balloon_filenames_case_insensitively():
    expected = {"ACP-01": "base", "ACP-02": "pad#2"}
    plate, pad = Path("ACP-01.par"), Path("ACP-02.par")
    drawing = {"file": "fixture.dft", "parts_list": [(1, "ACP-01", "验收安装板", 1, "AL6061-T6"),
                                                      (2, "ACP-02", "验收垫块", 2, "AL6061-T6")],
               "section": {"associative": True, "view": "front", "parent": "top", "axis": "y", "label": "B", "plane_mm": 3,
                           "hatch_boundaries": {"base": 1, "pad#1": 1, "pad#2": 1}, "excluded": []},
               "balloons": [{"item": i, "part_no": f"ACP-0{i}", "file": path.name.lower(),
                             "instance": expected[f"ACP-0{i}"], "associative": True, "linked_to_parts_list": True}
                            for i, path in enumerate((plate, pad), 1)]}
    require_solidedge_assembly_drawing(drawing, plate, pad, expected)
    drawing["balloons"][1]["file"] = "other.par"
    with pytest.raises(RuntimeError, match="instance-linked balloons"):
        require_solidedge_assembly_drawing(drawing, plate, pad, expected)


FRONT_PRINT = {"type": "front", "origin_on_sheet": [78.75, 185.625], "size_mm": [52.5, 74.25]}
SIDE_PRINT = {"type": "left", "origin_on_sheet": [156.45, 196.02], "size_mm": [52.5, 29.7]}


def drawing_pdf(path, size=(210, 297), geometry="drawing"):
    width, height = (round(value / MM_PER_POINT) for value in size)
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    printed = {"drawing", "revised", "title_changed", "two_views", "side_line"}
    if geometry in printed | {"title_only"}:
        draw.rectangle((12, 12, width - 12, height - 12), outline="black")
        draw.rectangle((width // 2, 5 * height // 6, width - 12, height - 12), outline="black")
        title = "Edited title" if geometry == "title_changed" else "Released"
        draw.text((width // 2 + 12, 5 * height // 6 + 6), title, fill="black")
    if geometry in printed:
        lower = height // 2 - (12 if geometry == "revised" else 0)
        draw.rectangle((width // 4, height // 4, width // 2, lower), outline="black", width=2)
        draw.ellipse((width // 3, height // 3, width * 2 // 5, height * 2 // 5), outline="black")
    side = (round(width * 0.62), round(height * 0.29), round(width * 0.87), round(height * 0.39))
    if geometry == "two_views":
        draw.rectangle(side, outline="black", width=2)
    elif geometry == "side_line":
        draw.line(side, fill="black", width=2)
    image.save(path, format="PDF", resolution=72, save_all=geometry == "two_pages",
               append_images=[image] if geometry == "two_pages" else [])


def test_commercial_acceptance_requires_pdf_comparison_for_archived_companions(tmp_path):
    from asyncio import run

    native = tmp_path / "Fixture.SLDDRW"
    exported = tmp_path / "Fixture.pdf"
    output = tmp_path / "deliverables"
    output.mkdir()
    drawing_pdf(exported)
    archived_digest = "a" * 64
    result = {"file": str(exported), "source_file": str(native), "source_sha256": "native-digest", "revision": "A",
              "sha256": file_digest(exported), "pdf_inspection": {"page_count": 1}}

    async def call(tool, **args):
        assert tool == "cad_export_release" and args == {"path": str(native), "format": "pdf"}
        return result

    companion = {"sha256": archived_digest}

    def collect():
        return run(collect_release_export(call, native, "native-digest", "A", "pdf", output, companion=companion))

    with pytest.raises(RuntimeError, match="no matching archive comparison"):
        collect()
    assert not list(output.iterdir())

    result["pdf_comparison"] = {"rendered_pages_match": True, "archived_pdf_sha256": archived_digest, "page_count": 1}
    proof = {"rendered_pages_match": True, "native_content_match": True, "archived_pdf_sha256": archived_digest, "page_count": 1}
    companion["drawing_regeneration_verification"] = proof
    with pytest.raises(RuntimeError, match="no matching drawing regeneration evidence"):
        collect()
    assert not list(output.iterdir())
    result["drawing_regeneration_verification"] = proof
    delivered = collect()
    assert delivered["pdf_comparison"] == result["pdf_comparison"]
    assert delivered["drawing_regeneration_verification"] == proof
    assert file_digest(Path(delivered["file"])) == result["sha256"]


def test_commercial_acceptance_requires_saved_revision_history():
    fields = ("rev", "description", "date", "by")
    rows = [["A", "Plate at 12 mm", "2026-11-29", "QA"], ["B", "Plate at 16 mm", "2026-11-30", "QA"]]
    history = [dict(zip(fields, row, strict=True)) for row in rows]
    drawing = {"file": "plate.drw", "revision": "B", "revision_rows": rows[::-1]}
    require_drawing_revisions(drawing, history)
    for changes in ({"revision": "A"}, {"revision_rows": None}, {"revision_rows": [rows[1]]},
                    {"revision_rows": [rows[0], ["B", "Plate at 12 mm", "2026-11-30", "QA"]]}):
        with pytest.raises(RuntimeError, match="Wrong native revision property or table"):
            require_drawing_revisions({**drawing, **changes}, history)


def test_commercial_acceptance_checks_publish_time_pdf_proof(tmp_path):
    native = tmp_path / "Fixture.SLDDRW"
    pdf = tmp_path / "Fixture.pdf"
    native.write_bytes(b"native drawing")
    drawing_pdf(pdf)
    commit = {"release": str(tmp_path), "published_files": {"Fixture": native.name}, "published_pdfs": {"Fixture": pdf.name}}
    records = {native.name: {"drawing_pdf": {"file": pdf.name, "sha256": file_digest(pdf)},
                             "drawing_pdf_inspection": {"page_count": 1}}}
    manifest = {"release_references": records}
    with pytest.raises(RuntimeError, match="no matching comparison from the final native drawing"):
        verify_published_drawing_pdfs(commit, manifest, ["Fixture"])

    proof = {"rendered_pages_match": True, "page_count": 1, "native_drawing_sha256": file_digest(native),
             "archived_pdf_sha256": file_digest(pdf)}
    records[native.name]["archived_pdf_verification"] = proof
    assert verify_published_drawing_pdfs(commit, manifest, ["Fixture"])["Fixture"]["archived_pdf_verification"] == proof
    with pytest.raises(RuntimeError, match="did not verify planned views"):
        verify_published_drawing_pdfs(commit, manifest, ["Fixture"], require_views=True)
    commit["verified_drawing_views"] = {"Fixture": ["front", "left"]}
    inspection = records[native.name]["drawing_pdf_inspection"]
    inspection["planned_views"] = [FRONT_PRINT, SIDE_PRINT]
    inspection["printed_views"] = [{"view": "front"}]
    with pytest.raises(RuntimeError, match="incomplete printed view evidence"):
        verify_published_drawing_pdfs(commit, manifest, ["Fixture"], require_views=True)
    inspection["printed_views"].append({"view": "left"})
    assert verify_published_drawing_pdfs(commit, manifest, ["Fixture"], require_views=True)["Fixture"]["printed_views"] == (
        inspection["printed_views"])
    native.write_bytes(b"different native drawing")
    with pytest.raises(RuntimeError, match="no matching comparison from the final native drawing"):
        verify_published_drawing_pdfs(commit, manifest, ["Fixture"])


def test_commercial_acceptance_requires_regeneration_of_every_archived_drawing(tmp_path):
    commit = {"release": str(tmp_path), "published_files": {}, "published_pdfs": {}}
    references, documents = {}, {}
    manifest = {"release_references": references, "native_sha256": documents, "spec_sha256": {}}
    for owner, children in {"fixture.asm.3": ["plate.prt.2"], "plate.prt.2": []}.items():
        path = tmp_path / owner
        path.write_bytes(owner.encode())
        documents[owner] = file_digest(path)
        references[owner] = {"internal": children, "external": []}
    drawing_models = {"fixture": ["fixture.asm.3", "plate.prt.2"], "plate": ["plate.prt.2"]}
    for name, models in drawing_models.items():
        drawing, pdf = f"{name}.drw.4", f"{name}.pdf"
        (tmp_path / drawing).write_bytes(name.encode())
        drawing_pdf(tmp_path / pdf)
        documents[drawing] = file_digest(tmp_path / drawing)
        digest = file_digest(tmp_path / pdf)
        commit["published_files"][name] = drawing
        commit["published_pdfs"][name] = pdf
        references[drawing] = {"internal": models[:1], "external": [], "drawing_pdf": {"file": pdf, "sha256": digest},
                               "drawing_pdf_inspection": {"page_count": 1},
                               "archived_pdf_verification": {"rendered_pages_match": True, "page_count": 1,
                                                              "archived_pdf_sha256": digest, "native_drawing_sha256": documents[drawing]},
                               "drawing_regeneration_verification": {"rendered_pages_match": True, "page_count": 1,
                                                                     "native_content_match": True, "archived_pdf_sha256": digest,
                                                                     "native_sha256": {path: documents[path] for path in [drawing, *models]},
                                                                     "external_native_sha256": {}}}

    def verify():
        return verify_published_drawing_pdfs(commit, manifest, drawing_models, require_regeneration=True)

    native_drawings = sorted(commit["published_files"].values())
    manifest["regenerated_drawings"] = native_drawings
    with pytest.raises(RuntimeError, match="did not verify native regeneration for all"):
        verify()
    commit["regenerated_drawings"] = native_drawings.copy()
    row = references["fixture.drw.4"]
    proof = row.pop("drawing_regeneration_verification")
    with pytest.raises(RuntimeError, match="inventory differs from the released companion PDFs"):
        verify()
    row["drawing_regeneration_verification"] = proof
    part_digest = proof["native_sha256"].pop("plate.prt.2")
    with pytest.raises(RuntimeError, match="evidence differs from the released drawing or its inputs"):
        verify()
    proof["native_sha256"]["plate.prt.2"] = part_digest
    (tmp_path / "change_report.json").write_text(json.dumps(manifest), encoding="utf-8")
    evidence = verify()
    assert evidence.keys() == drawing_models.keys()
    assert evidence["fixture"]["drawing_regeneration_verification"] == proof
    (tmp_path / "plate.prt.2").write_bytes(b"changed on disk")
    with pytest.raises(RuntimeError, match="Archive differs from its recorded file hashes"):
        verify()


@pytest.mark.parametrize(("scenario", "message"), [
    ("bad_header_only", "Cannot open or render"),
    ("blank", "Drawing PDF is blank"),
    ("title_only", "no visible drawing content"),
    ("wrong_orientation", "Wrong PDF paper size"),
    ("two_pages", "Expected one drawing page"),
])
def test_pdf_acceptance_rejects_invalid_or_unusable_pages(tmp_path, scenario, message):
    pdf, preview = (tmp_path / "drawing").with_suffix(".pdf"), tmp_path / "drawing.png"
    if scenario == "bad_header_only":
        pdf.write_bytes(b"%PDF-1.7\n")
    else:
        size = (297, 210) if scenario == "wrong_orientation" else (210, 297)
        drawing_pdf(pdf, size, scenario)
    with pytest.raises(ValueError, match=message):
        inspect_drawing_pdf(pdf, (210, 297), preview)
    assert not preview.exists()


@pytest.mark.parametrize("geometry", ["drawing", "side_line"])
def test_pdf_needs_separated_marks_in_each_planned_view(tmp_path, geometry):
    pdf, preview = tmp_path / "drawing.pdf", tmp_path / "drawing.png"
    drawing_pdf(pdf, geometry=geometry)
    assert inspect_drawing_pdf(pdf, (210, 297), preview)["body_ink_pixels"] > 10
    with pytest.raises(ValueError, match="incomplete printed view 'left'"):
        inspect_drawing_pdf(pdf, (210, 297), preview, expected_views=[FRONT_PRINT, SIDE_PRINT])
    drawing_pdf(pdf, geometry="two_views")
    evidence = inspect_drawing_pdf(pdf, (210, 297), preview, expected_views=[FRONT_PRINT, SIDE_PRINT])
    assert [view["view"] for view in evidence["printed_views"]] == ["front", "left"]


def test_commercial_pdf_evidence_binds_planned_sheet_to_both_native_iterations(tmp_path):
    output = tmp_path / "evidence"
    output.mkdir()
    edited_dir = output / "native-edit"
    edited_dir.mkdir()
    published, edited = tmp_path / "A" / "shaft.drw.6", edited_dir / "shaft.drw.8"
    item = {"kind": "drawing", "path": str(published), "sheet_size_mm": [210, 297], "edited": True,
            "planned_views": [FRONT_PRINT]}
    artifacts = []
    for native, directory in ((published, output), (edited, edited_dir)):
        path = directory / "shaft.pdf"
        drawing_pdf(path, geometry="revised" if native == edited else "drawing")
        artifacts.append({"file": str(path), "source_file": str(native), "sha256": file_digest(path)})
    report = {"native_files": [item], "deliverables": artifacts[:1],
              "native_edit": {"shaft_deliverables": artifacts[1:]}}
    inspect_deliverable_pdfs(report, output)
    inspect_deliverable_pdfs(report, output, after_edit=True)
    for stage, artifact in zip(("release", "native-edit"), artifacts, strict=True):
        proof = artifact["pdf_inspection"]
        assert proof["size_mm"] == pytest.approx([210, 297], abs=0.3)
        assert proof["page_count"] == 1 and proof["body_ink_pixels"] > 10
        preview = output / "pdf-previews" / stage / "shaft.png"
        assert output / proof["preview"] == preview and file_digest(preview) == proof["preview_sha256"]
    assert artifacts[1]["pdf_inspection"]["printed_views"][0]["changed"]
    assert artifacts[1]["pdf_inspection"]["reference_preview_sha256"] == artifacts[0]["pdf_inspection"]["preview_sha256"]
    with pytest.raises(RuntimeError, match="Native edit has no PDF for"):
        inspect_deliverable_pdfs({**report, "native_edit": {}}, output, after_edit=True)
    revised = Path(artifacts[1]["file"])
    drawing_pdf(revised, geometry="title_changed")
    artifacts[1]["sha256"] = file_digest(revised)
    with pytest.raises(RuntimeError, match="No visible change within planned drawing views"):
        inspect_deliverable_pdfs(report, output, after_edit=True)
    with pytest.raises(RuntimeError, match="Release has no PDF"):
        inspect_deliverable_pdfs({**report, "deliverables": []}, output)
    with pytest.raises(RuntimeError, match="Unexpected or duplicate PDF source"):
        inspect_deliverable_pdfs({**report, "deliverables": artifacts[1:]}, output)
    Path(artifacts[0]["file"]).write_bytes(b"%PDF-1.7\n")
    with pytest.raises(RuntimeError, match="PDF changed before"):
        inspect_deliverable_pdfs(report, output)


def printed_shaft_pdf(path, scale, *, after, shoulder, fault=None):
    density = 144 / 25.4
    page = Image.new("RGB", (round(210 * density), round(297 * density)), "white")
    sketch = ImageDraw.Draw(page)
    length = 87 if after and fault != "stale_length" else 84
    bore = 6 if after and fault != "stale_bore" else 5
    spans = [(0, length - 62, 12.5), (length - 62, length - 24, shoulder / 2), (length - 24, length, 10)]

    def point(x, y):
        # Keep the left end fixed when increasing length and offset the whole view slightly.
        return round((96.65 + (x - 42) * scale) * density), round((297 - 218.1 - y * scale) * density)

    def hatch(first, last, low, high, slope):
        x0, y0 = point(first, high)
        x1, y1 = point(last, low)
        patch = Image.new("RGB", (x1 - x0, y1 - y0), "white")
        strokes = ImageDraw.Draw(patch)
        drift = round(slope * patch.height)
        for x in range(-abs(drift), patch.width + abs(drift), round(2.4 * density)):
            strokes.line((x, 0, x + drift, patch.height), fill="black", width=2)
        page.paste(patch, (x0, y0))

    for first, last, radius in spans:
        hatch(first, last, -radius, -bore, -.67)
        if fault != "missing_upper_hatch":
            hatch(first, last, bore, radius, 1)
    if fault == "hatched_cavity":
        hatch(0, length, -bore, bore, 1)
    for sign in (1, -1):
        outline = [point(x, sign * radius) for first, last, radius in spans for x in (first, last)]
        sketch.line([point(0, sign * bore), *outline, point(length, sign * bore)], fill="black", width=2)
        walls = [(0, 35), (56, length)] if fault == "partial_bore" else [(0, length)]
        for start, end in walls:
            sketch.line((point(start, sign * bore), point(end, sign * bore)), fill="black", width=2)
    for start in range(-2, length + 1, 6):
        sketch.line((point(start, 0), point(start + 4, 0)), fill="black")
    if fault == "annotated_cavity":
        for x in (8, 10):
            sketch.line((point(x, bore * .83), point(x + bore * .6, bore * .20)), fill="black", width=2)
    page.save(path, format="PDF", resolution=144)


@pytest.mark.parametrize(("cad", "scale"), [("solidworks", 1.), ("creo", .5)])
@pytest.mark.parametrize(("fault", "reason"), [(None, None), ("partial_bore", "full-length bore walls"),
                                              ("annotated_cavity", None),
                                              ("missing_upper_hatch", "Missing printed hatch"),
                                              ("hatched_cavity", "bore cavity is filled or hatched"),
                                              ("stale_bore", "full-length bore walls"),
                                              ("stale_length", "full-length bore walls")])
def test_commercial_pdf_checks_hollow_shaft_section(tmp_path, cad, scale, fault, reason):
    a_pdf, b_pdf = tmp_path / "shaft.pdf", tmp_path / "edit" / "shaft.pdf"
    b_pdf.parent.mkdir()
    a_native, b_native = tmp_path / "A" / "shaft.drw.6", b_pdf.with_name("shaft.drw.8")
    printed_shaft_pdf(a_pdf, scale, after=False, shoulder=36)
    printed_shaft_pdf(b_pdf, scale, after=True, shoulder=34 if cad == "creo" else 36, fault=fault)
    artifacts = [{"file": str(pdf), "source_file": str(native), "sha256": file_digest(pdf)}
                 for pdf, native in ((a_pdf, a_native), (b_pdf, b_native))]
    plan = {"type": "front", "scale": scale, "size_mm": [84 * scale, 36 * scale], "origin_on_sheet": [96, 218.5]}
    report = {"target": {"cad": cad}, "deliverables": artifacts[:1], "native_edit": {"shaft_deliverables": artifacts[1:]},
              "native_files": [{"kind": "drawing", "layout": "shaft", "path": str(a_native), "sheet_size_mm": [210, 297],
                                "edited": True, "planned_views": [plan]}]}
    inspect_deliverable_pdfs(report, tmp_path)
    if reason:
        with pytest.raises(RuntimeError, match=reason):
            inspect_deliverable_pdfs(report, tmp_path, after_edit=True)
    else:
        inspect_deliverable_pdfs(report, tmp_path, after_edit=True)
        old, new = [item["pdf_inspection"]["longitudinal_section"] for item in artifacts]
        assert (old["length_mm"], old["bore_mm"], new["length_mm"], new["bore_mm"]) == (84, 10, 87, 12)
        assert [step["axial_range_mm"] for step in new["steps"]] == [[0, 25], [25, 63], [63, 87]]
        cavity_limit = .20 if fault == "annotated_cavity" else .01
        assert all(min(step["hatch_strokes"]) >= 2 and max(step["bore_cavity_ink_fraction"]) < cavity_limit
                   for step in new["steps"])
        if fault == "annotated_cavity":
            assert new["steps"][0]["bore_cavity_ink_fraction"][0] > .01


def test_plate_thickness_acceptance_rechecks_the_original_native_dimension(tmp_path):
    layout = {"roles": {"front": "V_FRONT"}, "views": {"V_FRONT": {}, "V_TOP": {}}}
    first = {"name": "ad41", "id": 41, "view": "V_FRONT", "value_mm": 8, "kind": "linear", "associative": True, "nominal": True}
    last = {**first, "value_mm": 12}
    before_path, after_path = [str(tmp_path / f"plate.drw.{i}") for i in (1, 2)]
    common = {"source": "cad", "kind": "drawing", "readonly": True, "view_count": 2}
    before = {**common, "file": before_path, "dimensions": [first, {**first, "view": "V_TOP", "id": 51}]}
    after = {**common, "file": after_path, "dimensions": [last, {**last, "view": "V_TOP", "id": 52}]}
    proof = {"before": {"file": before_path, "layout": layout}, "after": {"file": after_path, "layout": layout},
             "updated_dimensions": [{"before": first, "after": last, "expected_mm": 12}]}
    assert verify_plate_thickness_drawing(proof, before, after, "front", 8, 12) == "V_FRONT"
    after["dimensions"][0] = {**last, "id": 42}
    with pytest.raises(RuntimeError, match="does not match the independently read thickness edit"):
        verify_plate_thickness_drawing(proof, before, after, "front", 8, 12)


def test_acceptance_does_not_accept_zero_interference_from_an_older_native_iteration(tmp_path):
    assembly, previous, revised, pad = (tmp_path / name for name in ("fixture.asm.2", "plate.prt.1", "plate.prt.2", "pad.prt.1"))
    for path in (assembly, previous, revised, pad):
        path.write_bytes(path.name.encode())
    proof = {"file": str(assembly), "sha256": file_digest(assembly), "interferences": [],
             "references": {str(revised): file_digest(revised), str(pad): file_digest(pad)}}
    require_clear_assembly_measurement(proof, assembly, {revised, pad})
    del proof["references"][str(revised)]
    proof["references"][str(previous)] = file_digest(previous)
    with pytest.raises(RuntimeError, match="did not verify the expected saved assembly and component files"):
        require_clear_assembly_measurement(proof, assembly, {revised, pad})


@pytest.mark.parametrize("changed", [True, False], ids=["native_region", "title_only"])
def test_plate_thickness_pdf_evidence_requires_change_in_the_native_view(tmp_path, changed):
    artifacts, proof = {}, {}
    for stage, geometry in (("before", "drawing"), ("after", "revised" if changed else "title_changed")):
        native = tmp_path / f"plate.drw.{1 if stage == 'before' else 2}"
        native.write_text(stage, encoding="utf-8")
        source = tmp_path / f"{stage}.pdf"
        drawing_pdf(source, geometry=geometry)
        digest = file_digest(source)
        artifacts[stage] = copy_thickness_pdf(source, tmp_path / stage / "plate.pdf", native, file_digest(native), pdf_sha256=digest)
        proof[stage] = {"layout": {"size_mm": [210, 297], "views": {"V_FRONT": {"outline_mm": [52.5, 147, 105, 223]}}}}
        source.unlink()

    if changed:
        inspect_thickness_pdfs(artifacts, proof, "V_FRONT", tmp_path)
        before = artifacts["before"]["pdf_inspection"]
        after = artifacts["after"]["pdf_inspection"]
        assert after["view_region_mm"] == [52.5, 147, 105, 223]
        assert after["changed_view"]["view"] == "V_FRONT" and after["changed_view"]["changed"]
        assert after["reference_preview_sha256"] == before["preview_sha256"]
    else:
        with pytest.raises(ValueError, match="No visible change within native view 'V_FRONT'"):
            inspect_thickness_pdfs(artifacts, proof, "V_FRONT", tmp_path)


def test_published_b_pdf_requires_visible_hole_revision(tmp_path):
    folder = tmp_path / "revision-b"
    folder.mkdir()
    report = {"native_files": [], "deliverables": [], "reissue": {"native_files": [], "deliverables": []}}
    sources = {}
    for name, role in (("plate", "part_drawing"), ("fixture", "assembly_drawing")):
        old, new = tmp_path / "A" / f"{name}.drw.6", tmp_path / "B" / f"{name}.drw.8"
        sources[role] = old
        for stage, native, parent in ((report, old, tmp_path), (report["reissue"], new, folder)):
            stage["native_files"].append({"kind": "drawing", "name": name, "path": str(native),
                                          "sheet_size_mm": [210, 297], "planned_views": [FRONT_PRINT]})
            path = parent / f"{name}.pdf"
            drawing_pdf(path, geometry="title_changed" if stage is report["reissue"] else "drawing")
            stage["deliverables"].append({"file": str(path), "source_file": str(native), "sha256": file_digest(path)})
    inspect_deliverable_pdfs(report, tmp_path)
    with pytest.raises(ValueError, match="No visible change"):
        inspect_reissued_pdfs(report, sources, tmp_path)
    drawing_pdf(folder / "plate.pdf", geometry="revised")
    plate, fixture = report["reissue"]["deliverables"]
    plate["sha256"] = file_digest(folder / "plate.pdf")
    inspect_reissued_pdfs(report, sources, tmp_path)
    assert plate["pdf_inspection"]["printed_views"][0]["changed"]
    assert fixture["pdf_inspection"]["printed_views"][0]["view"] == "front"


@pytest.mark.parametrize(("cad", "view_type", "scale"), [("solidworks", "top", .5), ("creo", "bottom", 1.)])
@pytest.mark.parametrize("fault", [None, "annotation_only", "ghost"])
def test_commercial_reissue_checks_printed_hole_contours(tmp_path, cad, view_type, scale, fault):
    output_b = tmp_path / "revision-b"
    output_b.mkdir()
    report = {"target": {"cad": cad}, "native_files": [], "deliverables": [], "reissue": {"native_files": [], "deliverables": []}}
    view = {"type": view_type, "scale": scale, "size_mm": [80 * scale, 50 * scale], "origin_on_sheet": [105, 170]}
    collection = {}

    def plate_pdf(path, *, after):
        density = 144 / 25.4
        page = Image.new("RGB", (round(210 * density), round(297 * density)), "white")
        draw = ImageDraw.Draw(page)

        def at(x, y):
            return round((105.6 + x * scale) * density), round((297 - 172 - y * scale) * density)

        draw.rectangle((*at(-40, 25), *at(40, -25)), outline="black", width=2)
        right = 25 if view_type == "top" else -25
        holes = [(-right, 0), (right, 5 if after and fault != "annotation_only" else 0)]
        if after and fault == "ghost":
            holes.append((right, 0))
        for x, y in holes:
            draw.ellipse((*at(x - 3.5, y + 3.5), *at(x + 3.5, y - 3.5)), outline="black", width=2)
        if after:
            # Exercise the false positive that passes the general changed-ink check.
            draw.line((*at(-7, -10), *at(7, -10)), fill="black", width=4)
        page.save(path, format="PDF", resolution=144)

    for name, role in (("plate", "part_drawing"), ("fixture", "assembly_drawing")):
        old, new = tmp_path / "A" / f"{name}.drw.3", tmp_path / "B" / f"{name}.drw.5"
        collection[role] = old
        for stage, native, folder in ((report, old, tmp_path), (report["reissue"], new, output_b)):
            stage["native_files"].append({"kind": "drawing", "name": name, "path": str(native), "sheet_size_mm": [210, 297],
                                          "planned_views": [view if name == "plate" else FRONT_PRINT]})
            pdf = folder / f"{name}.pdf"
            if name == "plate":
                plate_pdf(pdf, after=stage is report["reissue"])
            else:
                drawing_pdf(pdf)
            stage["deliverables"].append({"file": str(pdf), "source_file": str(native), "sha256": file_digest(pdf)})
    inspect_deliverable_pdfs(report, tmp_path)
    if fault:
        error = "Missing printed round hole contour" if fault == "annotation_only" else "contour remains at the superseded location"
        with pytest.raises(ValueError, match=error):
            inspect_reissued_pdfs(report, collection, tmp_path)
    else:
        inspect_reissued_pdfs(report, collection, tmp_path)
        proof = report["reissue"]["deliverables"][0]["pdf_inspection"]["hole_contours"]
        before, after = proof["before"][view_type], proof["after"][view_type]
        assert after["diameter_on_sheet_mm"] == 7 * scale
        assert before["registered_offset_mm"][1] == pytest.approx(2, abs=.25)
        assert math.isclose(after["holes"][1]["center_on_sheet_mm"][1] - before["holes"][1]["center_on_sheet_mm"][1],
                            5 * scale, abs_tol=.2)
        assert all(min(hole["quadrant_hits"]) >= 9 for hole in after["holes"])
        assert min(after["excluded_quadrant_hits"]) < 9


def test_release_gate_rejects_working_paths_unresolved_references_and_old_iterations(tmp_path):
    published = tmp_path / "release" / "plate.prt.10"
    actual = {"file": str(tmp_path / "release" / "fixture.asm.4"), "references": [str(published)],
              "unresolved_references": [], "bbox_mm": [80, 50, 18]}
    require_references(actual, {published})
    require_bbox(actual, (80, 50, 18))

    for wrong in (tmp_path / "work" / published.name, published.with_suffix(".9")):
        with pytest.raises(RuntimeError, match="Wrong or unresolved native references"):
            require_references({**actual, "references": [str(wrong)]}, {published})
    with pytest.raises(RuntimeError, match="unresolved"):
        require_references({**actual, "unresolved_references": ["plate.prt"]}, {published})
    with pytest.raises(RuntimeError, match="Unexpected native bounds"):
        require_bbox({**actual, "bbox_mm": [80, 50, 14]}, (80, 50, 18))


def _licensed_solidworks(tmp_path):
    config = os.environ.get("CADMCP_SOLIDWORKS_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_SOLIDWORKS_TEST_CONFIG to run against licensed SolidWorks")
    policy = tmp_path / "policy.yaml"
    policy.write_text("{}\n", encoding="utf-8")
    service = CadService.from_config(config, str(policy), str(tmp_path / "workspace"))
    target = next((t for t in service.targets.values() if t.adapter.cad == "solidworks" and t.adapter.info()["adapter"] == "com"), None)
    assert target is not None, service.list_targets()
    return service, target


def _seal_seat_bore_spec() -> dict:
    return {"name": "SealSeatBoreDeviation", "part_no": "DEMO.BORE.001-TEST", "title": "孔径偏差验证件",
            "material": "AL6061-T6",
            "base": {"type": "extrude", "profile": {"shape": "rect", "width": 70, "height": 48}, "thickness": 14},
            "features": [{"feature": "hole", "name": "SealBore", "type": "simple", "size": 6,
                          "positions": [[-11, 0], [11, 0]], "diameter_tolerance": {"upper": .018, "lower": 0}}]}


def test_explicit_hole_deviation_survives_drawing_planning():
    from pydantic import ValidationError

    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir.resolve import resolve_part

    raw = _seal_seat_bore_spec()
    spec = PartSpec.model_validate(raw)
    part = resolve_part(spec)
    assert part.holes[0].diameter_tolerance == (0, .018)
    plan = plan_part_drawing(DrawingSpec(model=spec.name, fit_deviations=False), part)
    assert next(dim.text for dim in plan.dims if dim.ref == "SealBore") == "2×Φ6(+0.018/0) 通"
    callout, = (op for op in compile_drawing(plan, "model.SLDPRT") if op.op == "through_hole_diameter")
    assert callout.args["deviations"] == (0, .018)
    assert callout.args["prefix"] == "2×" and callout.args["suffix"] == " 通"

    hole = raw["features"][0]
    hole["tolerance"] = "H7"
    with pytest.raises(ValidationError, match="without a fit code"):
        PartSpec.model_validate(raw)
    del hole["tolerance"]
    hole["diameter_tolerance"]["lower"] = .025
    with pytest.raises(CadError, match="invalid diameter limits"):
        resolve_part(PartSpec.model_validate(raw))


def test_saved_hole_deviation_requires_its_own_circle_and_displayed_limits():
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.drawing_quality import verify_saved_hole_diameters
    from cadmcp.ir.resolve import resolve_part

    raw = _seal_seat_bore_spec()
    raw["features"].append({**raw["features"][0], "name": "OtherBore", "positions": [[-11, 12], [11, 12]]})
    spec = PartSpec.model_validate(raw)
    plan = plan_part_drawing(DrawingSpec(model=spec.name), resolve_part(spec))
    first = {"name": "RD2@Top", "view": "Top", "view_role": "top", "associative": True, "nominal": True,
             "kind": "diameter", "value_mm": 6, "hole_count": 2, "suffix": " 通",
             "diameter_tolerance": {"upper": .018, "lower": 0}, "diameter_tolerance_precision": 3,
             "attached_circles": [{"center_mm": [11, 0, 14], "diameter_mm": 6}]}
    second = {**first, "name": "RD3@Top", "attached_circles": [{"center_mm": [-11, 12, 14], "diameter_mm": 6}]}
    assert [(row["ref"], row["name"]) for row in verify_saved_hole_diameters(plan, [second, first])] == [
        ("SealBore", "RD2@Top"), ("OtherBore", "RD3@Top")]
    for changes in ({"attached_circles": second["attached_circles"]}, {"diameter_tolerance": {"upper": .018, "lower": -.008}},
                    {"view_role": "bottom"}, {"nominal": False}, {"hole_count": 1},
                    {"diameter_tolerance_precision": 2}):
        with pytest.raises(ValueError, match="SealBore"):
            verify_saved_hole_diameters(plan, [{**first, **changes}, second])


def test_native_solidworks_part_preview_reopens_with_hidden_datums(tmp_path):
    service, target = _licensed_solidworks(tmp_path)
    service.change_begin("PartPreview")
    part = service.build(PartSpec.model_validate(_seal_seat_bore_spec()))
    assert part["rules"]["passed"], part["rules"]["findings"]
    path = Path(part["file"])
    before = file_digest(path)
    adapter = target.adapter
    adapter.unload_generated([path])
    assert adapter.sw.GetOpenDocumentByName(str(path)) is None
    with adapter._native_document(path, close_after=True, readonly=True) as ex:
        native = ex._qi(ex.model, "PartDoc")
        for name, kind in (("MP_Top", "RefPlane"), ("MP_Bottom", "RefPlane"), ("CS_Origin", "CoordSys")):
            feature = native.FeatureByName(name)
            assert feature is not None and feature.GetTypeName2() == kind, name
            assert feature.Visible == ex._k("swVisibilityStateHide", 1), name
            assert not any(feature.IsSuppressed2(ex._k("swThisConfiguration", 1), None)), name
    assert file_digest(path) == before


def test_native_solidworks_seal_seat_hole_deviation(tmp_path):
    from contextlib import closing

    import pypdfium2

    service, target = _licensed_solidworks(tmp_path)
    service.change_begin("SealSeatDeviation")
    spec = PartSpec.model_validate(_seal_seat_bore_spec())
    part = service.build(spec)
    assert part["rules"]["passed"], part["rules"]["findings"]
    draft = service.build(DrawingSpec(model=spec.name, sheet="A3", fit_deviations=False, sections="none",
                                      title_block={"designer": "CADMCP"}))
    assert draft["rules"]["passed"], draft["rules"]["findings"]

    drawing = Path(draft["file"])
    native = target.adapter.read_cold_native(drawing, {Path(part["file"])})
    dimension, = (row for row in native["dimensions"] if "diameter_tolerance" in row)
    assert dimension["kind"] == "diameter" and dimension["associative"] and dimension["nominal"]
    assert dimension["value_mm"] == pytest.approx(6)
    assert dimension["diameter_tolerance"] == pytest.approx({"upper": .018, "lower": 0})
    assert dimension["prefix"] == "2×<MOD-DIAM>" and dimension["suffix"].strip() == "通"
    assert native["dangling"] == 0
    verified = service.verify_drawing(draft["name"])
    assert verified["hole_diameters"] == [{"ref": "SealBore", **dimension}]
    review = service.prepare_review()
    assert review["verified_pdfs"] == 1 and not review["pending_native_drawings"], review
    review_html = Path(review["report"])
    assert "原生孔径与极限偏差" in review_html.read_text(encoding="utf-8")

    pdf = drawing.with_suffix(".pdf")
    plan = service.get_model(draft["name"])["plan"]
    inspect_drawing_pdf(pdf, tuple(plan["sheet_size"]), tmp_path / "drawing.png", expected_views=plan["views"])
    top, = (view for view in plan["views"] if view["type"] == "top")
    top_edge = top["origin_on_sheet"][1] + top["size_mm"][1] / 2

    def verify_printed_hole(path):
        with (closing(pypdfium2.PdfDocument(path)) as document, closing(document[0]) as page,
              closing(page.get_textpage()) as text_page):
            printed = re.sub(r"\s+", "", text_page.get_text_bounded())
            assert re.search(r"2×[Ø⌀Φφ∅]?6(?:\.0*)?\+0\.018[-+]?0(?:\.0*)?通", printed), printed
            for label in ("2×", "+0.018"):
                with closing(text_page.search(label)) as search:
                    first, length = search.get_next()
                boxes = [text_page.get_charbox(i) for i in range(first, first + length)]
                assert min(box[1] for box in boxes) * MM_PER_POINT > top_edge, (label, boxes, top_edge)
                centers = [(box[1] + box[3]) / 2 for char, box in zip(label, boxes, strict=True) if char != "."]
                assert (max(centers) - min(centers)) * MM_PER_POINT < .8, (label, centers)
        return printed

    printed = verify_printed_hole(pdf)
    released = service.commit("A", verify_drawing_dimensions=True, verify_drawing_views=True)
    archive = Path(released["release"])
    manifest = json.loads((archive / "change_report.json").read_text(encoding="utf-8"))
    relative = released["published_files"][draft["name"]]
    dimension_proof = manifest["release_references"][relative]["drawing_dimension_verification"]
    archived_hole, = dimension_proof["hole_diameters"]["archived"]
    assert archived_hole["ref"] == "SealBore" and archived_hole["diameter_tolerance"] == dimension["diameter_tolerance"]
    archived_pdf = archive / released["published_pdfs"][draft["name"]]
    assert dimension["hole_count"] == archived_hole["hole_count"] == 2
    archived_print = verify_printed_hole(archived_pdf)
    (tmp_path / "hole-deviation-readback.json").write_text(json.dumps(
        {"dimension": dimension, "pdf": str(pdf), "pdf_text": printed, "review": str(review_html),
         "archive": str(archive / "change_report.json"), "archived_diameter": archived_hole,
         "archived_pdf": str(archived_pdf), "archived_pdf_text": archived_print},
        ensure_ascii=False, indent=2), encoding="utf-8")


def test_registered_plate_thickness_keeps_datums_in_the_original_flat_projection():
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir.plate_revision import plan_thickness_dimensions, retain_plate_datum_views
    from cadmcp.ir.resolve import resolve_part

    raw, _, _ = fixture("thickness_datum", precision=True, surface_finish=True)
    draft = DrawingSpec(model=raw["name"], sheet="A3")
    raw["parameters"]["Thickness"] = 12
    before = plan_part_drawing(draft, resolve_part(PartSpec.model_validate(raw)))
    raw["parameters"]["Thickness"] = 16
    after = plan_part_drawing(draft, resolve_part(PartSpec.model_validate(raw)))
    assert next(dim.view for dim in before.dims if dim.ref == "datum:B") == "top"
    assert next(dim.view for dim in after.dims if dim.ref == "datum:B") == "front"
    retain_plate_datum_views(before, after)
    original = next(dim for dim in before.dims if dim.ref == "datum:B")
    retained = next(dim for dim in after.dims if dim.ref == "datum:B")
    assert (retained.view, retained.at, retained.extra["normal"]) == (original.view, original.at, original.extra["normal"])
    original_thickness = {"name": "thickness", "view": "Master view", "kind": "linear", "value_mm": 12.,
                          "associative": True, "nominal": True}
    assert plan_thickness_dimensions(before, after, [original_thickness], {"front": "Master view"}) == {
        ("Master view", "thickness", None): 16.
    }


def test_native_solidworks_gtol_survives_publication_and_thickness_edit(tmp_path):
    from decimal import Decimal

    from cadmcp.adapters.solidworks.gtol import drawing_value, read_frame

    service, target = _licensed_solidworks(tmp_path)
    adapter = target.adapter
    if int(str(adapter.sw.RevisionNumber()).split(".", 1)[0]) < 31:
        pytest.skip("native modern tolerance frame acceptance requires SolidWorks 2023 or later")
    project = "NativePrecisionFrame"
    plate, _, _ = fixture("native_gdt", precision=True)
    expected = planned_plate_tolerances(plate)

    def read_drawing(path):
        adapter.unload_generated([path])
        with adapter._close_opened_documents(), adapter._native_document(path) as ex:
            mm_per_unit = ex._drawing_length_to_mm()
            assert mm_per_unit is not None
            readings = {}
            for sheet in ex._qi(ex.model, "DrawingDoc").GetViews():
                for view in sheet:
                    for obj in view.GetGTols() or ():
                        assert obj.GetFormat() == 2 and obj.GetFrameCount() == 1
                        annotation = obj.GetAnnotation()
                        assert ex._native_annotation_visible(annotation) and not annotation.IsDangling()
                        symbol, value, diameter, datums = read_frame(obj, modern=True)
                        assert symbol not in readings
                        readings[symbol] = value, diameter, datums, bool(ex._native_annotation_targets(annotation))
            expected = {"IGTOL-FLAT": (.01, False, [], True), "IGTOL-PARA": (.02, False, ["A"], True),
                        "IGTOL-POSI": (.05, True, ["A", "B"], False)}
            assert readings == {symbol: (Decimal(drawing_value(mm, mm_per_unit)), diameter, datums, attached)
                                for symbol, (mm, diameter, datums, attached) in expected.items()}

    service.change_begin(project, target=target.id)
    service.build(PartSpec.model_validate(plate))
    drawing = service.build(DrawingSpec(model=plate["name"]))
    assert drawing["rules"]["passed"] and not any(row["rule"] == "D019" for row in drawing["rules"]["findings"])
    issued = service.commit("A", by="QA", verify_drawing_tolerances=True)
    archive = Path(issued["release"]) / issued["published_files"][drawing["name"]]
    baseline = file_digest(archive)
    service.change_begin(project + "Readback", target=target.id)
    read_drawing(archive)
    released_frames = require_native_plate_tolerances(service.open_existing(str(archive), native_readback=True), expected)
    service.change_begin(project, target=target.id, base_revision="A")
    edited = service.set_parameters(plate["name"], {"Thickness": 12}, preserve_native=True)
    assert edited["applied"] and edited["preserved_native"]
    assert edited["drawing_verification"][drawing["name"]]["tolerance_frames_verified_after_save"] == 3
    current = Path(service.get_model(drawing["name"])["file"])
    read_drawing(current)
    require_native_plate_tolerances(service.open_existing(str(current), native_readback=True), expected, baseline=released_frames)
    moved = service.move_plate_holes(plate["name"], [HoleMove(group="Mount", index=2, y=5)])
    drawing_proof = moved["drawing_verification"][drawing["name"]]
    current = Path(drawing_proof["file"])
    assert moved["applied"] and drawing_proof["tolerance_frames_verified_after_save"] == 3
    assert drawing_proof["sha256"] == file_digest(current)
    read_drawing(current)
    require_native_plate_tolerances(service.open_existing(str(current), native_readback=True), expected, baseline=released_frames)
    revised = service.commit("B", by="QA", verify_drawing_tolerances=True)
    assert revised["verified_tolerance_drawings"] == [revised["published_files"][drawing["name"]]]
    assert file_digest(archive) == baseline


def _inspect_reissue_delivery(commit, drawing, plan, preview, *, reference=None):
    root = Path(commit["release"])
    manifest = json.loads((root / "change_report.json").read_text(encoding="utf-8"))
    pdfs = verify_published_drawing_pdfs(commit, manifest, [drawing])
    top = [view for view in plan["views"] if view["type"] == "top"]
    return inspect_drawing_pdf(Path(pdfs[drawing]["file"]), plan["sheet_size"], preview,
                               expected_views=top, reference_preview=reference)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("style", ["ordinate", "table", "pitch", "convert"])
def test_native_solidworks_registered_plate_reissue(tmp_path, legacy, style):
    from scripts.win.accept_commercial import drawing_dimension, require_solidworks_hole_diameter
    from cadmcp.adapters.solidworks import plate_drawing

    service, target = _licensed_solidworks(tmp_path)
    adapter = target.adapter
    hole_table, hole_pitch, converting = style == "table", style == "pitch", style == "convert"
    plate = fixture("sw_reissue")[0]
    if converting:
        plate["base"]["profile"]["width"] = 360
        plate["features"][0]["pattern"].update(nx=16, dx=20, origin=[-150, 0])
    elif hole_pitch:
        plate["features"][0]["pattern"].update(nx=3, dx=25)
    spec = PartSpec.model_validate(plate)
    service.change_begin("SolidWorksReissue", target=target.id)
    original_part = Path(service.build(spec)["file"])
    draft = service.build(DrawingSpec(model=spec.name, hole_table=True if hole_table else "auto",
                                      sheet="A2" if converting else "auto"))
    assert draft["rules"]["passed"], draft
    drawing_name, original_drawing = draft["name"], Path(draft["file"])
    adapter.unload_generated([original_drawing, original_part])
    manual = "Inspection: Verify hole centers before delivery"
    with adapter._release_drawing(original_drawing, {original_part}, readonly=False) as ex:
        native = ex._qi(ex.model, "DrawingDoc")
        assert native.ActivateSheet(native.GetSheetNames()[0])
        ex.model.ClearSelection2(True)
        note = ex.model.InsertNote(manual)
        assert note is not None
        annotation = note.GetAnnotation()
        assert annotation.SetPosition2(0.06, 0.055, 0)
        text_format = annotation.GetTextFormat(0)
        text_format.Bold = True
        assert annotation.SetTextFormat(0, False, text_format)
        recipe = plate_drawing.read_recipe(ex)
        assert recipe is not None
        if hole_pitch:
            assert recipe["pitches"]["Mount.pitch"]["value"] == 50
        if converting:
            assert recipe["pitches"]["Mount.pitch"]["value"] == 300
        if legacy:
            properties = ex.model.Extension.CustomPropertyManager("")
            properties.Delete2(plate_drawing.MARKER)
            assert plate_drawing.read_recipe(ex) is None
        ex.op_save_document()
    baseline = service.commit("A")
    archive = Path(baseline["release"])
    original_hashes = {archive / rel: file_digest(archive / rel)
                       for rel in [*baseline["published_files"].values(), *baseline["published_pdfs"].values()]}
    baseline_preview = tmp_path / "sw-plate-a.png"
    if hole_table:
        _inspect_reissue_delivery(baseline, drawing_name, service.get_model(drawing_name)["plan"], baseline_preview)
    restored = service.change_begin("SolidWorksReissue", base_revision="A")
    assert restored["ok"] and restored["spec_sha256_verified"]
    part = Path(service.get_model(spec.name)["file"])
    drawing = Path(service.get_model(drawing_name)["file"])
    try:
        with adapter._release_drawing(drawing, {part}, readonly=True) as ex:
            assert plate_drawing.read_recipe(ex) == (None if legacy else recipe)
            preserved = plate_drawing.content(ex, recipe, replacing_locations=converting)
        original = adapter.read_native(part)
        assert adapter.capabilities()["revise_plate_holes"] == "partial"
        destination = [-130, 8] if converting else [-30, 12] if hole_table else [-5, 5]
        move = HoleMove(group="Mount", index=2, x=destination[0], y=destination[1])
        dry = service.move_plate_holes(spec.name, [move], dry_run=True)
        assert dry["ok"] and dry["planned_dependents"] == [drawing.stem]
        revised = service.move_plate_holes(spec.name, [move])
        assert revised["applied"] and revised["rebuilt_dependents"] == [drawing.stem]
        assert Path(revised["drawing_pdfs"][drawing_name]).read_bytes().startswith(b"%PDF-")
        updated = adapter.read_native(part)
        expected = [[-150 + 20 * i, 8 if i == 1 else 0] for i in range(16)] if converting else [
            [-25, 0], destination, *([[25, 0]] if hole_pitch else []),
        ]
        assert [h["center_mm"] for h in updated["holes"]] == [pytest.approx(center) for center in expected]
        assert [h["position_dimensions"] for h in updated["holes"]] == [h["position_dimensions"] for h in original["holes"]]
        check = adapter.read_native(drawing)
        require_references(check, {part})
        assert check["dangling"] == 0 and manual in check["note_texts"]
        if converting:
            rows = {tag: (float(x), float(y)) for tag, x, y, _ in check["hole_table_rows"]}
            assert len(rows) == 16 and {tag: rows[tag] for tag in ("A1", "A2", "A16")} == {
                "A1": (30, 25), "A2": (50, 33), "A16": (330, 25),
            }
            assert check["hole_row_pitches"] == []
            assert not any(row["kind"] == "ordinate" for row in check["dimensions"])
            require_solidworks_hole_diameter(check, 7, count=16)
        elif hole_table:
            rows = {tag: (float(x), float(y), size) for tag, x, y, size in check["hole_table_rows"]}
            sizes = {row["tag"]: row["size"] for row in recipe["hole_table"]["rows"]}
            assert rows == {"A1": (15., 25., sizes["A1"]), "A2": (10., 37., sizes["A2"])}
        else:
            require_solidworks_hole_diameter(check, 7, count=3 if hole_pitch else 2)
            for value in (15, 25, 30, 35):
                drawing_dimension(check, value, "ordinate")
            if hole_pitch:
                drawing_dimension(check, 65, "ordinate")
                assert check["hole_row_pitches"] == []
        adapter.unload_generated([drawing, part])
        with adapter._release_drawing(drawing, {part}, readonly=True) as ex:
            revised_recipe = plate_drawing.read_recipe(ex)
            assert plate_drawing.content(ex, revised_recipe, replacing_locations=converting) == preserved
            if not converting:
                assert [group["datum"] for group in revised_recipe["groups"]] == [group["datum"] for group in recipe["groups"]]
        released = service.commit("B")
        release = Path(released["release"])
        if hole_table:
            printed = _inspect_reissue_delivery(released, drawing_name, service.get_model(drawing_name)["plan"],
                                                tmp_path / "sw-plate-b.png", reference=baseline_preview)
            assert printed["printed_views"][0]["changed"]
        for item, fmt, signature in ((drawing, "pdf", b"%PDF-"), (part, "step", b"ISO-10303-21;")):
            artifact = service.export_release(str(release / item.name), fmt)
            assert Path(artifact["file"]).read_bytes().startswith(signature)
        if hole_table:
            continued = service.change_begin("SolidWorksReissue", base_revision="B")
            assert continued["ok"] and continued["spec_sha256_verified"]
            rows = service.get_model(drawing_name)["plan"]["hole_table"]
            assert [(row["tag"], row["index"], row["x"], row["y"]) for row in rows] == [
                ("A1", 1, 15., 25.), ("A2", 2, 10., 37.),
            ]
        if converting:
            assert service.change_begin("SolidWorksReissue", base_revision="B")["ok"]
            plan = service.get_model(drawing_name)["plan"]
            assert plan["hole_table_box"] == pytest.approx(check["hole_table_box"])
            assert [(row["tag"], row["index"]) for row in plan["hole_table"]] == [(f"A{i}", i) for i in range(1, 17)]
        if hole_pitch:
            assert service.change_begin("SolidWorksReissue", base_revision="B")["ok"]
            assert service.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, x=0, y=0)])["applied"]
            working = Path(service.get_model(drawing_name)["file"])
            master = Path(service.get_model(spec.name)["file"])
            try:
                checked = adapter.read_native(working)
                reused, = checked["hole_row_pitches"]
                assert reused["value"] == 50 and reused["prefix"] == "2×25(=" and manual in checked["note_texts"]
            finally:
                adapter.unload_generated([working, master])
        assert all(file_digest(file) == digest for file, digest in original_hashes.items())
    finally:
        adapter.unload_generated([drawing, part])


def test_native_solidworks_shaft_revision_and_export(tmp_path):
    service, target = _licensed_solidworks(tmp_path)
    adapter = target.adapter
    service.change_begin("SolidWorksShaft", target=target.id)
    spec = PartSpec.model_validate(hollow_shaft_fixture("sw"))
    part = Path(service.build(spec)["file"])
    draft = service.build(DrawingSpec(model=spec.name, broken_view=False))
    assert draft["rules"]["passed"], draft
    drawing = Path(draft["file"])

    def read(directory, seat, diameter):
        native_part = directory / part.name
        native_drawing = directory / drawing.name
        try:
            figure = service.open_existing(str(native_drawing), native_readback=True)
            require_references(figure, {native_part})
            require_solidworks_shaft_section(figure, seat, diameter, 0.015 if diameter == 10 else 0.018)
            model = service.open_existing(str(native_part), native_readback=True)
            require_stepped_shaft(model, seat, diameter)
            assert model["end_datum_mm"] == pytest.approx(seat + 62)
            return figure, model
        finally:
            adapter.unload_generated([native_drawing, native_part])

    adapter.unload_generated([drawing, part])
    read(part.parent, 20, 10)
    assert drawing.stem in service.set_parameters(spec.name, {"SeatLength": 22})["rebuilt_dependents"]
    adapter.unload_generated([drawing, part])
    _, working = read(part.parent, 22, 10)
    control = working["shaft_controls"]["ShaftL1@SK_Shaft"]
    revised = service.edit_existing(part.name, [{"op": "set_dimension", "name": control, "value": 23}])
    assert revised["applied"] and revised["rules"]["passed"], revised
    before, _ = read(part.parent, 23, 10)
    manual = "Shop inspection: deburr bore before gauging"
    ex = adapter._executor()
    try:
        ex.op_open_document(str(drawing))
        native = ex._qi(ex.model, "DrawingDoc")
        assert native.ActivateSheet(native.GetSheetNames()[0])
        ex.model.ClearSelection2(True)
        note = ex.model.InsertNote(manual)
        assert note is not None and note.GetAnnotation().SetPosition2(0.06, 0.055, 0)
        ex.op_save_document()
    finally:
        adapter.unload_generated([drawing, part])
    working_digest = file_digest(drawing)
    committed = service.commit("A")
    assert not committed["specs_reusable"] and committed["native_only_models"] == [spec.name]
    release = Path(committed["release"])
    adapter.unload_generated([drawing, part])
    released = [release / path.name for path in (drawing, part)]
    digests = {path: file_digest(path) for path in released}
    archived, _ = read(release, 23, 10)
    assert manual in archived["note_texts"] and file_digest(drawing) == working_digest
    verify_updated_dimension(before, archived, 85, 85)
    previous, working = read(part.parent, 23, 10)
    controls = working["shaft_controls"]
    edit = service.edit_existing(part.name, [
        {"op": "set_dimension", "name": controls["ShaftL1@SK_Shaft"], "value": 25},
        {"op": "set_dimension", "name": controls[BORE_DIM], "value": 12},
    ])
    assert edit["applied"] and edit["rules"]["passed"], edit
    refresh, = [row for row in edit["refreshed"] if row["file"] == drawing.name]
    assert refresh["status"] == "ok" and refresh["dangling"] == 0
    assert refresh["exports"] == [str(drawing.with_suffix(".pdf"))]
    plan = service.get_model(draft["name"])["plan"]
    preview = tmp_path / "solidworks-native-edit.png"
    rendered = inspect_drawing_pdf(Path(refresh["exports"][0]), plan["sheet_size"], preview)
    inspect_work_order_shaft_print(preview, rendered["size_mm"], plan["views"], 25, 12)
    edited, _ = read(part.parent, 25, 12)
    verify_updated_dimension(previous, edited, 85, 87)
    verify_updated_dimension(previous, edited, 10, 12, "diameter")
    for native, fmt, header in ((released[0], "pdf", b"%PDF-"), (released[1], "step", b"ISO-10303-21;")):
        artifact = service.export_release(str(native), fmt)
        assert artifact["source_sha256"] == digests[native]
        with Path(artifact["file"]).open("rb") as handle:
            assert handle.read(len(header)) == header
        if fmt == "pdf":
            preview = tmp_path / "solidworks-archive.png"
            rendered = inspect_drawing_pdf(Path(artifact["file"]), plan["sheet_size"], preview)
            inspect_work_order_shaft_print(preview, rendered["size_mm"], plan["views"], 23, 10)
    assert {path: file_digest(path) for path in released} == digests


def _licensed_creo(tmp_path):
    config = os.environ.get("CADMCP_CREO_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_CREO_TEST_CONFIG to run against licensed Creo and Toolkit")
    policy = tmp_path / "policy.yaml"
    policy.write_text("{}\n", encoding="utf-8")
    service = CadService.from_config(config, str(policy), str(tmp_path / "workspace"))
    target = next((t for t in service.targets.values() if t.adapter.cad == "creo"
                   and t.adapter.info()["adapter"] == "creoson+toolkit"), None)
    assert target is not None, service.list_targets()
    return service, target


def test_native_creo_gtol_survives_publication_and_thickness_edit(tmp_path):
    from cadmcp.adapters.creo.drawing import require_native_gtol
    from cadmcp.adapters.creo.files import document_name

    service, target = _licensed_creo(tmp_path)
    adapter = target.adapter
    project = "NativeCreoPrecisionFrame"
    plate, _, _ = fixture("native_gdt", precision=True)
    expected_frames = planned_plate_tolerances(plate)

    def read_drawing(path, records):
        adapter.unload_generated([path])
        with adapter._loaded_document(path) as name:
            readbacks = []
            for row in records:
                native_id = row["result"]["id"]
                actual = adapter.tk.call("drw.gtol_readback", drawing=Path(document_name(name)).stem,
                                         view=row["args"]["view"], id=native_id)
                assert require_native_gtol(actual, row["args"]) == native_id
                readbacks.append(actual)
        return readbacks

    service.change_begin(project, target=target.id)
    service.build(PartSpec.model_validate(plate))
    drawing = service.build(DrawingSpec(model=plate["name"]))
    assert drawing["rules"]["passed"], drawing
    log = json.loads(Path(drawing["regen"]["oplog"]).read_text(encoding="utf-8"))
    records = [row for row in log if row["op"] == "tk.drw.gtol"]
    assert len(records) == 3 and all(row["ok"] for row in records)
    expected = {"flatness": (.01, False, [], True), "parallelism": (.02, False, ["A"], True),
                "position": (.05, True, ["A", "B"], False)}
    assert {row["args"]["type"]: (row["args"]["value"], row["args"]["diameter"], row["args"]["datums"],
                                  row["args"]["at"] is not None) for row in records} == expected

    issued = service.commit("A", by="QA", verify_drawing_tolerances=True)
    archive = Path(issued["release"]) / issued["published_files"][drawing["name"]]
    baseline = file_digest(archive)
    service.change_begin(project + "Readback", target=target.id)
    archived = read_drawing(archive, records)
    released_frames = require_native_plate_tolerances(service.open_existing(str(archive), native_readback=True), expected_frames)
    service.change_begin(project, target=target.id, base_revision="A")
    edited = service.set_parameters(plate["name"], {"Thickness": 12}, preserve_native=True)
    assert edited["applied"] and edited["preserved_native"]
    assert edited["drawing_verification"][drawing["name"]]["tolerance_frames_verified_after_save"] == 3
    current = Path(service.get_model(drawing["name"])["file"])
    updated = read_drawing(current, records)
    require_native_plate_tolerances(service.open_existing(str(current), native_readback=True), expected_frames, baseline=released_frames)
    moved = service.move_plate_holes(plate["name"], [HoleMove(group="Mount", index=2, y=5)])
    drawing_proof = moved["drawing_verification"][drawing["name"]]
    current = Path(drawing_proof["file"])
    assert moved["applied"] and drawing_proof["tolerance_frames_verified_after_save"] == 3
    assert drawing_proof["sha256"] == file_digest(current)
    after_move = read_drawing(current, records)
    require_native_plate_tolerances(service.open_existing(str(current), native_readback=True), expected_frames, baseline=released_frames)
    revised = service.commit("B", by="QA", verify_drawing_tolerances=True)
    assert revised["verified_tolerance_drawings"] == [revised["published_files"][drawing["name"]]]
    assert file_digest(archive) == baseline
    (tmp_path / "native-creo-gtol-evidence.json").write_text(
        json.dumps({"archive_sha256": baseline, "archived": archived, "updated": updated, "after_move": after_move}, indent=2),
        encoding="utf-8")


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_native_archive_continuation(tmp_path, cad):
    from uuid import uuid4

    connect = _licensed_solidworks if cad == "solidworks" else _licensed_creo
    service, target = connect(tmp_path)
    project = "NativeArchiveContinuation"
    service.change_begin(project, target=target.id)
    plate, pad, assembly = fixture("native_" + uuid4().hex[:6])
    assembly["parameters"]["Seat"] = -6
    parts = {spec["name"]: service.build(PartSpec.model_validate(spec)) for spec in (plate, pad)}
    master = service.build(AssemblySpec.model_validate(assembly))
    draws = {name: service.build(DrawingSpec(model=name, title_block={"designer": "QA"})) for name in (*parts, master["name"])}
    models = {**parts, master["name"]: master, **{row["name"]: row for row in draws.values()}}
    assert all(row["rules"]["passed"] for row in models.values())
    plate_name, pad_name, asm_name = plate["name"], pad["name"], assembly["name"]
    plate_drawing, asm_drawing, pad_drawing = (draws[name]["name"] for name in (plate_name, asm_name, pad_name))
    dependencies = {asm_name: {plate_name, pad_name}, **{row["name"]: {name} for name, row in draws.items()}}
    plans = {name: service.get_model(name)["plan"] for name in (plate_drawing, asm_drawing)}
    native_names = {plate_name, asm_name, plate_drawing, asm_drawing}
    reusable_names = {pad_name, pad_drawing}
    parameter = "Thickness" if cad == "solidworks" else "THICKNESS"

    def edit(filename, value):
        edits = [{"op": "set_variable", "name": parameter, "value": value}]
        intended = service.edit_existing(filename, edits, dry_run=True)
        assert intended["ok"] and not intended["applied"], intended
        result = service.edit_existing(filename, edits)
        assert result["applied"] and result["rules"]["passed"], result
        refreshed = {target.adapter.document_key(Path(row["file"]))[1]: row for row in result["refreshed"]}
        for name in (asm_name, plate_drawing, asm_drawing):
            key = target.adapter.document_key(Path(models[name]["file"]))[1]
            assert refreshed[key]["status"] in {"ok", "warnings"} and not refreshed[key].get("dangling"), result
        return result

    def read_release(commit, history, thickness):
        root = Path(commit["release"])
        manifest = json.loads((root / "change_report.json").read_text(encoding="utf-8"))
        hashes = _revision_hashes(root, manifest)
        files = {name: root / relative for name, relative in commit["published_files"].items()}
        files.update({name: root / row["file"] for name, row in commit.get("native_models", {}).items()})
        assert files.keys() == models.keys()
        order = [asm_drawing, plate_drawing, pad_drawing, asm_name, plate_name, pad_name]
        readings = {}
        try:
            for name in order:
                kind = models[name]["kind"]
                path = files[name]
                readback = readings[name] = service.open_existing(str(path), native_readback=True)
                require_native(readback, path, kind)
                if name in dependencies:
                    require_references(readback, {files[dep] for dep in dependencies[name]})
                if kind == "drawing":
                    assert not readback.get("dangling") and readback["view_count"] > 0
                    require_drawing_revisions(readback, history)
        finally:
            target.adapter.unload_generated([files[name] for name in order])
        require_bbox(readings[plate_name], (80, 50, thickness))
        require_plate_holes(readings[plate_name], thickness, 7)
        require_bbox(readings[asm_name], (80, 50, thickness + 6))
        return root, manifest, hashes, files, readings

    first_edit = edit(Path(parts[plate_name]["file"]).name, 12)
    a = service.commit("A", "Set plate thickness to 12 mm", "QA", verify_assembly_bom=True)
    assert a["specs_reusable"] is False and a["native_only_models"] == [plate_name]
    service.change_begin("NativeArchiveReadbackA", target=target.id)
    a_root, a_manifest, a_hashes, _, before = read_release(a, [a["revision_entry"]], 12)

    service, target = connect(tmp_path)
    resumed = service.change_begin(project, target=target.id, base_revision="A")
    assert set(resumed["restored_native_models"]) == native_names
    assert set(resumed["restored_models"]) == reusable_names
    interference_a = service.interference(name=asm_name)
    assert interference_a["method"] == "exact" and interference_a["count"] == 0 and not interference_a.get("unconfirmed_interferences")
    assert len(interference_a["native_sha256"]) == 3
    bom_a = service.export_bom(name=asm_name, fmt="csv", drawing=resumed["restored_native_models"][asm_drawing]["file"])
    assert bom_a["bom_source"] == "cad" and bom_a["native_sha256"] == interference_a["native_sha256"]
    assert {row["part_no"]: row["total_qty"] for row in bom_a["bom"]} == {"ACP-01": 1, "ACP-02": 1}
    second_edit = edit(resumed["restored_native_models"][plate_name]["file"], 16)
    b = service.commit("B", "Set plate thickness to 16 mm", "QA", verify_assembly_bom=True)
    assert set(b["native_models"]) == native_names and set(b["published_files"]) == reusable_names
    service.change_begin("NativeArchiveReadbackB", target=target.id)
    b_root, b_manifest, b_hashes, b_files, after = read_release(b, [a["revision_entry"], b["revision_entry"]], 16)
    assert b_manifest["base_revision"] == "A"
    plate_file = b_files[plate_name].relative_to(b_root).as_posix()
    proof = b_manifest["verified_native_edits"][plate_file]
    assert proof["sha256"] == b_hashes[plate_file]
    assert any(row["name"] == parameter and row["op"] == "set_variable" and row["actual"] == pytest.approx(16)
               for configuration in proof["configurations"] for row in configuration["commands"])

    pdf_evidence = {}
    for name, old, new in ((plate_drawing, 12, 16), (asm_drawing, 18, 22)):
        verify_updated_dimension(before[name], after[name], old, new)
        b_drawing = b_files[name]
        relative = b_drawing.relative_to(b_root).as_posix()
        b_pdf = b_root / b["native_drawing_pdfs"][relative]
        replay = service.export_release(str(b_drawing), "pdf")
        assert replay["pdf_comparison"]["rendered_pages_match"] is True
        assert replay["pdf_comparison"]["archived_pdf_sha256"] == b_hashes[b_pdf.relative_to(b_root).as_posix()]
        a_preview, b_preview = (tmp_path / f"{name}-{rev}.png" for rev in ("A", "B"))
        plan = plans[name]
        front = [view for view in plan["views"] if view["type"] == "front"]
        inspect_drawing_pdf(a_root / a["published_pdfs"][name], plan["sheet_size"], a_preview, expected_views=front)
        pdf_evidence[name] = inspect_drawing_pdf(b_pdf, plan["sheet_size"], b_preview,
                                                 expected_views=front, reference_preview=a_preview)

    service, target = connect(tmp_path)
    reopened = service.change_begin(project, target=target.id, base_revision="B")
    assert reopened["restored_native_models"] == b["native_models"]
    assert set(reopened["restored_models"]) == reusable_names
    interference_b = service.interference(file=reopened["restored_native_models"][asm_name]["file"])
    assert interference_b["method"] == "exact" and interference_b["count"] == 0 and not interference_b.get("unconfirmed_interferences")
    assert len(interference_b["native_sha256"]) == 3
    bom_b = service.export_bom(file=reopened["restored_native_models"][asm_name]["file"],
                               drawing=reopened["restored_native_models"][asm_drawing]["file"])
    assert bom_b["bom_source"] == "cad" and bom_b["native_sha256"] == interference_b["native_sha256"]
    assert {row["part_no"]: row["total_qty"] for row in bom_b["bom"]} == {"ACP-01": 1, "ACP-02": 1}
    for result in (bom_a, bom_b):
        comparison = result["drawing_bom_verification"]
        assert comparison["sha256"] == file_digest(Path(comparison["file"]))
        assert {row["part_no"]: row["qty"] for row in comparison["rows"]} == {"ACP-01": 1, "ACP-02": 1}
    assert [(row["item"], row["part_no"]) for row in bom_a["drawing_bom_verification"]["rows"]] == [
        (row["item"], row["part_no"]) for row in bom_b["drawing_bom_verification"]["rows"]]
    archived_boms = {}
    for version, commit, manifest, hashes, exported in (("A", a, a_manifest, a_hashes, bom_a), ("B", b, b_manifest, b_hashes, bom_b)):
        drawing, = commit["published_boms"]
        proof = manifest["assembly_bom_verifications"][drawing]
        assert proof["native_sha256"][drawing] == hashes[drawing]
        assert proof["workbook"]["file"] == commit["published_boms"][drawing]
        assert proof["workbook"]["sha256"] == hashes[proof["workbook"]["file"]]
        assert [(row["item"], row["part_no"], row["qty"]) for row in proof["rows"]] == [
            (row["item"], row["part_no"], row["qty"]) for row in exported["drawing_bom_verification"]["rows"]]
        archived_boms[version] = proof
    assert _revision_hashes(a_root, a_manifest) == a_hashes and _revision_hashes(b_root, b_manifest) == b_hashes
    (tmp_path / "native-archive-evidence.json").write_text(json.dumps({
        "target": target.describe(), "releases": {str(a_root): a_hashes, str(b_root): b_hashes},
        "edits": [first_edit, second_edit], "native_readback": {"A": before, "B": after}, "pdfs": pdf_evidence,
        "restored": {"A": resumed, "B": reopened}, "interference": {"A": interference_a, "B": interference_b},
        "bom": {"A": bom_a, "B": bom_b}, "published_boms": archived_boms,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_native_registered_plate_thickness_rejects_assembly_interference(tmp_path, cad):
    service, target = (_licensed_solidworks if cad == "solidworks" else _licensed_creo)(tmp_path)
    plate, pad, assembly = fixture("thickness_collision")
    assembly["parameters"]["Seat"] = 8  # Face contact at 8 mm, solid penetration at 12 mm.
    service.change_begin("ThicknessCollision", target=target.id)
    files = [Path(service.build(PartSpec.model_validate(spec))["file"]) for spec in (plate, pad)]
    files.append(Path(service.build(AssemblySpec.model_validate(assembly))["file"]))
    target.adapter.unload_generated(list(reversed(files)))
    before = service.interference(assembly["name"])
    assert before["method"] == "exact" and before["count"] == 0 and not before.get("unconfirmed_interferences")
    work = files[0].parent
    hashes = {path: file_digest(path) for path in work.iterdir() if path.is_file()}
    with pytest.raises(CadError, match="native interference increased between") as rejected:
        service.set_parameters(plate["name"], {"Thickness": 12}, preserve_native=True)
    match = re.fullmatch(r"0 → ([0-9.]+) mm³", rejected.value.hint)
    assert match and float(match[1]) == pytest.approx(1440, abs=0.2)
    assert {path: file_digest(path) for path in work.iterdir() if path.is_file()} == hashes
    assert service.get_model(plate["name"])["spec"]["parameters"]["Thickness"] == 8
    assert service.interference(assembly["name"])["count"] == 0


def plate_pin_fixture(prefix):
    plate, pin, assembly = fixture(prefix)
    pin.update(title="定位销", base={"type": "extrude", "thickness": 10, "profile": {"shape": "circle", "diameter": 5}})
    assembly["parameters"] = {}
    assembly["components"][1] = {"id": "pin", "source": f"part:{pin['name']}",
                                 "place": {"to": "base.CS_Origin", "offset": [25, 0, -1]}}
    return plate, pin, assembly


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_native_registered_hole_move_rejects_pin_interference(tmp_path, cad):
    service, target = (_licensed_solidworks if cad == "solidworks" else _licensed_creo)(tmp_path)
    plate, pin, assembly = plate_pin_fixture("pin_collision")
    service.change_begin("PinCollision", target=target.id)
    parts = [service.build(PartSpec.model_validate(spec)) for spec in (plate, pin)]
    drawing = service.build(DrawingSpec(model=plate["name"], title_block={"designer": "CADMCP"}))
    assert drawing["rules"]["passed"], drawing
    assembled = service.build(AssemblySpec.model_validate(assembly))
    target.adapter.unload_generated([Path(item["file"]) for item in (drawing, assembled, *parts)])
    baseline = service.interference(assembly["name"])
    assert baseline["method"] == "exact" and baseline["count"] == 0 and not baseline.get("unconfirmed_interferences")
    work = Path(drawing["file"]).parent
    assert (work / f"{drawing['name']}.pdf").is_file()
    hashes = {path: file_digest(path) for path in work.iterdir() if path.is_file()}

    move = HoleMove(group="Mount", index=2, y=10)
    preflight = service.move_plate_holes(plate["name"], [move], dry_run=True)
    assert preflight["ok"] and not preflight["applied"]
    with pytest.raises(CadError, match="native interference increased between") as rejected:
        service.move_plate_holes(plate["name"], [move])
    match = re.fullmatch(r"0 → ([0-9.]+) mm³", rejected.value.hint)
    assert match and float(match[1]) == pytest.approx(50 * math.pi, abs=0.2)
    assert {path: file_digest(path) for path in work.iterdir() if path.is_file()} == hashes
    assert service.get_model(plate["name"])["spec"]["features"][0]["position_overrides"] == {}
    assert service.interference(assembly["name"])["count"] == 0


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_native_registered_hole_move_preserves_assembly_drawing(tmp_path, cad):
    service, target = (_licensed_solidworks if cad == "solidworks" else _licensed_creo)(tmp_path)
    adapter = target.adapter
    project = "AssemblyReissue"
    plate, pad, assembly = fixture("assembly_reissue")
    assembly["parameters"]["Seat"] = -6
    step_config = os.environ.get("CADMCP_FREECAD_TEST_CONFIG")
    delivery = {"verify_drawing_views": True, "verify_drawing_freshness": True, "verify_drawing_dimensions": True}
    if step_config:
        service.policy.step_validator_config = Path(step_config).resolve()
        delivery["step_models"] = [assembly["name"], plate["name"]]
    service.change_begin(project, target=target.id)
    plate_path = Path(service.build(PartSpec.model_validate(plate))["file"])
    pad_path = Path(service.build(PartSpec.model_validate(pad))["file"])
    assembly_path = Path(service.build(AssemblySpec.model_validate(assembly))["file"])
    drawing = service.build(DrawingSpec(model=assembly["name"], title_block={"designer": "CADMCP"}))
    assert drawing["rules"]["passed"], drawing
    planned_views = service.get_model(drawing["name"])["plan"]["views"]
    expected_views = [" ".join(filter(None, (view["type"], view["label"]))) for view in planned_views]
    path = Path(drawing["file"])
    adapter.unload_generated([path, assembly_path, plate_path, pad_path])
    label = "QA inspect assembled fixture"
    if cad == "solidworks":
        with adapter._release_drawing(path, {assembly_path}, readonly=False) as ex:
            note = ex.model.InsertNote(label)
            assert note is not None and note.GetAnnotation().SetPosition2(.035, .025, 0.)
            ex.op_save_document()
    else:
        with adapter._release_drawing(path, {assembly_path}) as name:
            adapter.c.file_display(file_=name, activate=True)
            adapter.tk.call("drw.note", drawing=Path(name).stem, text=label, at=[35, 25])
            adapter.c.file_save(file_=name)

    def read(release):
        root = Path(release["release"])
        native = tuple(root / release["published_files"][name] for name in (drawing["name"], assembly["name"], plate["name"], pad["name"]))
        manifest = json.loads((root / "change_report.json").read_text(encoding="utf-8"))
        assert release["regenerated_drawings"] == [native[0].name]
        regenerated = manifest["release_references"][native[0].name]["drawing_regeneration_verification"]
        assert regenerated["native_content_match"] and regenerated["rendered_pages_match"]
        assert regenerated["native_sha256"] == {path.name: file_digest(path) for path in native}
        print_proof = verify_published_drawing_pdfs(release, manifest, [drawing["name"]],
                                                  require_views=True, require_regeneration=True, require_native_layout=True,
                                                  require_dimensions=True)
        assert print_proof[drawing["name"]]["native_drawing_layout"]["native_sha256"] == regenerated["native_sha256"]
        assert print_proof[drawing["name"]]["native_drawing_layout"]["projection"] == "first_angle"
        assert [view["view"] for view in print_proof[drawing["name"]]["printed_views"]] == expected_views
        if step_config:
            steps = manifest["verified_step_exports"]
            assert set(steps) == {native[1].name, native[2].name}
            for document, count in zip(native[1:3], (2, 1), strict=True):
                proof = steps[document.name]
                step = proof["step"]
                assert proof["geometry"]["solid_count"] == count and proof["engine"]["cad"] == "freecad"
                assert proof["native_sha256"][document.name] == file_digest(document)
                assert release["published_steps"][document.name] == step["file"]
                assert file_digest(root / step["file"]) == step["sha256"]
        try:
            picture = adapter.read_native(native[0])
            require_references(picture, {native[1]})
            assert label in picture["note_texts"]
            assert picture["native_bom"]["balloons"]
            assert picture["native_bom"]["tables" if cad == "solidworks" else "rows"]
            fixture_model = adapter.capture_plate_dependent(native[1])
            require_references(fixture_model.report, set(native[2:]))
            return native, picture, fixture_model.content
        finally:
            adapter.unload_generated(list(native))

    initial, before, instances = read(service.commit("A", **delivery))
    archive = initial[0].parent
    initial_manifest = json.loads((archive / "change_report.json").read_text(encoding="utf-8"))
    hashes = _revision_hashes(archive, initial_manifest)
    service.change_begin(project, target=target.id, base_revision="A")
    result = service.move_plate_holes(plate["name"], [HoleMove(group="Mount", index=2, y=5)])
    assert result["applied"] and set(result["rebuilt_dependents"]) == {assembly["name"], drawing["name"]}
    assert all(row["interferences"] == [] for row in result["assembly_verification"][assembly["name"]].values())
    published, after, positions = read(service.commit("B", **delivery))
    assert instances == positions and after["native_bom"] == before["native_bom"]
    assert _revision_hashes(archive, initial_manifest) == hashes
    package = service.pack_release(project, "B")
    package_root = Path(package["directory"])
    assert all(package["files"][path.name]["archive_sha256"] == file_digest(path) for path in published)
    for relative, proof in package["files"].items():
        assert file_digest(package_root / relative) == proof["sha256"]
    assert package["files"][published[0].name]["references"] == [published[1].name]
    assert set(package["files"][published[1].name]["references"]) == {path.name for path in published[2:]}
    incoming = package_root.rename(package_root.with_name("received-transfer"))
    assert not package_root.exists()
    service.change_begin("DeliveryReceipt", target=target.id)
    receipt = service.receive_delivery(str(incoming))
    receipt_root = Path(receipt["directory"])
    assert receipt["source_delivery_report_sha256"] == file_digest(incoming / "delivery_report.json")
    assert receipt["files"].keys() == package["files"].keys()
    for relative, proof in receipt["files"].items():
        assert file_digest(receipt_root / relative) == proof["sha256"]
        assert file_digest(incoming / relative) == proof["received_sha256"] == package["files"][relative]["sha256"]
    assert receipt["files"][published[0].name]["references"] == [published[1].name]
    assert set(receipt["files"][published[1].name]["references"]) == {path.name for path in published[2:]}
    for evidence, root in ((package, incoming), (receipt, receipt_root)):
        proof = evidence["drawing_print_verifications"][published[0].name]
        assert proof["rendered_pages_match"] and proof["page_count"] == 1
        assert proof["native_sha256"] == {path.name: file_digest(root / path.name) for path in published}
        assert proof["pdf"]["sha256"] == file_digest(root / proof["pdf"]["file"])
    state = receipt["files"][published[1].name]["native_readback"]["assembly_state"]
    assert len(state["occurrences"]) == 2 and state["features"]
    assert state == package["files"][published[1].name]["native_readback"]["assembly_state"]
    if cad == "creo":
        assert len(state["constraints"]) == 2 and all(constraints for _, constraints in state["constraints"])
    if step_config:
        latest = json.loads((published[0].parent / "change_report.json").read_text(encoding="utf-8"))
        assert latest["verified_step_exports"][published[1].name]["step"]["sha256"] != (
            initial_manifest["verified_step_exports"][initial[1].name]["step"]["sha256"])
        assert {proof["step"]["file"] for proof in latest["verified_step_exports"].values()} <= package["files"].keys()
    pdf = service.export_release(str(published[0]), "pdf")
    assert Path(pdf["file"]).read_bytes().startswith(b"%PDF-")

    # Continue at a recipient release root with no local sender archives.
    service.policy.release_root = tmp_path / "recipient-vault"
    resumed = service.change_begin(project, target=target.id, base_delivery=str(receipt_root))
    assert resumed["base_revision"] == "B" and set(resumed["restored_models"]) == {
        plate["name"], pad["name"], assembly["name"], drawing["name"]}
    work = Path(resumed["workspace"]) / "work"
    workspace_proof = resumed["restored_drawing_print_verifications"][published[0].name]
    assert workspace_proof["rendered_pages_match"] and workspace_proof["page_count"] == 1
    assert workspace_proof["native_sha256"] == {path.name: file_digest(work / path.name) for path in published}
    assert workspace_proof["pdf"] == receipt["drawing_print_verifications"][published[0].name]["pdf"]
    received_edit = service.move_plate_holes(plate["name"], [HoleMove(group="Mount", index=2, y=7)])
    assert received_edit["applied"] and set(received_edit["rebuilt_dependents"]) == {assembly["name"], drawing["name"]}
    final = service.commit("C", **delivery)
    final_native, drawing_c, positions_c = read(final)
    assert positions_c == positions and drawing_c["native_bom"] == after["native_bom"]
    try:
        require_plate_holes(adapter.read_native(final_native[2]), 8, 7, centers=((-25, 0), (25, 7)))
    finally:
        adapter.unload_generated([final_native[2]])
    final_root = Path(final["release"])
    final_manifest = json.loads((final_root / "change_report.json").read_text(encoding="utf-8"))
    assert final_manifest["base_revision"] == "B" and final_manifest["base_delivery"] == resumed["base_delivery"]
    restored, = [entry for entry in final_manifest["history"] if entry["op"] == "restore_delivery"]
    assert restored["result"]["drawing_print_verifications"] == resumed["restored_drawing_print_verifications"]
    assert [entry["rev"] for entry in final_manifest["revision_history"]] == ["A", "B", "C"]
    require_drawing_revisions(drawing_c, final_manifest["revision_history"])
    assert not (final_root.parent / "A").exists() and not (final_root.parent / "B").exists()
    assert all(file_digest(receipt_root / relative) == proof["sha256"] for relative, proof in receipt["files"].items())


@pytest.mark.parametrize("style", ["ordinate", "pitch", "table"])
def test_native_creo_plate_reissue_preserves_original_drawing(tmp_path, style):
    from cadmcp.adapters.creo.files import CreoSave
    from scripts.win.accept_commercial import drawing_dimension, require_new_creo_iteration

    service, target = _licensed_creo(tmp_path)
    adapter = target.adapter
    project = "CreoPlateReissue"
    service.change_begin(project, target=target.id)
    plate = fixture("creoplate")[0]
    if style == "pitch":
        plate["features"][0]["pattern"].update(nx=3, dx=25)
    spec = PartSpec.model_validate(plate)
    part = Path(service.build(spec)["file"])
    built = service.build(DrawingSpec(model=spec.name, hole_table=True if style == "table" else "auto",
                                      title_block={"designer": "CADMCP"}))
    assert built["rules"]["passed"], built
    drawing = Path(built["file"])
    adapter.unload_generated([drawing, part])
    with adapter._release_drawing(drawing, {part}) as name:
        adapter.c.file_display(file_=name, activate=True)
        label = "Inspect hole centers before release"
        note = adapter.tk.call("drw.note", drawing=Path(name).stem, text=label, at=[20, 20])
        saved = CreoSave(drawing)
        adapter.c.file_save(file_=name)
        saved.written_file()
    first = service.commit("A")
    archive = Path(first["release"])
    old_part, old_drawing = (archive / first["published_files"][item] for item in (spec.name, built["name"]))
    hashes = {path: file_digest(path) for path in (old_part, old_drawing, archive / first["published_pdfs"][built["name"]])}
    baseline_preview = tmp_path / "creo-plate-a.png"
    if style == "table":
        _inspect_reissue_delivery(first, built["name"], service.get_model(built["name"])["plan"], baseline_preview)
    with adapter._release_drawing(old_drawing, {old_part}):
        before = adapter.read_native(old_drawing)
    if style == "pitch":
        pitch, = before["hole_row_pitches"]
        assert pitch["value_mm"] == pytest.approx(50, abs=.02) and pitch["prefix"] == "2×25(="
    service.change_begin(project, target=target.id, base_revision="A")
    original = Path(service.get_model(built["name"])["file"])
    digest = file_digest(original)
    move = (HoleMove(group="Mount", index=2, x=-30, y=12) if style == "table"
            else HoleMove(group="Mount", index=2, x=-5 if style == "pitch" else None, y=5))
    preview = service.move_plate_holes(spec.name, [move], dry_run=True)
    assert preview["planned_dependents"] == [built["name"]] and file_digest(original) == digest
    change = service.move_plate_holes(spec.name, [move])
    assert change["applied"], change
    assert Path(change["drawing_pdfs"][built["name"]]).read_bytes().startswith(b"%PDF-")
    drawing = Path(service.get_model(built["name"])["file"])
    require_new_creo_iteration(original, drawing, digest)
    second = service.commit("B")
    if style == "table":
        printed = _inspect_reissue_delivery(second, built["name"], service.get_model(built["name"])["plan"],
                                            tmp_path / "creo-plate-b.png", reference=baseline_preview)
        assert printed["printed_views"][0]["changed"]
    archive = Path(second["release"])
    part, drawing = (archive / second["published_files"][item] for item in (spec.name, built["name"]))
    with adapter._release_drawing(drawing, {part}):
        after = adapter.read_native(drawing)
    assert after["revision"] == "B" and after["view_count"] == before["view_count"]
    assert any(row["id"] == note["id"] and row["text"] == label for row in after["note_details"])
    if style == "table":
        assert after["hole_table_bindings"] == before["hole_table_bindings"] == [
            {"tag": "A1", "group": "Mount", "index": 1}, {"tag": "A2", "group": "Mount", "index": 2}]
        assert after["hole_table_box"] == pytest.approx(before["hole_table_box"], abs=.02)
        assert [(tag, float(x), float(y)) for tag, x, y, _ in after["hole_table_rows"]] == [
            ("A1", 15, 25), ("A2", 10, 37)]
        assert [row[3] for row in after["hole_table_rows"]] == [row[3] for row in before["hole_table_rows"]]
        def tag_ids(report):
            return {row["text"]: row["id"] for row in report["note_details"] if row["text"] in {"A1", "A2", "X0 Y0"}}

        assert len(tag_ids(before)) == 3 and tag_ids(after) == tag_ids(before)
    else:
        count = 3 if style == "pitch" else 2
        assert require_creo_hole_note(after, 7, count=count)["id"] == require_creo_hole_note(before, 7, count=count)["id"]
        drawing_dimension(after, 25, "ordinate")
        drawing_dimension(after, 30, "ordinate")
    pdf = service.export_release(str(drawing), "pdf")
    assert Path(pdf["file"]).read_bytes().startswith(b"%PDF-")
    if style == "table":
        service.change_begin(project, target=target.id, base_revision="B")
        restored = service.get_model(built["name"])["plan"]["hole_table"]
        assert [(row["tag"], row["index"]) for row in restored] == [("A1", 1), ("A2", 2)]
    if style == "pitch":
        assert not after.get("hole_row_pitches")
        for value in (15, 35, 65):
            drawing_dimension(after, value, "ordinate")
        service.change_begin(project, target=target.id, base_revision="B")
        assert service.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, x=0, y=0)])["applied"]
        restored = service.commit("C")
        archive = Path(restored["release"])
        part, drawing = (archive / restored["published_files"][item] for item in (spec.name, built["name"]))
        with adapter._release_drawing(drawing, {part}):
            final = adapter.read_native(drawing)
        pitch, = final["hole_row_pitches"]
        assert pitch["value_mm"] == pytest.approx(50, abs=.02) and pitch["prefix"] == "2×25(="
        assert any(row["id"] == note["id"] and row["text"] == label for row in final["note_details"])
        assert final["revision"] == "C"
    assert {path: file_digest(path) for path in hashes} == hashes


def test_native_creo_shaft_revision_and_export(tmp_path):
    from cadmcp.adapters.creo.files import CreoSave

    service, target = _licensed_creo(tmp_path)
    adapter = target.adapter
    service.change_begin("CreoShaft", target=target.id)
    spec = PartSpec.model_validate(hollow_shaft_fixture("creo"))

    def cold_read(path, drawing, seat, shoulder, bore):
        adapter.unload_generated([drawing, path])
        try:
            sheet = service.open_existing(str(drawing), native_readback=True)
            require_references(sheet, {path})
            bore_note = require_creo_shaft_section(sheet, seat, bore, 0.015 if bore == 10 else 0.018, shoulder=shoulder)

            actual = service.open_existing(str(path), native_readback=True)
            assert actual["source"] == "cad" and Path(actual["file"]).resolve() == path.resolve()
            require_creo_hollow_shaft(actual, seat, bore, shoulder=shoulder)
            return bore_note["id"]
        finally:
            adapter.unload_generated([drawing, path])

    initial = Path(service.build(spec)["file"])
    drawing = DrawingSpec(model=spec.name, broken_view=False, title_block={"designer": "CADMCP"})
    draft = service.build(drawing)
    assert draft["rules"]["passed"], draft
    cold_read(initial, Path(draft["file"]), 20, 36, 10)
    changed = service.set_parameters(spec.name, {"SeatLength": 22})
    work = Path(changed["file"])
    assert spec.name + "_DRW" in changed["rebuilt_dependents"]
    old_drawing = Path(service.get_model(draft["name"])["file"])
    manual = "Shop inspection: deburr bore before gauging"
    name = adapter.editor.open(old_drawing, display=False)
    adapter.tk.call("drw.note", drawing=name, text=manual, at=[95, 55])
    saved = CreoSave(old_drawing)
    adapter.c.file_save(file_=name)
    work_drawing = saved.written_file()
    before_id = cold_read(work, work_drawing, 22, 36, 10)
    work_drawing_digest = file_digest(work_drawing)
    committed = service.commit("A", description="Inspection note approved", by="QA")
    release = Path(committed["release"])
    found = adapter.native_documents(release, ("part", "drawing"))
    released_part, released_drawing = (next(path for path in found if adapter.document_version(path.name)[0]
                                            .casefold().endswith(ext)) for ext in (".prt", ".drw"))
    assert released_drawing == release / committed["published_files"][draft["name"]]
    assert adapter.document_version(released_drawing.name)[1] > adapter.document_version(work_drawing.name)[1]
    assert file_digest(work_drawing) == work_drawing_digest
    assert cold_read(released_part, released_drawing, 22, 36, 10) == before_id
    report = service.open_existing(str(released_drawing), native_readback=True)
    assert manual in report["note_texts"] and report["revision"] == "A"
    assert report["revision_rows"] == [["A", "Inspection note approved", committed["revision_entry"]["date"], "QA"]]
    adapter.unload_generated([released_drawing, released_part])
    published = {path: file_digest(path) for path in (released_part, released_drawing)}
    original = file_digest(work)
    changes = [{"op": "set_variable", "name": key, "value": value} for key, value in CREO_SHAFT_EDIT.items()]
    edited = service.edit_existing(work.name, changes)
    assert edited["applied"] and edited["rules"]["passed"], edited
    result = Path(edited["native_file"])
    assert result != work and file_digest(work) == original
    refreshed = [row for row in edited["refreshed"] if row["status"] == "ok" and row.get("dangling") == 0]
    refresh, = [row for row in refreshed if adapter.document_version(row["file"])[0].casefold().endswith(".drw")]
    new_drawing = work.parent / refresh["file"]
    assert new_drawing != work_drawing and cold_read(result, new_drawing, 25, 34, 12) == before_id
    pdf = work.parent / f"{draft['name']}.pdf"
    assert refresh["exports"] == [str(pdf)]
    plan = service.get_model(draft["name"])["plan"]
    preview = tmp_path / "creo-native-edit.png"
    rendered = inspect_drawing_pdf(pdf, plan["sheet_size"], preview)
    inspect_work_order_shaft_print(preview, rendered["size_mm"], plan["views"], 25, 12, shoulder=34)
    digest = file_digest(result)
    rejected = service.edit_existing(result.name, [{"op": "set_variable", "name": CREO_BORE, "value": 19}])
    assert rejected["applied"] is False and "radial wall" in str(rejected["regen"]["errors"]), rejected
    assert adapter.current_document(result) == result and file_digest(result) == digest
    for path, fmt, header in ((released_part, "step", b"ISO-10303-21;"), (released_drawing, "pdf", b"%PDF-")):
        artifact = service.export_release(str(path), fmt)
        assert artifact["source_sha256"] == published[path]
        with Path(artifact["file"]).open("rb") as handle:
            assert handle.read(len(header)) == header
        if fmt == "pdf":
            preview = tmp_path / "creo-archive.png"
            rendered = inspect_drawing_pdf(Path(artifact["file"]), plan["sheet_size"], preview)
            inspect_work_order_shaft_print(preview, rendered["size_mm"], plan["views"], 22, 10)
    assert {path: file_digest(path) for path in published} == published


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_native_registered_shaft_preserves_manual_note_and_publishes(tmp_path, cad):
    from cadmcp.adapters.creo.files import CreoSave

    service, target = (_licensed_solidworks if cad == "solidworks" else _licensed_creo)(tmp_path)
    adapter = target.adapter
    service.change_begin("RegisteredShaftRevision", target=target.id)
    spec = PartSpec.model_validate(hollow_shaft_fixture("registered"))
    master = Path(service.build(spec)["file"])
    plate, _, assembly = fixture("registered")
    plate_path = Path(service.build(PartSpec.model_validate(plate))["file"])
    assembly["components"][1] = {"id": "shaft", "source": f"part:{spec.name}",
                                 "place": {"to": "base.CS_Origin", "offset": [0, 0, 15], "rotate": [0, 0, 30]}}
    assembled = service.build(AssemblySpec.model_validate(assembly))
    assert assembled["ok"], assembled
    assembly_path = Path(assembled["file"])
    assembly_draft = service.build(DrawingSpec(model=assembly["name"], sections="none"))
    assert assembly_draft["rules"]["passed"], assembly_draft
    assembly_drawing = Path(assembly_draft["file"])
    draft = service.build(DrawingSpec(model=spec.name, broken_view=False))
    assert draft["rules"]["passed"], draft
    working = Path(draft["file"])
    adapter.unload_generated([working, assembly_drawing, assembly_path, master, plate_path])
    original_assembly_bom = adapter.read_cold_native(assembly_drawing, {assembly_path}).get("native_bom")
    if cad == "solidworks" or adapter.templates.get("assembly_bom_table"):
        assert original_assembly_bom["balloons"]
        assert original_assembly_bom["tables" if cad == "solidworks" else "rows"]
    manual = "Shop inspection: check the bore after deburring"
    if cad == "solidworks":
        with adapter._release_drawing(working, {master}, readonly=False) as ex:
            ex.model.ClearSelection2(True)
            note = ex.model.InsertNote(manual)
            assert note is not None and note.GetAnnotation().SetPosition2(.06, .055, 0)
            ex.op_save_document()
    else:
        with adapter._release_drawing(working, {master}) as name:
            adapter.tk.call("drw.note", drawing=Path(name).stem, text=manual, at=[60, 55])
            saved = CreoSave(working)
            adapter.c.file_save(file_=name)
            assert saved.written_file() != working

    updates = {"SeatLength": 23, "BoreDiameter": 12}
    revised = service.set_parameters(spec.name, updates, preserve_native=True)
    assert revised["applied"] and revised["preserved_native"], revised
    placement = revised["assembly_placement_verifications"][assembly["name"]]
    assert {row["instance"] for row in placement["occurrences"]} == {"base", "shaft"}
    assert not any(row["placement_changed"] for row in placement["occurrences"])
    revised_assembly = Path(service.get_model(assembly["name"])["file"])
    assert placement["native_sha256"][revised_assembly.name] == file_digest(revised_assembly)
    assembly_drawing_proof = revised["drawing_dimension_verifications"][assembly_draft["name"]]
    assert assembly_drawing_proof.get("preserved_bom") == original_assembly_bom
    assert Path(revised["drawing_pdfs"][assembly_draft["name"]]).is_file()
    proof = revised["drawing_dimension_verifications"][draft["name"]]
    assert any(note.get("text") == manual for note in proof["preserved_notes"])
    assert proof["planned_lengths"]["overall_z"]["value_mm"] == 85
    for name in (draft["name"], assembly_draft["name"]):
        layout = revised["drawing_dimension_verifications"][name]["layout"]
        printed = revised["drawing_pdf_inspection"][name]
        assert {row["view"] for row in printed["printed_views"]} == {row["name"] for row in layout["views"]}
        assert printed["sha256"] == file_digest(Path(revised["drawing_pdfs"][name]))
    shaft_plan = service.get_model(draft["name"])["plan"]
    preview = tmp_path / "registered-shaft-revision.png"
    pdf = Path(revised["drawing_pdfs"][draft["name"]])
    rendered = inspect_drawing_pdf(pdf, tuple(shaft_plan["sheet_size"]), preview)
    inspect_work_order_shaft_print(preview, rendered["size_mm"], shaft_plan["views"], 23, 12)
    assert service.get_model(spec.name)["spec"]["parameters"] == updates
    committed = service.commit("A", verify_drawing_dimensions=True)
    assert committed["specs_reusable"] and not committed["native_only_models"]
    root = Path(committed["release"])
    native = {name: root / committed["published_files"][name] for name in (spec.name, draft["name"], assembly["name"], assembly_draft["name"])}
    manifest = json.loads((root / "change_report.json").read_text(encoding="utf-8"))
    for name in (draft["name"], assembly_draft["name"]):
        record = manifest["release_references"][native[name].name]["native_print_verification"]
        assert committed["verified_native_print_views"][name] == [row["view"] for row in record["inspection"]["printed_views"]]
        assert record["pdf_sha256"] == file_digest(root / committed["published_pdfs"][name])
        assert record["native_sha256"][native[name].name] == file_digest(native[name])
    archived_assembly = adapter.read_cold_native(native[assembly_draft["name"]], {native[assembly["name"]]})
    assert archived_assembly.get("native_bom") == original_assembly_bom
    observed = adapter.read_cold_native(native[draft["name"]], {native[spec.name]})
    assert manual in observed["note_texts"]
    if cad == "solidworks":
        require_solidworks_shaft_section(observed, 23, 12, .018)
    else:
        require_creo_shaft_section(observed, 23, 12, .018)
    restored = service.change_begin("RegisteredShaftRevision", base_revision="A")
    for name in (draft["name"], assembly_draft["name"]):
        proof = restored["restored_drawing_print_verifications"][native[name].name]
        assert proof["rendered_pages_match"] and proof["native_print_verification"]["inspection"]["printed_views"]
    reissued = service.commit("B", description="Record subsequent inspection revision")
    assert reissued["verified_native_print_views"] == committed["verified_native_print_views"]


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_native_project_preserves_two_registered_shafts(tmp_path, cad):
    service, target = (_licensed_solidworks if cad == "solidworks" else _licensed_creo)(tmp_path)
    service.change_begin("JointNativeShafts", target=target.id)
    parts = [PartSpec.model_validate({**hollow_shaft_fixture(f"joint_{side}"), "part_no": f"SH-{side}"})
             for side in ("lower", "upper")]
    (lower, upper) = (part.name for part in parts)
    for spec in parts:
        assert service.build(spec)["rules"]["passed"]
    assembly = AssemblySpec.model_validate({"name": "joint", "part_no": "J-01", "title": "Opposing shafts", "components": [
        {"id": "lower", "source": f"part:{lower}"},
        {"id": "upper", "source": f"part:{upper}", "place": {"to": "lower.CS_Origin", "offset": [0, 0, 166], "rotate": [180, 0, 0]}},
    ]})
    assert service.build(assembly)["rules"]["passed"]
    drawing = service.build(DrawingSpec(model=assembly.name, sections="none"))
    assert drawing["rules"]["passed"], drawing
    updates = {lower: {"SeatLength": 25}, upper: {"SeatLength": 15}}
    preview = service.set_project_parameters(updates, preserve_native=True, require_clear_assemblies=True, dry_run=True)
    assert preview["planned_order"] == [lower, upper, assembly.name, drawing["name"]]
    result = service.set_project_parameters(updates, preserve_native=True, require_clear_assemblies=True)
    assert result["applied"] and result["preserved_native"]
    assert result["rebuilt_order"] == preview["planned_order"] and len(result["refreshed"]) == 2
    final = result["clear_assembly_verification"][assembly.name]
    assert final["method"] == "exact" and final["count"] == 0
    for name, seat in ((lower, 25), (upper, 15)):
        model = result["models"][name]
        if cad == "solidworks":
            require_stepped_shaft(model["measured"], seat, 10)
        else:
            require_creo_hollow_shaft(model["measured"], seat, 10)
        assert final["native_sha256"][model["file"]] == file_digest(Path(model["file"]))
    pdf = Path(result["drawing_pdfs"][drawing["name"]])
    proof = result["drawing_pdf_inspection"][drawing["name"]]
    assert proof["sha256"] == file_digest(pdf) and proof["printed_views"]


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_native_project_resizes_registered_plate_and_shaft(tmp_path, cad):
    service, target = (_licensed_solidworks if cad == "solidworks" else _licensed_creo)(tmp_path)
    if cad == "solidworks":
        assert target.adapter.holes_via == "cut"
    service.change_begin("MixedNativeRevision", target=target.id)
    plate, _, assembly = fixture("mixed")
    shaft = hollow_shaft_fixture("mixed")
    plate_name, shaft_name, assembly_name = plate["name"], shaft["name"], assembly["name"]
    for part in (plate, shaft):
        assert service.build(PartSpec.model_validate(part))["rules"]["passed"]
    assembly["components"][1] = {"id": "shaft", "source": f"part:{shaft_name}",
                                 "place": {"to": "base.CS_Origin", "offset": [0, 0, -20], "rotate": [0, 90, 0]}}
    assert service.build(AssemblySpec.model_validate(assembly))["rules"]["passed"]
    drawings = {name: service.build(DrawingSpec(model=name, sheet="A3", sections="auto" if name == shaft_name else "none"))
                for name in (plate_name, shaft_name, assembly_name)}
    assert all(drawing["rules"]["passed"] for drawing in drawings.values()), drawings
    updates = {plate_name: {"Thickness": 12}, shaft_name: {"SeatLength": 25}}
    assembly_drawing = drawings[assembly_name]["name"]
    preview = service.set_project_parameters(updates, preserve_native=True, dry_run=True)
    assert {entry["new_mm"] for entry in preview["native_dimension_updates"][assembly_drawing]} == {50, 127}
    result = service.set_project_parameters(updates, preserve_native=True, require_clear_assemblies=True)
    assert result["applied"] and len(result["refreshed"]) == 4
    assert result["clear_assembly_verification"][assembly_name]["count"] == 0
    assert result["models"][plate_name]["measured"]["bbox_mm"] == pytest.approx([80, 50, 12], abs=.02)
    shaft_report = result["models"][shaft_name]["measured"]
    if cad == "solidworks":
        require_stepped_shaft(shaft_report, 25, 10)
    else:
        require_creo_hollow_shaft(shaft_report, 25, 10)
    verification = result["drawing_verification"][assembly_drawing]
    assert sorted(entry["after"]["value_mm"] for entry in verification["updated_dimensions"]) == pytest.approx([50, 127], abs=.02)
    assert verification["pdf_sha256"] == file_digest(Path(result["drawing_pdfs"][assembly_drawing]))


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
@pytest.mark.parametrize("with_follower", [False, True], ids=["fixed", "coordinate-follower"])
def test_native_fixed_assembly_placement(tmp_path, cad, with_follower):
    from scripts.win.accept_commercial import fixed_placement_fixture

    service, target = (_licensed_solidworks if cad == "solidworks" else _licensed_creo)(tmp_path)
    service.change_begin("FixedAssemblyPlacement", target=target.id)
    plate, pad, assembly = fixed_placement_fixture("position", with_follower=with_follower)
    for part in (plate, pad):
        assert service.build(PartSpec.model_validate(part))["rules"]["passed"]
    name = assembly["name"]
    assert service.build(AssemblySpec.model_validate(assembly))["rules"]["passed"]
    drawing = service.build(DrawingSpec(model=name, sections="none"))
    assert drawing["rules"]["passed"], drawing
    updates = {name: {"Seat": -10}}
    options = {"preserve_native": True, "require_clear_assemblies": True}
    preview = service.set_project_parameters(updates, dry_run=True, **options)
    planned, = [edit for edit in preview["native_edits"][name] if edit["op"] == "move_occurrence"]
    assert planned["instance"] == "pad"
    if with_follower:
        follower, = [edit for edit in preview["native_edits"][name] if edit["op"] == "follow_occurrence"]
        assert follower["instance"] == "passenger" and follower["target_native_id"] == planned["native_id"]
    revised = service.set_project_parameters(updates, **options)
    assert revised["applied"] and revised["clear_assembly_verification"][name]["count"] == 0
    moved = {row["instance"]: row for row in revised["assembly_placement_verifications"][name]["occurrences"] if row["placement_changed"]}
    assert set(moved) == ({"pad", "passenger"} if with_follower else {"pad"})
    if with_follower:
        assert moved["passenger"]["native_id"] == follower["native_id"]
        assert moved["passenger"]["target_native_id"] == planned["native_id"]
        assert moved["passenger"]["transform"][2][3] == pytest.approx(-22, abs=.01)
    moved = moved["pad"]
    assert moved["native_id"] == planned["native_id"] and moved["transform"][2][3] == pytest.approx(-10, abs=.01)
    print_proof = revised["drawing_pdf_inspection"][drawing["name"]]
    assert print_proof["sha256"] == file_digest(Path(revised["drawing_pdfs"][drawing["name"]]))
    assert print_proof["printed_views"]


def test_native_solidworks_curved_assembly_dimensions_from_spec(tmp_path, monkeypatch):
    from cadmcp.adapters.solidworks import assembly_drawing
    from cadmcp.drawing_quality import OVERALL_REFS

    service, target = _licensed_solidworks(tmp_path)
    model_name = "CurvedFixture"
    service.change_begin(model_name, target=target.id)
    printed_outline = assembly_drawing._printed_outline
    outline_views = []

    def capture_outline(ex, view):
        segments = printed_outline(ex, view)
        outline_views.append({"view": view.Name, "segments": len(segments)})
        return segments

    monkeypatch.setattr(assembly_drawing, "_printed_outline", capture_outline)
    components = [
        ("fixture_base", "CF-01", "底板", {"shape": "rect", "width": 104, "height": 60}, 8, (0, 0, 0)),
        ("low_cylinder", "CF-02", "低圆柱座", {"shape": "circle", "diameter": 40}, 30, (-40, -18, 8)),
        ("riser", "CF-03", "增高座", {"shape": "rect", "width": 18, "height": 10}, 40, (43, 25, 8)),
        ("upper_cylinder", "CF-04", "高圆柱座", {"shape": "circle", "diameter": 32}, 32, (43, 25, 48)),
    ]
    for name, part_no, title, profile, thickness, _ in components:
        result = service.build(PartSpec.model_validate({"name": name, "part_no": part_no, "title": title,
                               "material": "AL6061-T6",
                               "base": {"type": "extrude", "profile": profile, "thickness": thickness}}))
        assert result["rules"]["passed"], result
    result = service.build(AssemblySpec.model_validate({"name": model_name, "part_no": "CF-00", "title": "双高度圆柱夹具",
                           "components": [{"id": name, "source": f"part:{name}",
                                           "place": {"mode": "fixed", "offset": offset}}
                                          for name, _, _, _, _, offset in components]}))
    assert result["rules"]["passed"], result
    draft = service.build(DrawingSpec(model=model_name, sheet="A3", sections="none",
                                      title_block={"designer": "实机验收"}))
    assert draft["rules"]["passed"], draft["rules"]["findings"]
    assert any(row["segments"] for row in outline_views), outline_views

    drawing = Path(draft["file"])
    plan = service.get_model(draft["name"])["plan"]
    sheet = tuple(plan["sheet_size"])
    working = inspect_drawing_pdf(drawing.with_suffix(".pdf"), sheet, expected_views=plan["views"])
    review = service.prepare_review(assemblies=[model_name])
    assert review["verified_pdfs"] == 1 and not review["pending_native_drawings"], review

    release = service.commit("A", description="原生总体尺寸验收", verify_assembly_bom=True,
                             verify_drawing_dimensions=True, verify_drawing_views=True, verify_drawing_freshness=True)
    archive = Path(release["release"])
    drawing = archive / release["published_files"][draft["name"]]
    assembly = archive / release["published_files"][model_name]
    pdf = archive / release["published_pdfs"][draft["name"]]
    rebound = target.adapter.read_cold_native(drawing, {assembly})
    bindings = rebound["overall_dimension_bindings"]
    assert bindings.keys() == OVERALL_REFS and rebound["dangling"] == 0 and rebound["view_count"] == 4
    for ref, expected in {"overall_x": 119., "overall_y": 79., "overall_z": 80.}.items():
        binding = bindings[ref]
        native, = (dim for dim in rebound["dimensions"] if dim["name"].startswith(binding["id"] + "@"))
        assert native["view"] == binding["view"] and native["nominal"] and native["associative"]
        assert native["value_mm"] == pytest.approx(expected, abs=.02)
    assert len(rebound["native_bom"]["balloons"]) == 4
    preview = tmp_path / "released-preview.png"
    printed = inspect_drawing_pdf(pdf, sheet, preview, expected_views=plan["views"])
    fields = {}
    signature_clearance = None
    sheet_format = target.adapter.templates.get("sheet_format_A3")
    if sheet_format and Path(sheet_format).stem.casefold() == "a3 - gb":
        from contextlib import closing
        import pypdfium2
        from cadmcp.pdf_delivery import drawing_view_strokes

        expected = {"PartNo": "CF-00", "Description": "双高度圆柱夹具", "DrawnBy": "实机验收", "Revision": "A"}
        for field, value in expected.items():
            matches = [note["text"].strip() for note in rebound["note_details"]
                       if note["symbolic_text"] == f'$PRP:"{field}"']
            assert value in matches, (field, value, matches)
            fields[field] = value
        with (closing(pypdfium2.PdfDocument(pdf)) as document, closing(document[0]) as page,
              closing(page.get_textpage()) as text_page):
            text = "".join(text_page.get_text_bounded().split())

            def text_bounds(value):
                bounds = []
                with closing(text_page.search(value)) as hits:
                    while match := hits.get_next():
                        index, count = match
                        glyphs = [text_page.get_charbox(i) for i in range(index, index + count)]
                        bounds.append(tuple(fun(box[axis] for box in glyphs) * MM_PER_POINT
                                            for axis, fun in enumerate((min, min, max, max))))
                return bounds

            signature, = text_bounds(expected["DrawnBy"])
            date = max(text_bounds(plan["title_block"]["date"]), key=lambda bounds: bounds[0])
        assert all(value in text for value in ("CF-00", "双高度圆柱夹具", "实机验收")), text
        row_y = (signature[1] + signature[3]) / 2
        segments = drawing_view_strokes(pdf, 0, (0, 0, *sheet))
        divider, = {round(x0, 2) for (x0, y0), (x1, y1) in segments
                    if abs(x1 - x0) < .05 and min(y0, y1) < row_y < max(y0, y1) and signature[0] < x0 < date[2]}
        signature_clearance = {"divider_x_mm": divider, "signature_to_divider_mm": round(divider - signature[2], 3),
                               "divider_to_date_mm": round(date[0] - divider, 3)}
        assert signature_clearance["signature_to_divider_mm"] >= .5, signature_clearance
        assert signature_clearance["divider_to_date_mm"] >= .5, signature_clearance
    verification = {"review": review["report"], "archive": str(archive / "change_report.json"),
                    "pdf": str(pdf), "preview": str(preview), "working_printed_views": working["printed_views"],
                    "released_printed_views": printed["printed_views"], "outline_views": outline_views,
                    "title_block": fields, "signature_clearance": signature_clearance, "native": rebound}
    (tmp_path / "verification.json").write_text(json.dumps(verification, ensure_ascii=False, indent=2) + "\n",
                                               encoding="utf-8-sig")


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
@pytest.mark.parametrize("part_datum", [False, True], ids=["assembly-parameter", "plate-thickness"])
def test_native_offset_coordinate_station(tmp_path, cad, part_datum):
    from scripts.win.accept_commercial import offset_placement_fixture

    service, target = (_licensed_solidworks if cad == "solidworks" else _licensed_creo)(tmp_path)
    service.change_begin("OffsetCoordinateStation", target=target.id)
    plate, pad, assembly = offset_placement_fixture("datum_position", part_datum=part_datum)
    for part in (plate, pad):
        assert service.build(PartSpec.model_validate(part))["rules"]["passed"]
    name = assembly["name"]
    assert service.build(AssemblySpec.model_validate(assembly))["rules"]["passed"]
    drawing = service.build(DrawingSpec(model=name, sheet="A3", sections="none"))
    assert drawing["rules"]["passed"], drawing
    updates = {plate["name"]: {"Thickness": 6}} if part_datum else {name: {"Seat": -10}}
    options = {"preserve_native": True, "require_clear_assemblies": True}
    planned = service.set_project_parameters(updates, dry_run=True, **options)
    datum, = [row for row in planned["native_edits"][name] if row["op"] == "update_placement_datum"]
    follower, = [row for row in planned["native_edits"][name] if row["op"] == "follow_occurrence"]
    assert datum["instance"] == "pad" and follower["target_native_id"] == datum["native_id"]
    if part_datum:
        part_edit, = [row for row in planned["native_edits"][plate["name"]] if row["op"] == "update_part_datum"]
        assert part_edit["datum"] == "CS_Seat" and part_edit["frame"][2][3] == 12
    revised = service.set_project_parameters(updates, **options)
    assert revised["clear_assembly_verification"][name]["count"] == 0
    saved = {row["instance"]: row for row in revised["assembly_placement_verifications"][name]["occurrences"]}
    assert saved["pad"]["native_id"] == datum["native_id"] and saved["pad"]["datum_feature_id"] == datum["datum_feature_id"]
    if cad == "solidworks":
        assert saved["pad"]["driving_sketch_id"] == datum["driving_sketch_id"]
        assert saved["pad"]["driving_point_ids"] == datum["driving_point_ids"] and len(datum["driving_point_ids"]) == 3
    assert saved["pad"]["transform"][2][3] == pytest.approx(-12 if part_datum else -10, abs=.01)
    assert saved["passenger"]["transform"][2][3] == pytest.approx(-24 if part_datum else -22, abs=.01)
    if part_datum:
        proof = revised["part_datum_verifications"][plate["name"]]
        assert proof["sha256"] == file_digest(service._session().work / proof["file"])
        assert proof["datums"] == [{**{key: value for key, value in part_edit.items() if key not in {"op", "datum"}},
                                     "name": part_edit["datum"]}]
        dims = revised["drawing_verification"][drawing["name"]]["updated_dimensions"]
        assert [row["after"]["value_mm"] for row in dims] == pytest.approx([30], abs=.02)
    pdf = Path(revised["drawing_pdfs"][drawing["name"]])
    assert revised["drawing_pdf_inspection"][drawing["name"]]["sha256"] == file_digest(pdf)


@pytest.mark.parametrize("rewritten", [0, 1])
def test_acceptance_checks_both_digests_when_release_resaves_a_document(tmp_path, rewritten):
    work, archive = (tmp_path / name for name in ("work.SLDASM", "archive.SLDASM"))
    work.write_bytes(b"working reference")
    archive.write_bytes(b"release reference")
    record = {"rewritten": rewritten, "work_sha256": file_digest(work), "sha256": file_digest(archive)}
    assert require_published_file(work, archive, record) == record["sha256"]
    with pytest.raises(RuntimeError, match="differs from the current native model"):
        require_published_file(work, archive, {})
    with pytest.raises(RuntimeError, match="rewrite digests differ"):
        require_published_file(work, archive, {"rewritten": rewritten, "sha256": record["sha256"]})
    archive.write_bytes(b"different reference")
    with pytest.raises(RuntimeError, match="rewrite digests differ"):
        require_published_file(work, archive, record)


@pytest.mark.parametrize(("fault", "message"), [
    (None, None), ("rebound", None),
    ("archive_reference", "Wrong or unresolved native references"),
    ("older_iteration", "Wrong or unresolved native references"),
    ("lost_annotation", "Missing associative linear dimension 50"),
    ("unexpected_save", "Native readback changed delivered"),
    ("unreported_rewrite", "Unreported native reference rewrite"),
])
def test_commercial_delivery_reopens_copied_native_files(tmp_path, fault, message):
    release, output = tmp_path / "vault" / "A", tmp_path / "evidence"
    release.mkdir(parents=True)
    output.mkdir()
    names = {"model": "mount.prt.10", "assembly": "job.asm.4", "drawing": "job.drw.6"}
    kinds = {"model": "part", "assembly": "assembly", "drawing": "drawing"}
    dependencies = {"model": [], "assembly": [names["model"]], "drawing": [names["assembly"]]}
    native, documents = {}, []
    for role, filename in names.items():
        file = release / filename
        file.write_text(filename, encoding="utf-8")
        documents.append({"name": role, "path": str(file), "kind": kinds[role], "sha256": file_digest(file)})
        native[role] = {"kind": kinds[role], "file": str(file), "source": "cad",
                        "references": [str(release / ref) for ref in dependencies[role]], "unresolved_references": []}
    for role in ("model", "assembly"):
        native[role].update(bbox_mm=[80, 50, 16], volume_mm3=100)
    native["drawing"].update(view_count=3, revision="A", dimensions=[
        {"kind": "linear", "value_mm": 50, "associative": True, "nominal": True}])
    report = {"release": str(release), "native_files": documents, "native_readback": native,
              "release_references": {names[role]: {"internal": refs, "external": []} for role, refs in dependencies.items()}}

    class Cad:
        def __init__(self):
            self.opened = []
            self.read_order = []

        def unload_generated(self, paths):
            self.opened = [path for path in self.opened if path not in paths]

        def bind_source_copies(self, copies):
            assert not self.opened and all(file_digest(copy) == file_digest(source) for copy, source in copies.items())
            if fault not in {"rebound", "unreported_rewrite"}:
                return {}
            drawing, = [copy for copy in copies if copy.name == names["drawing"]]
            before = file_digest(drawing)
            drawing.write_text("native reference to local assembly", encoding="utf-8")
            return {drawing: ReboundFile(1, before, file_digest(drawing))} if fault == "rebound" else {}

        def read_native(self, path):
            assert not self.opened and path.parent == output / "released-native"
            self.opened.append(path)
            self.read_order.append(path.name)
            role, = [role for role, filename in names.items() if filename == path.name]
            data = {**native[role], "file": str(path), "references": [str(path.parent / ref) for ref in dependencies[role]]}
            if role == "assembly" and fault == "archive_reference":
                data["references"] = native[role]["references"]
            if role == "assembly" and fault == "older_iteration":
                older = path.parent / "mount.prt.9"
                older.write_bytes((release / names["model"]).read_bytes())
                data["references"] = [str(older)]
            if role == "drawing" and fault == "lost_annotation":
                data["dimensions"] = []
            if role == "drawing" and fault == "unexpected_save":
                path.write_text("CAD altered the file while reading", encoding="utf-8")
            return data

    adapter = Cad()
    copy_released_package(output, report)
    if message:
        with pytest.raises(RuntimeError, match=message):
            verify_delivered_package(adapter, output, report)
        assert not report["delivered_package"]["verified"]
    else:
        verify_delivered_package(adapter, output, report)
        assert adapter.read_order == [names["drawing"], names["assembly"], names["model"]]
        proof = report["delivered_package"]
        assert proof["verified"] and proof["files"][names["drawing"]]["references"] == [names["assembly"]]
        for item in documents:
            evidence = output / item["evidence_file"]
            assert file_digest(evidence) == item["evidence_sha256"]
            assert (item["sha256"] != item["evidence_sha256"]) == (fault == "rebound" and item["kind"] == "drawing")
    assert not adapter.opened
    assert all(file_digest(Path(item["path"])) == item["sha256"] for item in documents)


def test_solidworks_disk_release_code_controls_version_protection():
    assert sw_version_from_file_history("17000[2023/302,2024/61]") == "2024"
    assert sw_version_from_file_history("19000[2025/305]") == "2026"
    assert sw_version_from_file_history("4400[2009/310]") == "2010"
    assert sw_version_from_file_history("99999[2024/15]") is None
    with pytest.raises(CadError) as err:
        decide_open("solidworks", "2026", "solidworks", "2024", False, False)
    assert err.value.code == "VERSION_DOWNGRADE_RISK"


def test_drawing_gate_requires_distinct_nominal_associative_dimensions():
    dim = {"kind": "linear", "value_mm": 50, "associative": True, "nominal": True}
    ordinate = {**dim, "kind": "ordinate", "value_mm": 24.9999}
    drawing = {"file": "plate.SLDDRW", "dimensions": [dim, ordinate]}
    require_dimensions(drawing, (("linear", 50), ("ordinate", 25)))

    for invalid in ({**dim, "associative": False}, {**dim, "nominal": False}, {**dim, "value_mm": "50"},
                    {**dim, "value_mm": 49.9}, {**dim, "kind": "ordinate"}):
        with pytest.raises(RuntimeError, match="Missing associative linear dimension 50"):
            require_dimensions({**drawing, "dimensions": [*drawing["dimensions"], invalid]},
                               (("linear", 50), ("linear", 50)))
    require_dimensions({**drawing, "dimensions": [*drawing["dimensions"], dim]}, (("linear", 50), ("linear", 50)))


def test_drawing_gate_requires_the_hole_note_and_its_matching_native_leader():
    note = {"id": 5, "text": "2 × ⌀7.000 mm 通", "symbolic_text": "2×Φ&CADMCP_DIA_MOUNT:att_mdl mm 通",
            "circular_leader_diameters_mm": [7.00001]}
    drawing = {"file": "plate.drw.1", "note_details": [note]}
    assert require_creo_hole_note(drawing, 7) == note
    for text in ("2 × Φ7 mm 盲孔", "3×Φ7 mm 通", "2×Φ7 通"):
        with pytest.raises(RuntimeError, match="Invalid native hole note"):
            require_creo_hole_note({**drawing, "note_details": [{**note, "text": text}]}, 7)
    for measured in ([], [9], ["7"]):
        with pytest.raises(RuntimeError, match="Invalid native hole note"):
            require_creo_hole_note({**drawing, "note_details": [{**note, "circular_leader_diameters_mm": measured}]}, 7)
    with pytest.raises(RuntimeError, match="Could not identify the native parametric hole note"):
        require_creo_hole_note({**drawing, "note_details": [{**note, "symbolic_text": note["text"]}]}, 7)


def test_inventor_acceptance_checks_balloon_part_number_associations():
    rows = [["1", "ACP-01", "1"], ["2", "ACP-02", "1"]]
    balloons = [{"item": "1", "part_no": "ACP-01"}, {"item": "2", "part_no": "ACP-02"}]
    drawing = {"file": "fixture.idw", "bom_rows": rows, "balloons": balloons, "dangling": 0}
    require_inventor_bom(drawing)
    swapped = [{**balloon, "item": str(3 - int(balloon["item"]))} for balloon in balloons]
    for invalid in ({"dangling": 1}, {"balloons": swapped}, {"bom_rows": [rows[0], ["2", "ACP-02", "1.5"]]}):
        with pytest.raises(RuntimeError, match="did not retain its parts list and balloons"):
            require_inventor_bom({**drawing, **invalid})


def test_acceptance_fixture_has_height_change_without_part_overlap(svc):
    svc.change_begin("acceptance")
    plate, pad, assembly = fixture("acceptance")
    for spec in (PartSpec.model_validate(plate), PartSpec.model_validate(pad), AssemblySpec.model_validate(assembly)):
        assert svc.build(spec)["rules"]["passed"]
    drawing = "acceptance_fixture_DRW"
    assert svc.build(DrawingSpec(model=assembly["name"]))["rules"]["passed"]
    svc.set_parameters(assembly["name"], {"Seat": -6})
    for thickness, height in ((12, 18), (16, 22)):
        svc.set_parameters(plate["name"], {"Thickness": thickness})
        assert svc.interference(assembly["name"])["count"] == 0
        dims = svc.get_model(drawing)["dimensions"]
        assert {(dim["kind"], float(dim["text"])) for dim in dims if dim["ref"].startswith("overall_")} == {
            *ASSEMBLY_PLANAR_DIMENSIONS, ("linear", height),
        }


@pytest.mark.parametrize(("cad", "fault", "include_shaft"), [
    *((cad, fault, False) for cad, fault in (
        ("solidworks", None), ("creo", None), ("solidworks", "external-reference"), ("creo", "recreated-dimension"),
        ("creo", "old-part-iteration"), ("solidworks", "stale-assembly-bounds"),
        ("creo", "stale-assembly-dimension"), ("solidworks", "assembly-refresh-error"), ("creo", "detached-hole-note"),
        ("creo", "holes-stop-at-old-height"), ("creo", "unlinked-thickness"),
        ("solidworks", "stale-hole-ordinate"), ("solidworks", "recreated-hole-ordinate"), ("solidworks", "stale-solid-hole"),
        ("solidworks", "stale-hole-diameter"), ("solidworks", "only-one-hole-changed"),
        ("creo", "stale-hole-diameter"), ("creo", "only-one-hole-changed"), ("creo", "recreated-hole-note"),
        ("creo", "stale-hole-ordinate"), ("creo", "replaced-ordinate-id"), ("creo", "stale-solid-hole"),
    )),
    *(("creo", fault, True) for fault in (None, "shaft-old-iteration", "shaft-stale-fit", "shaft-recreated-note",
                                         "shaft-overwrite", "shaft-accepts-thin-wall")),
])
def test_native_edit_reloads_the_assembly_and_both_drawings(tmp_path, cad, fault, include_shaft):
    release = tmp_path / "release"
    release.mkdir()
    suffixes = (".SLDPRT", ".SLDASM", ".SLDDRW") if cad == "solidworks" else (".prt.9", ".asm.3", ".drw.4")
    part, assembly, drawing = suffixes
    sources = {"plate": release / f"plate{part}", "pad": release / f"pad{part}",
               "assembly": release / f"fixture{assembly}", "assembly_drawing": release / f"fixture_DRW{drawing}",
               "part_drawing": release / f"plate_DRW{drawing}"}
    kinds = {"plate": "part", "pad": "part", "assembly": "assembly", "part_drawing": "drawing", "assembly_drawing": "drawing"}
    if include_shaft:
        sources.update(shaft=release / f"shaft{part}", shaft_drawing=release / f"shaft_DRW{drawing}")
        kinds.update(shaft="part", shaft_drawing="drawing")
    for source in sources.values():
        source.write_text(source.name, encoding="utf-8")
    output = tmp_path / "evidence"
    output.mkdir()
    copied = {role: output / "native-edit" / source.name for role, source in sources.items()}
    report = {"native_files": [{"path": str(p), "kind": kinds[role], "sha256": file_digest(p)} for role, p in sources.items()]}

    class Adapter:
        def __init__(self):
            self.cad = cad
            self.calls = []
            self.paths = copied.copy()
            self.value = 12
            self.hole = 25
            self.diameter = 7
            self.shaft_values = {"CADMCP_SHAFT_L1": 22, "CADMCP_SHAFT_D1": 25, "CADMCP_SHAFT_L2": 38,
                                 "CADMCP_SHAFT_D2": 36, "CADMCP_SHAFT_L3": 24, "CADMCP_SHAFT_D3": 20, CREO_BORE: 10}

        def unload_generated(self, paths):
            self.calls.append(("unload", paths))

        def retarget(self, path, by_name):
            assert path in copied.values()
            assert all(new_path in copied.values() and name == new_path.name.casefold() for name, new_path in by_name.items())

        def read_native(self, path):
            role = next(role for role, candidate in self.paths.items() if candidate == path)
            self.calls.append(("read", role))
            result = {"kind": kinds[role], "file": str(path), "source": "cad", "unresolved_references": []}
            if role in {"shaft", "shaft_drawing"}:
                return self.read_shaft(role, result)
            if role == "plate":
                hole_depth = 12 if fault == "holes-stop-at-old-height" else self.value
                other = 7 if fault == "only-one-hole-changed" else self.diameter
                removed = math.pi * ((self.diameter / 2) ** 2 + (other / 2) ** 2) * hole_depth
                result.update(bbox_mm=[80, 50, self.value], volume_mm3=4000 * self.value - removed)
                if cad in {"solidworks", "creo"}:
                    left = -25 if fault == "stale-solid-hole" else -self.hole
                    result["holes"] = [{"name": "Mount", "center_mm": [x, 0], "diameter_mm": dia,
                                        "depth_bounds_mm": [0, hole_depth],
                                        **({"position_dimensions": {"x": f"Hole{i}U@SK_Mount@plate.SLDPRT"}} if cad == "solidworks"
                                           else {"coordinate_controls": {"x": f"CADMCP_HOLEX_MOUNT_{i}"}})}
                                       for i, (x, dia) in enumerate(((25, other), (left, self.diameter)), 1)]
                return result
            if role == "assembly":
                plate_ref = copied["plate"] if self.value == 16 and fault == "old-part-iteration" else self.paths["plate"]
                height = 18 if fault == "stale-assembly-bounds" else self.value + 6
                return {**result, "references": list(map(str, (plate_ref, self.paths["pad"]))), "bbox_mm": [80, 50, height]}
            if role == "assembly_drawing":
                reference = sources["assembly"] if fault == "external-reference" else self.paths["assembly"]
                height = 18 if fault == "stale-assembly-dimension" else self.value + 6
                measurements = [("linear", v) for v in (height, 80, 50)]
            else:
                reference = self.paths["plate"]
                x_ordinate = 15 if fault == "stale-hole-ordinate" else 40 - self.hole
                measurements = [("linear", self.value), ("linear", 80), ("linear", 50),
                                ("ordinate", x_ordinate), ("ordinate", 65), ("ordinate", 25)]
            dims = [{"kind": k, "id": i + 1, "name": f"d{i}", "view": "front", "value_mm": v, "associative": True, "nominal": True}
                    for i, (k, v) in enumerate(measurements)]
            if self.value == 16 and role == "assembly_drawing" and fault == "recreated-dimension":
                dims[0]["name"] = "different"
            if self.hole == 20 and role == "part_drawing" and fault == "recreated-hole-ordinate":
                dims[3]["name"] = "different"
            if self.hole == 20 and role == "part_drawing" and fault == "replaced-ordinate-id":
                dims[3]["id"] += 10
            if cad == "solidworks" and role == "part_drawing":
                dims.append({"kind": "diameter", "name": "d_hole", "view": "top", "nominal": True, "associative": True,
                             "value_mm": 7 if fault == "stale-hole-diameter" else self.diameter,
                             "prefix": "2×<MOD-DIAM>", "suffix": " 通"})
            notes = []
            if cad == "creo" and role == "part_drawing":
                leaders = [] if self.value == 16 and fault == "detached-hole-note" else [self.diameter]
                shown = 7 if fault == "stale-hole-diameter" else self.diameter
                notes.append({"id": 12 if self.value == 16 and fault == "recreated-hole-note" else 11,
                              "text": f"2×Φ{shown:g} mm 通", "symbolic_text": "2×Φ&CADMCP_DIA_MOUNT:att_mdl mm 通",
                              "circular_leader_diameters_mm": leaders})
            return {**result, "references": [str(reference)], "dimensions": dims, "note_texts": [n["text"] for n in notes],
                    "note_details": notes}

        def read_shaft(self, role, base):
            seat, shoulder, bore = [self.shaft_values[name] for name in ("CADMCP_SHAFT_L1", "CADMCP_SHAFT_D2", CREO_BORE)]
            total = seat + 62
            if role == "shaft":
                volume = math.pi / 4 * (seat * (25 ** 2 - bore ** 2) + 38 * (shoulder ** 2 - bore ** 2)
                                        + 24 * (20 ** 2 - bore ** 2))
                return {**base, "bbox_mm": [shoulder, shoulder, total], "volume_mm3": volume, "shaft": {
                    "outer_spans_mm": [[25, 0, seat], [shoulder, seat, seat + 38], [20, seat + 38, total]],
                    "bore_span_mm": [bore, 0, total], "end_z_mm": total, "parameters_mm": self.shaft_values.copy(),
                    "driving_dimensions": [f"d{i}" for i in range(10)],
                }}
            part = copied["shaft"] if bore == 12 and fault == "shaft-old-iteration" else self.paths["shaft"]
            keys = [*(CREO_SHAFT_LENGTH_PREFIX + str(i) for i in range(1, 4)), CREO_SHAFT_TOTAL]
            dims = {name: {"name": name, "view": CREO_SHAFT_VIEW, "kind": "linear", "nominal": True, "associative": True,
                           "value_mm": value} for name, value in zip(keys, (seat, 38, 24, total), strict=True)}
            notes, raw = {}, []
            rings = {"CADMCP_SHAFT_D1": (25, 0), "CADMCP_SHAFT_D2": (shoulder, seat),
                     "CADMCP_SHAFT_D3": (20, seat + 38), CREO_BORE: (bore, total)}
            for i, (control, (nominal, z)) in enumerate(rings.items(), 1):
                suffix = ""
                if control == CREO_BORE:
                    suffix = "H7(+0.015/0)" if bore == 10 else "H7(+0.018/0)"
                    if bore == 12 and fault == "shaft-recreated-note":
                        i += 10
                symbolic = f"Φ&{control}:att_mdl mm {suffix}".rstrip()
                notes[control] = {"id": i, "fit_text": suffix, "diameter_mm": nominal, "rim_z_mm": z, "symbolic_text": symbolic}
                displayed_fit = "H7(+0.015/0)" if bore == 12 and control == CREO_BORE and fault == "shaft-stale-fit" else suffix
                raw.append({"id": i, "symbolic_text": symbolic,
                            "text": f"Φ{nominal:g} mm {displayed_fit}".rstrip(),
                            "circular_leaders": [{"view": CREO_SHAFT_VIEW, "diameter_mm": nominal, "axial_mm": z}]})
            section = {"name": CREO_SHAFT_SECTION, "view": CREO_SHAFT_VIEW, "count": 1, "full": True, "planar": True,
                       "axis_right": True, "view_normal": True, "cut_bodies": 1, "hatched_bodies": 1}
            return {**base, "references": [str(part)], "dimensions": list(dims.values()), "note_details": raw,
                    "shaft_drawing": {"section": section, "axial": dims, "diameters": notes}}

        def inspect(self, path):
            if path == self.paths.get("shaft"):
                return {"variables": [{"name": name, "value": value} for name, value in self.shaft_values.items()]}
            assert path == self.paths["plate"]
            linked = ["d18"] if fault == "unlinked-thickness" else ["d18", "d31"]
            dimensions = [{"name": name, "value": self.value, "unit": "mm", "driven": False} for name in ("d18", "d31")]
            equations = [{"lhs": name, "rhs": "THICKNESS[mm]"} for name in linked]
            variables = [{"name": "THICKNESS" if cad == "creo" else "Thickness", "value": self.value}]
            if cad == "solidworks":
                dimensions.append({"name": "Hole2U@SK_Mount@plate.SLDPRT", "value": self.hole, "unit": "mm", "driven": False})
                dimensions.append({"name": "Hole1Diameter@SK_Mount@plate.SLDPRT", "value": self.diameter,
                                   "unit": "mm", "driven": False})
            else:
                dimensions += [{"name": name, "value": self.diameter, "unit": "mm", "driven": True} for name in ("d41", "d43")]
                equations += [{"lhs": name, "rhs": "CADMCP_DIA_MOUNT[mm]"} for name in ("d41", "d43")]
                variables.append({"name": "CADMCP_DIA_MOUNT", "value": self.diameter})
                variables.append({"name": "CADMCP_HOLEX_MOUNT_2", "value": -self.hole, "unit": "mm", "kind": "signed"})
            return {"dimensions": dimensions, "equations": equations, "variables": variables}

        def apply_edits(self, path, edits):
            def saved_edit(model):
                commands = [{"op": edit.op, "name": edit.name, "expected": edit.value, "actual": edit.value} for edit in edits]
                return {"regen": {"status": "ok"}, "native_file": str(model),
                        "saved_edit_verification": {"sha256": file_digest(model), "commands": commands}}

            if path == self.paths.get("shaft"):
                values = {edit.name: edit.value for edit in edits}
                self.calls.append(("edit", values))
                if values == {CREO_BORE: 19}:
                    result = {"status": "errors", "errors": ["Creo shaft radial wall is below 1 mm"]}
                    return {"regen": {"status": "ok"} if fault == "shaft-accepts-thin-wall" else result}
                assert values == CREO_SHAFT_EDIT
                self.shaft_values.update(values)
                if fault != "shaft-overwrite":
                    self.paths["shaft"] = path.with_suffix(".10")
                self.paths["shaft"].write_text("modified shaft", encoding="utf-8")
                return saved_edit(self.paths["shaft"])
            assert path == self.paths["plate"]
            edit = edits[0]
            assert edit.op == "set_variable"
            self.calls.append(("edit", edit.name))
            self.value = edit.value
            if cad == "solidworks":
                assert len(edits) == 3 and edits[1].op == "set_dimension" and edits[1].name.startswith("Hole2U@SK_Mount@")
                assert edits[2].op == "set_dimension" and edits[2].name.startswith("Hole1Diameter@SK_Mount@")
                self.hole = edits[1].value
                self.diameter = edits[2].value
            if cad == "creo":
                assert len(edits) == 3 and edits[1].op == "set_variable" and edits[1].name == "CADMCP_DIA_MOUNT"
                assert edits[2].op == "set_variable" and edits[2].name == "CADMCP_HOLEX_MOUNT_2"
                self.diameter = edits[1].value
                self.hole = -edits[2].value
                self.paths["plate"] = path.with_suffix(".10")
            self.paths["plate"].write_text("modified clone", encoding="utf-8")
            return saved_edit(self.paths["plate"])

        def refresh(self, path, preload, *, accept_native_ordinates=False):
            assert accept_native_ordinates is (cad == "solidworks" and path == self.paths["part_drawing"])
            role = next(role for role, candidate in self.paths.items() if candidate == path)
            self.calls.append(("refresh", role))
            expected = [self.paths["shaft"]] if role == "shaft_drawing" else [self.paths["plate"]]
            if role == "assembly_drawing":
                expected.append(self.paths["assembly"])
            assert preload == expected
            if role == "assembly" and fault == "assembly-refresh-error":
                return {"status": "errors", "errors": ["mate failed to regenerate"]}
            if cad == "creo":
                path = path.with_suffix(".4" if role == "assembly" else ".5")
            self.paths[role] = path
            path.write_text("updated native artifact", encoding="utf-8")
            return {"status": "ok", "dangling": 0, "native_file": str(path)}

        def current_document(self, path):
            assert path == self.paths["shaft"]
            return path

        def export(self, path, fmt, output):
            roles = ("shaft",) if fmt == "step" else ("part_drawing", "assembly_drawing", "shaft_drawing")
            assert path in {self.paths[role] for role in roles if role in self.paths}
            header = b"%PDF-" if fmt == "pdf" else b"ISO-10303-21;"
            output.write_bytes(header + b"evidence")
            return output

    adapter = Adapter()
    if cad == "solidworks":
        report["assembly_balloon_instances"] = {"ACP-01": "base", "ACP-02": "pad"}
    if fault is None:
        exercise_native_edit(adapter, sources, output, report)
        evidence = report["native_edit"]
        assert evidence["verified"] is True
        assert evidence["plate_saved_edit_verification"]["sha256"] == file_digest(adapter.paths["plate"])
        assert evidence["after_dimension"]["value_mm"] == 16
        assert evidence["after_assembly_dimension"]["value_mm"] == 22
        assert {Path(row["source_file"]) for row in evidence["deliverables"]} == {
            adapter.paths["part_drawing"], adapter.paths["assembly_drawing"]}
        if cad == "solidworks":
            assert evidence["hole_control_after"]["value"] == 20
            assert evidence["hole_ordinate_after"]["value_mm"] == 20
            assert evidence["hole_diameter_control_after"]["value"] == 8
            assert evidence["hole_diameter_after"]["value_mm"] == 8
        else:
            assert evidence["hole_diameter_control_after"]["value"] == 8
            assert evidence["hole_ordinate_before"]["id"] == evidence["hole_ordinate_after"]["id"]
            assert evidence["hole_ordinate_after"]["value_mm"] == 20
            assert evidence["hole_note_before"]["id"] == evidence["hole_note_after"]["id"]
            assert evidence["hole_note_after"]["text"] == "2×Φ8 mm 通"
        expected_refresh = ["assembly", "assembly_drawing", "part_drawing"]
        expected_read = ["assembly_drawing", "assembly", "part_drawing", "plate"] * 2
        if include_shaft:
            expected_refresh.append("shaft_drawing")
            expected_read += ["shaft_drawing", "shaft"] * 2
            assert [row["value_mm"] for row in evidence["shaft_length"]] == [84, 87]
            assert [note["fit_text"] for note in evidence["shaft_bore"]] == ["H7(+0.015/0)", "H7(+0.018/0)"]
            assert evidence["shaft_after"]["part"]["file"].endswith(".prt.10")
            assert evidence["shaft_after"]["drawing"]["file"].endswith(".drw.5")
            assert evidence["shaft_wall_rejection"]["status"] == "errors"
            assert [item["format"] for item in evidence["shaft_deliverables"]] == ["pdf", "step"]
            assert all(file_digest(Path(item["source_file"])) == item["source_sha256"] for item in evidence["shaft_deliverables"])
        assert [role for action, role in adapter.calls if action == "refresh"] == expected_refresh
        assert [role for action, role in adapter.calls if action == "read"] == expected_read
    else:
        error = {"external-reference": "Wrong or unresolved native references", "old-part-iteration": "Wrong or unresolved native references",
                 "recreated-dimension": "did not survive", "stale-assembly-bounds": "Unexpected native bounds",
                 "stale-assembly-dimension": "Expected one identifiable 22 mm", "assembly-refresh-error": "mate failed to regenerate",
                 "detached-hole-note": "Invalid native hole note", "holes-stop-at-old-height": "Wrong solid volume",
                 "unlinked-thickness": "must drive both the extrusion and top datum",
                 "stale-hole-ordinate": "Expected one identifiable 20 mm ordinate", "recreated-hole-ordinate": "did not survive",
                 "stale-solid-hole": "Wrong native through-hole geometry", "replaced-ordinate-id": "original Creo ordinate object did not survive",
                 "stale-hole-diameter": "Expected one identifiable 8 mm diameter|Invalid native hole note",
                 "only-one-hole-changed": "Wrong solid volume", "recreated-hole-note": "original Creo hole note did not survive",
                 "shaft-old-iteration": "Wrong or unresolved native references",
                 "shaft-stale-fit": "lost the linked diameter or fit", "shaft-recreated-note": "did not preserve the original",
                 "shaft-overwrite": "did not write a new iteration", "shaft-accepts-thin-wall": "accepted an undersized bore wall"}[fault]
        with pytest.raises(RuntimeError, match=error):
            exercise_native_edit(adapter, sources, output, report)
        assert report["native_edit"]["verified"] is False
    if fault == "external-reference":
        assert all(action != "edit" for action, _ in adapter.calls)
    if fault == "assembly-refresh-error":
        assert [role for action, role in adapter.calls if action == "refresh"] == ["assembly"]
    assert all(source.read_text(encoding="utf-8") == source.name for source in sources.values())
