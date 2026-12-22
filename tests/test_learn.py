"""学习现有项目：离线解析、统计草案、人工确认、生效（出图默认值、标准件库、相似件）。"""
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from cadmcp.cli import main
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.learn import textmine as tm
from cadmcp.learn.dwg import read_dwg_json, read_dwg_json_stream
from cadmcp.learn.offline import read_dxf, read_iges, read_pdf, read_step
from cadmcp.learn.records import classify, compare_mass_field, drawing_path_key, from_native, new_record, sheet_name
from cadmcp.learn.scan import discover, scan
from cadmcp.learn.store import Learned


def _pdf(path, lines, size=(1190.55, 841.89), *, off_page=None):
    """最小 PDF：Helvetica 文字（A3 横放）。"""
    content = "BT /F1 10 Tf 40 800 Td " + " ".join(f"({t}) Tj 0 -14 Td" for t in lines) + " ET"
    if off_page:
        content += f" BT /F1 10 Tf {size[0] + 10} 800 Td ({off_page}) Tj ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {size[0]} {size[1]}] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            f"<< /Length {len(content)} >>\nstream\n{content}\nendstream"]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(out)


def _dxf(path, texts, ext=(420, 297)):
    rows = ["0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", "4", "9", "$EXTMIN", "10", "0", "20", "0",
            "9", "$EXTMAX", "10", str(ext[0]), "20", str(ext[1]), "0", "ENDSEC", "0", "SECTION", "2", "ENTITIES"]
    for t in texts:
        rows += ["0", "MTEXT", "8", "0", "1", t]
    rows += ["0", "DIMENSION", "8", "0", "1", "%%c20H7", "42", "20.0", "0", "ENDSEC", "0", "EOF"]
    path.write_text("\n".join(rows) + "\n", encoding="gbk")


def test_textmine():
    text = "技术要求：\\P1. 未注尺寸公差按 GB/T 1804-m。\\P2、未注几何公差按GB/T1184-K\\P3. 调质处理 28~32HRC\\P4. 未注倒角C1"
    assert tm.general_tolerance(tm.clean_mtext(text)) == "GB/T 1804-m"
    assert tm.general_geometric_tolerance(text) == "GB/T 1184-K"
    assert tm.note_lines([text]) == ["未注尺寸公差按 GB/T 1804-m。", "未注几何公差按GB/T1184-K", "调质处理 28~32HRC", "未注倒角C1"]
    assert "调质" in tm.heat_treatments(text) and tm.chamfer_notes(text) == [1.0]
    assert [f["zone"] for f in tm.fits("Φ20H7 孔，轴 30h6，配合 40H7/g6，螺纹 M8")] == ["H7", "h6", "H7"]
    assert tm.fits("40H7/g6")[0]["pair"] == "H7/g6"
    assert tm.fits("50\nR5\nR3\n4\nC1") == []
    assert tm.fits("Φ20 H7\nΦ30\th6") == [{"d": 20, "zone": "H7"}, {"d": 30, "zone": "h6"}]
    assert tm.fits("A24-E-T1-P-20H7 B10X6 6x6 4 R5 8 C1 20H24") == []
    assert tm.fits("Φ20R5 Φ10X6") == [{"d": 20, "zone": "R5"}, {"d": 10, "zone": "X6"}]
    assert tm.fits("2 M4 4 M8 30m6 Φ20M6 40M7/g6") == [
        {"d": 30, "zone": "m6"}, {"d": 20, "zone": "M6"}, {"d": 40, "zone": "M7", "pair": "M7/g6"}]
    assert tm.roughness_values("Ra 3.2 Ra1.6") == [3.2, 1.6]
    assert tm.materials("材料 45 钢") == [] and tm.materials("材料：Q235A") == ["Q235A"]
    assert tm.normalize_material("6061-T6") == "AL6061-T6" or tm.normalize_material("AL 6061-T6") == "AL6061-T6"
    assert tm.code_shape("GW-2024-0013") == "AA-9999-9999"
    assert sheet_name(420, 297) == "A3" and sheet_name(210, 297) == "A4竖"


def test_technical_notes_exclude_repeated_title_cells():
    texts = ["审 核 批准 比例 第 张\n虚构机械工作室\n甲地乙路样例\n阶段标记 S\n图样名称 垫块\n材 料 H62\n"
             "1. 零件表面不得有磕碰划痕\n2. 所有孔口去毛刺\n3. 未注尺寸公差按 GB/T 1804-f\n4. 时效处理后精加工"]
    assert tm.technical_note_lines(texts) == ["零件表面不得有磕碰划痕", "所有孔口去毛刺", "未注尺寸公差按 GB/T 1804-f", "时效处理后精加工"]


def test_fits_exclude_pipe_threads_and_hexadecimal_data_rows():
    assert tm.fits("10.0 G1/8-M 15 G1 / 4 20 R1/2") == []
    assert tm.fits('0123 4567 54B0 89AB \\\n20H7 Φ25G1 40H7/g6') == [
        {"d": 20, "zone": "H7"}, {"d": 25, "zone": "G1"}, {"d": 40, "zone": "H7", "pair": "H7/g6"}]


def test_chamfer_notes_keep_decimal_values_and_reject_ambiguous_leading_zeros():
    assert tm.chamfer_notes("未注倒角为C053\n未注倒角C01\n未注倒角C0,5") == []
    assert tm.chamfer_notes("未标注倒角C0.5\n未注倒角为C1\n未注倒角C12.5") == [.5, 1., 12.5]


def test_fit_support_counts_each_drawing_once():
    from cadmcp.learn.aggregate import build_draft

    records = [{"source": "pdf", "kind": "drawing", "name": name, "file": f"{name}.pdf", "texts": ["20H7 30H7"],
                "drawing": {"dims": [{"fit": "H7"}, {"fit": "H7"}]}}
               for name in ("first", "second")]
    fits = next(item for item in build_draft(records)["items"] if item["id"] == "drawing.fits")
    assert fits["value"] == [{"fit": "H7", "count": 2}]
    assert fits["support"] == fits["of"] == 2


def test_assembly_search_preserves_session_references_as_readback_evidence(tmp_path):
    cached = "C:/Users/user/AppData/Local/Temp/swx39392/VC~~/Fixture/SMC-embedded.SLDPRT"
    converted = "C:/Users/user/AppData/Local/Temp/swx39392/IC~~/Controller.STEP.SLDASM"
    stable = "//server/project/parts/SMC-cylinder.SLDPRT"
    missing = "//server/project/parts/FESTO-cylinder.SLDPRT"
    inactive = "//server/project/parts/THK-guide.SLDPRT"
    ordinary = "D:/archive/swx39392/VC~~/plate.SLDPRT"
    record = {"source": "solidworks", "kind": "assembly", "name": "Fixture",
              "file": "//server/project/Fixture.SLDASM", "abs": "//server/project/Fixture.SLDASM",
              "properties": {}, "texts": [], "errors": []}
    instances = [{"file": stable, "instance": "Cylinder-1"}, {"file": cached, "instance": "Embedded-1"},
                 {"file": missing, "instance": "Pending-1", "suppressed": False},
                 {"file": inactive, "instance": "Inactive-1", "suppressed": True, "configuration": "Stored"},
                 {"file": "", "instance": "Suppressed-1", "suppressed": True}]
    from_native(record, {"components": instances, "configuration": "Production", "properties": {"PartNo": "FX-301"}},
                {"references": [stable, cached, converted, ordinary],
                 "unresolved_references": ["Pending-1", "Unrecorded-1"], "reference_scope": "active_occurrences"}, None)
    drawing = {"source": "solidworks", "kind": "drawing", "name": "Fixture", "file": "//server/project/Fixture.SLDDRW",
               "abs": "//server/project/Fixture.SLDDRW", "references": [cached, ordinary]}
    legacy = {**record, "name": "Previous", "file": "//server/project/Previous.SLDASM", "abs": "//server/project/Previous.SLDASM"}
    learned = Learned(tmp_path / "learn")
    draft = learned.make_draft(records=[record, legacy, drawing])
    indexed = learned._read("index.json", [])
    assert all(row["file"] not in {cached, converted} for row in indexed)
    assert next(row["native_drawing"] for row in indexed if row["file"] == drawing["abs"]) == {
        "model_references": [ordinary], "session_cache_references": [cached],
    }
    assert any(row["file"] == ordinary and row["read_level"] == "drawing_reference" for row in indexed)
    item, = learned.find_similar(kind="assembly", drawing_code="FX-301", limit=1)
    assert item["assembly_references"] == {"model_references": [stable, ordinary],
                                          "session_cache_references": [{"file": cached, "cache_directory": "VC~~",
                                                                        "instances": ["Embedded-1"]},
                                                                       {"file": converted, "cache_directory": "IC~~",
                                                                        "instances": []}],
                                          "configuration": "Production", "reference_scope": "active_occurrences",
                                          "unresolved_references": ["Pending-1", "Unrecorded-1"],
                                          "unresolved_instances": [{"instance": "Pending-1", "reported_file": missing,
                                                                    "suppressed": False}],
                                          "suppressed_instances": [{"instance": "Inactive-1", "reported_file": inactive,
                                                                    "configuration": "Stored", "suppressed": True},
                                                                   {"instance": "Suppressed-1", "suppressed": True}]}
    library = [item["value"]["file"] for item in draft["items"] if item["id"].startswith("library.")]
    assert stable in library and {cached, missing, inactive}.isdisjoint(library)


def test_find_assembly_distinguishes_conflicted_legacy_and_lightweight_occurrences(tmp_path):
    record = {"source": "solidworks", "kind": "assembly", "name": "Fixture",
              "file": "//server/project/Fixture.SLDASM", "abs": "//server/project/Fixture.SLDASM",
              "properties": {}, "texts": [], "errors": []}
    instances = [{"file": "A.SLDPRT", "instance": "A-1", "suppressed": True},
                 {"file": "A.SLDPRT", "instance": "A-2", "suppressed": True, "suppression_state": 0},
                 {"file": "B.SLDPRT", "instance": "B-1", "suppressed": False, "suppression_state": 4}]
    from_native(record, {"components": instances, "properties": {"PartNo": "FX-303"}},
                {"unresolved_references": ["A-1", "B-1"], "reference_scope": "active_occurrences"}, None)
    learned = Learned(tmp_path)
    learned.make_draft(records=[record])
    item, = learned.find_similar(kind="assembly", drawing_code="FX-303")
    assert [r["instance"] for r in item["assembly_state_conflicts"]] == ["A-1"]
    evidence = item["assembly_references"]
    assert evidence["unresolved_instances"][1]["suppression_state"] == 4
    assert evidence["suppressed_instances"][1]["suppression_state"] == 0
    del record["reference_scope"]
    learned.make_draft(records=[record])
    item, = learned.find_similar(kind="assembly", drawing_code="FX-303")
    assert "assembly_state_conflicts" not in item


def test_exact_model_query_follows_archive_usage_across_subassemblies_and_drawings(tmp_path):
    def archived(file, kind, references=(), code=""):
        return {"source": "solidworks", "kind": kind, "file": file, "abs": file, "name": Path(file).stem,
                "properties": {"PartNo": code}, "references": list(references)}

    part = archived("//NAS/Line/Seat.SLDPRT", "part", code="A-101")
    spare = archived("//NAS/Line-backup/Seat.SLDPRT", "part", code="A-101")
    tool = archived("//NAS/Line/Tool.SLDASM", "assembly", ["//nas/line/seat.sldprt", "//NAS/Line/Line.SLDASM"])
    line = archived("//NAS/Line/Line.SLDASM", "assembly", [tool["abs"]])
    direct = archived("//NAS/Line/Seat.SLDDRW", "drawing", [part["abs"]])
    indirect = archived("//NAS/Line/Line.SLDDRW", "drawing", [line["abs"]])
    names_only = {**archived("//NAS/Line/Seat.PDF", "drawing"), "source": "pdf"}
    backup = archived("//NAS/Line-backup/Line.SLDASM", "assembly", [spare["abs"]])
    archive = Learned(tmp_path / "archive")
    archive.make_draft(records=[part, spare, tool, line, direct, indirect, names_only, backup])

    result, = archive.find_similar(kind="part", drawing_code="A-101", source_dir="//NAS/Line")
    assert result["file"] == part["abs"]
    uses = {use["file"]: (use["depth"], use["referenced_file"]) for use in result["archive_uses"]}
    assert uses == {direct["abs"]: (1, part["abs"]), tool["abs"]: (1, "//nas/line/seat.sldprt"),
                    line["abs"]: (2, tool["abs"]), indirect["abs"]: (3, line["abs"])}
    other, = archive.find_similar(kind="part", drawing_code="A-101", source_dir="//NAS/Line-backup")
    assert other["archive_uses"] == [{"kind": "assembly", "file": backup["abs"],
                                     "referenced_file": spare["abs"], "depth": 1}]


def test_learned_drawing_links_respect_project_and_native_references():
    from cadmcp.learn.aggregate import build_draft
    from cadmcp.learn.store import build_index

    def part(path, size):
        return {"source": "solidworks", "kind": "part", "name": "P1", "file": path,
                "abs": path, "bbox_mm": [size, size, size]}

    def drawing(path, name, refs=()):
        return {"source": "pdf", "kind": "drawing", "name": name, "file": path, "abs": path,
                "references": refs, "drawing": {"sheets": [{"size": "A3"}]}}

    a = part("D:/project-a/P1.SLDPRT", 30)
    b = part("D:/project-b/P1.SLDPRT", 300)
    local = drawing("D:/project-a/P1.pdf", "P1")
    referenced = drawing("D:/project-a/detail.pdf", "detail", [r"d:\PROJECT-B\P1.SLDPRT"])
    missing = drawing("D:/project-b/P1-detail.pdf", "P1", ["D:/missing/P1.SLDPRT"])
    unassociated = drawing("D:/project-c/P1.pdf", "P1")
    unresolved = drawing("D:/project-a/P1.SLDDRW", "P1")
    unresolved["drawing"]["unresolved_references"] = ["Front"]
    records = [a, b, local, referenced, missing, unassociated, unresolved]

    issue = {"sheet": "Sheet1", "view": "Front", "id": "D2", "visible": True, "anchor_on_page": True}
    referenced["drawing"]["dangling_annotations"] = [issue]
    missing["drawing"]["dangling_annotations"] = [{**issue, "id": "D3"}]
    index = build_index(records)
    indexed = [row for row in index if row["kind"] == "part"]
    assert [row["drawings"] for row in indexed] == [[local["abs"]], [referenced["abs"]]]
    assert "drawing_issue_references" not in indexed[0]
    assert indexed[1]["drawing_issue_references"] == [{"file": referenced["abs"], "dangling_annotations": [issue]}]
    unresolved_entry = next(row for row in index if row["file"] == unresolved["abs"])
    assert unresolved_entry["drawing_issue_references"] == [{"file": unresolved["abs"], "unresolved_references": ["Front"]}]
    sizes = {row["key"]: row["support"] for row in build_draft(records)["items"] if row["category"] == "sheet"}
    assert sizes == {"part ≤50": 1, "part 250–500": 1}


def test_learned_search_breaks_model_ties_with_native_drawing_links(tmp_path):
    from cadmcp.learn.store import Learned, build_index

    store = Learned(tmp_path)
    native = "D:/project/P1.SLDPRT"
    native_drawing = "D:/project/P1.SLDDRW"
    store._write("index.json", build_index([
        {"source": "step", "kind": "part", "name": "P1", "abs": "D:/export/P1.step", "bbox_mm": [30, 20, 10]},
        {"source": "solidworks", "kind": "part", "name": "P1", "abs": "D:/backup/P1.SLDPRT", "bbox_mm": [30, 20, 10]},
        {"source": "solidworks", "kind": "part", "name": "P1", "abs": native, "bbox_mm": [30, 20, 10]},
        {"source": "solidworks", "kind": "drawing", "name": "P1", "abs": native_drawing, "references": [native]},
    ]))

    first = store.find_similar(kind="part", text="P1", limit=1)[0]
    assert first["file"] == native
    assert first["drawings"] == [native_drawing]


def test_learned_search_finds_models_through_resolved_solidworks_drawings(tmp_path):
    from cadmcp.learn.store import Learned, build_index

    def drawing(path, references, **fields):
        return {"source": "solidworks", "kind": "drawing", "name": "Detail", "abs": path,
                "references": references, **fields}

    existing = {"source": "solidworks", "kind": "part", "name": "P1A0", "abs": "D:/live/P1A0.SLDPRT",
                "bbox_mm": [60, 60, 10]}
    pending = r"\\share\archive\P1A0.SLDPRT"
    assembly = r"\\share\archive\GroupA0.SLDASM"
    original = drawing(r"\\share\Engineering\Detail.SLDDRW",
                       [pending, assembly, "unresolved.SLDPRT", r"D:\LIVE\p1a0.sldprt"],
                       drawing={"unresolved_references": ["Right"]})
    second = drawing(r"\\share\Shop\Detail.SLDDRW", [r"\\SHARE\ARCHIVE\p1a0.sldprt"])
    failed = drawing("D:/pending.SLDDRW", ["D:/NeverRead.SLDPRT"], errors=["open failed"])
    legacy = drawing("D:/legacy.SLDDRW", None)
    store = Learned(tmp_path)
    store._write("index.json", build_index([existing, original, second, failed, legacy]))

    measured, linked = store.find_similar(kind="part", text="P1A0")
    assert measured["file"] == existing["abs"]
    assert linked["file"] == pending and linked["read_level"] == "drawing_reference"
    assert linked["drawings"] == [original["abs"], second["abs"]]
    assert linked["drawing_issue_references"] == [{"file": original["abs"], "unresolved_references": ["Right"]}]
    assert linked["bbox_mm"] is None and linked["mass_kg"] is None and not linked["material"]
    assert all(item["file"] != pending for item in store.find_similar(kind="part", bbox_mm=[60, 60, 10]))
    match, = store.find_similar(kind="assembly", text="GroupA0")
    assert match["file"] == assembly and match["drawings"] == [original["abs"]]
    assert not store.find_similar(kind="part", text="NeverRead")
    assert not store.find_similar(kind="part", text="Unresolved")
    assert store.status()["indexed_models"] == 1
    assert store.status()["indexed_reference_models"] == 2


def test_saved_solidworks_index_uses_named_values_without_inventing_geometry(tmp_path):
    from cadmcp.learn.store import Learned
    from cadmcp.learn.sw_saved_index import _properties

    raw = ('图号:\nP1-A0\n名称:\n零件一\nDescription:\nNOT SPECIFIED\n'
           '材质:\n"SW-Material@part.SLDPRT"\n数量:\n1\nAttribute:\n图号:\n忽略\n')
    props = _properties(raw)
    assert props == {"图号": "P1-A0", "名称": "零件一", "数量": "1"}
    path = "D:/archive/source.SLDPRT"
    stored = {"source": "solidworks", "kind": "part", "name": "source", "abs": path, "read_level": "saved_index",
              "size": 4200, "mtime": 45, "properties": props,
              "saved_index": {"text_fields": {"sketch_text": "D2 430 mm"}}}
    store = Learned(tmp_path)
    store.make_draft(records=[stored])

    result, = store.find_similar(kind="part", text="P1-A0")
    assert result["file"] == path and result["read_level"] == "saved_index"
    assert result["saved_index"]["text_excerpts"] == {"sketch_text": "D2 430 mm"}
    assert result["bbox_mm"] is None and result["mass_kg"] is None
    assert not store.find_similar(kind="part", bbox_mm=[430, 260, 8])
    assert store.status()["indexed_saved_index_models"] == 1 and store.status()["indexed_models"] == 0


def test_assembly_instance_names_are_search_evidence_not_bom_quantities(tmp_path):
    from cadmcp.learn.store import Learned
    from cadmcp.learn.sw_saved_index import compare_component_names

    snapshot = dict(source="solidworks", kind="assembly", name="station", abs="D:/trial/station.SLDASM",
                    size=2600, mtime=31, status="ok")
    saved = dict(snapshot, read_level="saved_index", saved_index={
        "text_fields": {"component_text": "示例垫块-3\t备用\n示例垫块-3\t\n" + " " * 410 + "示例盖板-4"}})
    native = dict(snapshot, components=[{"name": name, "file": "D:/trial/Plate.SLDPRT"}
                                        for name in ("示例盖板-4", "示例垫块-3", "示例垫块-5")])
    diff = compare_component_names(native, saved)
    assert diff == {"status": "review", "saved_count": 3, "native_count": 3,
                    "only_saved": ["示例垫块-3"], "only_native": ["示例垫块-5"]}
    for altered in ({"mtime": 32}, {"size": 2601}, {"abs": "D:/other/station.SLDASM"},
                    {"errors": ["failed"]}, {"saved_index": dict(saved["saved_index"], truncated_fields=["component_text"])}):
        assert compare_component_names(native, dict(saved, **altered)) is None
    store = Learned(tmp_path)
    store.make_draft(records=[dict(native, component_name_comparison=diff), dict(saved, abs="D:/older/station.SLDASM")])
    first, second = store.find_similar(kind="assembly", text="示例盖板")
    assert first["component_matches"] == {"basis": "native", "names": ["示例盖板-4"], "total": 1}
    assert first["component_name_comparison"] == diff and "复核构型" in first["why"]
    assert second["component_matches"]["basis"] == "saved_index" and "assembly_references" not in second
    assert all("component_names" not in row for row in (first, second))
    assert not store.find_similar(kind="assembly", text="备用")
    assert not store.find_similar(kind="assembly", text="示例盖板", source_dir="D:/outside")
    archive = dict(saved, saved_index={"text_fields": {"component_text": "00-BOX-ASM-1"}})
    distractor = dict(snapshot, name="00-RACK-ASM", abs="D:/other/00-RACK-ASM.SLDASM")
    store.make_draft(records=[archive, distractor])
    hit, = store.find_similar(kind="assembly", text="00-box-asm", limit=1)
    assert hit["component_matches"]["names"] == ["00-BOX-ASM-1"]


def test_saved_legacy_article_and_step_candidates_keep_their_explicit_scope(tmp_path):
    from cadmcp.learn.store import Learned, build_index

    part = "D:/archive/70000001.sldprt"
    step = "D:/archive/70000001.step"
    candidate = {"file": step, "kind": "part", "bbox_mm": [30, 20, 10], "type_matches": True,
                 "basis": "same_directory_and_basename"}
    records = [
        {"source": "solidworks", "kind": "part", "name": "70000001", "abs": part, "size": 8192, "mtime": 120,
         "read_level": "saved_index", "properties": {"ARTICLE": "10000042", "REMARK": "HSR25A"},
         "saved_index": {"method": "ole_property_sets"}, "step_export_candidates": [candidate]},
        {"source": "step", "kind": "part", "name": "70000001", "abs": step, "bbox_mm": [30, 20, 10],
         "solidworks_export_sources": [{"file": part, "type_matches": True}]},
    ]
    store = Learned(tmp_path)
    store._write("index.json", build_index(records))

    article, = store.find_similar(kind="part", text="10000042")
    assert article["file"] == part and article["code"] == "" and article["bbox_mm"] is None
    assert article["saved_index"]["method"] == "ole_property_sets" and "ARTICLE" in article["why"]
    assert article["step_export_candidates"] == [candidate]
    by_size, = store.find_similar(kind="part", bbox_mm=[30, 20, 10])
    assert by_size["file"] == step and by_size["solidworks_export_sources"][0]["file"] == part


def test_native_drawing_search_keeps_reference_and_hole_annotation_per_copy(tmp_path):
    from cadmcp.learn.store import build_index

    code = "DEMO.PLT.0009"
    sheet = {"name": "图纸1", "size": "A4", "first_angle": True, "scale": "2:1"}
    views = [{"type": "projected", "scale": 2}]
    callout = {"sheet": 1, "view": "工程图视图1", "annotation": "RD4", "associative": True,
               "position_mm": [131.5, 77.25]}
    model = f"D:/Project/{code}.SLDPRT"
    backup_model = f"D:/Backup/{code}.SLDPRT"
    original = {"kind": "drawing", "source": "solidworks", "name": code, "abs": f"D:/Project/{code}.SLDDRW",
                "references": [model], "drawing": {"sheets": [sheet], "views": views, "dims": [{"kind": "linear"}],
                                                  "hole_callouts": [callout]}}
    backup = {**original, "abs": f"D:/Backup/{code}.SLDDRW", "references": [backup_model],
              "drawing": {"sheets": [sheet], "unresolved_references": ["Side"]}}
    pdf = {"kind": "drawing", "source": "pdf", "name": code, "abs": f"D:/Purchase/{code}.pdf",
           "drawing": {"sheets": [sheet]}}
    store = Learned(tmp_path)
    store._write("index.json", build_index([backup, original, pdf]))

    by_file = {r["file"]: r for r in store.find_similar(kind="drawing", text=code)}

    assert by_file[original["abs"]]["native_drawing"] == {
        "model_references": [model], "sheets": [sheet], "views": views, "dimension_count": 1, "hole_callouts": [callout],
    }
    assert by_file[backup["abs"]]["native_drawing"] == {"model_references": [backup_model], "sheets": [sheet]}
    assert by_file[backup["abs"]]["drawing_issue_references"][0]["unresolved_references"] == ["Side"]
    assert "native_drawing" not in by_file[pdf["abs"]]

    models = {r["file"]: r for r in store.find_similar(kind="part", text=code)}
    assert models[model]["drawing_layout_references"] == [
        {"file": original["abs"], "model_references": [model], "sheets": [sheet], "views": views}]
    assert models[backup_model]["drawing_layout_references"] == [
        {"file": backup["abs"], "model_references": [backup_model], "sheets": [sheet], "unresolved_references": ["Side"]}]

    # A legacy candidate link by filename must not qualify as a native layout example.
    indexed = store._read("index.json", [])
    next(r for r in indexed if r["file"] == model)["drawings"].extend((backup["abs"], pdf["abs"]))
    store._write("index.json", indexed)
    replay = next(r for r in store.find_similar(kind="part", text=code) if r["file"] == model)
    assert replay["drawing_layout_references"] == models[model]["drawing_layout_references"]


def test_assembly_layout_keeps_dangling_annotation_with_its_own_sheet(tmp_path):
    from cadmcp.learn.store import build_index

    model = "D:/Project/Frame.SLDASM"
    sheet = {"name": "Sheet1", "size": "A3"}
    note = {"sheet": "Sheet1", "view": "Front", "id": "Note7", "position_mm": [70, 95]}
    rows = [{"kind": "assembly", "source": "solidworks", "name": "Frame", "abs": model}]
    for i, flags in enumerate(({}, {"dangling_annotations": [note]},
                               {"dangling_annotations": [note], "unresolved_references": ["Side"]})):
        rows.append({"kind": "drawing", "source": "solidworks", "name": f"View{i}",
                     "abs": f"D:/Project/View{i}.SLDDRW", "references": [model],
                     "drawing": {"sheets": [sheet], **flags}})
    store = Learned(tmp_path)
    store._write("index.json", build_index(rows))
    match, = store.find_similar(kind="assembly", text="Frame")
    layouts = {row["file"]: row for row in match["drawing_layout_references"]}
    assert "dangling_annotations" not in layouts[rows[1]["abs"]]
    assert layouts[rows[2]["abs"]]["dangling_annotations"] == [note]
    assert layouts[rows[3]["abs"]]["dangling_annotations"] == [note]
    assert layouts[rows[3]["abs"]]["unresolved_references"] == ["Side"]


def test_find_manufacturing_note_preserves_source_and_actual_model_references(tmp_path):
    from cadmcp.learn.store import build_index

    code = "DEMO.PLT.0003"
    drawing = f"D:/Project/{code}.SLDDRW"
    actual_model = f"D:/Library/{code}.SLDPRT"
    same_name = f"D:/Project/{code}.SLDPRT"
    text = "内侧面喷钼耐磨，层厚 20μm-30μm"
    instructions = "技术要求：\n1. 清除毛刺。\n2. 图号打在不影响装配的面上。"
    note = {"text": text, "id": "n5", "view": "Top", "sheet": 1}
    records = [
        {"source": "solidworks", "kind": "drawing", "abs": drawing, "name": code, "size": 100, "mtime": 20,
         "references": [actual_model],
         "drawing": {"notes": [text, "表面处理", "镀硬铬", instructions], "note_details": [note]}},
        {"source": "solidworks", "kind": "part", "abs": same_name, "name": code},
        {"source": "pdf", "kind": "drawing", "abs": f"D:/Project/{code}.pdf", "name": code,
         "drawing": {"notes": [text]}},
    ]
    store = Learned(tmp_path)
    store._write("index.json", build_index(records))
    notes = [{"file": drawing, "model_references": [actual_model], "size": 100, "mtime": 20,
              "notes": [note, {"text": instructions}]}]

    by_code = {row["file"]: row for row in store.find_similar(kind="part", text=code)}
    assert by_code[actual_model]["read_level"] == "drawing_reference"
    assert by_code[actual_model]["drawing_note_references"] == notes
    assert "drawing_note_references" not in by_code[same_name]
    by_note, = store.find_similar(kind="drawing", text="层厚 20 µm")
    assert by_note["file"] == drawing and by_note["drawing_note_references"] == notes
    assert "工艺说明匹配" in by_note["why"]


def test_native_learning_uses_the_sheet_tab_order_for_note_locations():
    from cadmcp.learn.records import from_native

    record = {"kind": "drawing", "properties": {}, "texts": []}
    note = {"text": "内侧面喷钼耐磨，层厚 20um-30um", "view": "Side", "id": "note1",
            "sheet": 1, "sheet_name": "Rear"}
    extras = {"sheets": [{"name": "Front"}, {"name": "Rear"}]}
    from_native(record, None, {"note_details": [note]}, extras)

    assert record["drawing"]["note_details"] == [{**note, "sheet": 2}]


def test_load_can_read_while_a_native_record_is_being_appended(tmp_path):
    from cadmcp.learn.scan import load

    record = {"abs": "D:/项目/零件.SLDPRT", "name": "零件", "status": "ok"}
    line = json.dumps(record, ensure_ascii=False).encode("utf-8")
    next_record = line.replace("零件".encode(), "原件".encode())
    path = tmp_path / "records.jsonl"
    path.write_bytes(line + b"\n" + next_record[:next_record.index("原".encode()) + 1])
    assert load(tmp_path) == [record]
    path.write_bytes(line + b"\n" + next_record + b"\n")
    assert {row["name"] for row in load(tmp_path)} == {"零件", "原件"}


@pytest.mark.parametrize(("revision_basis", "link_basis"), [
    (None, "compared_title_blocks"),
    ("purchase_bom", "compared_purchase_bom"),
    ("linked_model_property", "compared_native_fields"),
])
def test_historical_pdf_links_keep_the_project_model_and_title_block_evidence(tmp_path, revision_basis, link_basis):
    from cadmcp.learn.store import build_index

    code = "DEMO.ROD.0010"
    name = f"{code} 示例拨杆3"
    model = f"D:/library/device/3D/{name}.SLDPRT"
    drawing = f"D:/library/device/3D/{name}.SLDDRW"
    purchase = f"D:/library/device/Purchase/Tube/{name}.pdf"
    stale = f"D:/library/device/Other/{name}.pdf"
    unrelated = f"D:/library/backup/Purchase/{name}.pdf"
    wrong_revision = f"D:/library/device/Trial/{name}.pdf"
    part = {"source": "solidworks", "kind": "part", "name": name, "abs": model, "size": 1000, "mtime": 90}
    title_evidence = {"model": model, "purchase_pdf": purchase, "code": code, "revision": "A", "page": 1,
                      "source_stats": {"drawing": {"size": 3000, "mtime": 100},
                                       "model": {"size": 1000, "mtime": 90},
                                       "purchase_pdf": {"size": 2000, "mtime": 120}}}
    if revision_basis:
        title_evidence["revision_evidence"] = {"basis": revision_basis, "printed_revision": "", "native_revision": "A"}
    title_check = {"status": "drawing_revision_mismatch", "printed": {"revision": "B"}, "model_identity": {"revision": "A"}}
    records = [
        {"source": "solidworks", "kind": "drawing", "name": name, "abs": drawing, "texts": [code],
         "size": 3000, "mtime": 100, "references": [model.lower()],
         "drawing": {"title_block_comparisons": [title_evidence, {**title_evidence, "purchase_pdf": stale}],
                     "pending_pdf_title_checks": [{"pdf": stale, "model": model, "result": title_check,
                       "source_stats": {**title_evidence["source_stats"], "purchase_pdf": {"size": 2000, "mtime": 121}}}]}},
        *[{"source": "pdf", "kind": "drawing", "name": name, "abs": path, "size": 2000, "mtime": mtime,
           "texts": [printed], "drawing": {"sheets": [{"size": "A4"}]}}
          for path, mtime, printed in ((purchase, 120, code), (stale, 121, code), (unrelated, 120, code),
                                       (wrong_revision, 120, code + "1"))],
    ]
    store = Learned(tmp_path)
    store._write("index.json", build_index([*records, part]))

    indexed = {row["file"]: row for row in store.find_similar(kind="drawing", text=code)}
    compared, candidate = indexed[drawing]["drawing_pdf_references"]
    assert compared["pdf"] == purchase and compared["title_block_comparison"] == title_evidence
    assert compared["revision"] == "A" and compared["page"] == 1
    assert compared["basis"] == link_basis
    assert (compared.get("revision_status") == "unverified") == (revision_basis == "linked_model_property")
    assert candidate["pdf"] == stale and candidate["revision_status"] == "unverified"
    assert candidate["basis"] == "same_project_tree_and_printed_drawing_code"
    assert candidate["title_block_check"] == title_check
    assert all("drawing_pdf_references" not in indexed[path] for path in (unrelated, wrong_revision))
    assert indexed[purchase]["drawing_pdf_references"] == [compared]
    result, = store.find_similar(kind="part", text=code)
    assert result["file"] == model and result["drawing_pdf_references"] == [compared, candidate]

    exact = store.find_similar(kind="drawing", drawing_code=code.lower(), revision="a", source_dir="D:/library/device/")
    assert {row["file"] for row in exact} == (set() if revision_basis == "linked_model_property" else {drawing, purchase})
    assert all(row["drawing_pdf_references"] == [compared] for row in exact)
    scoped = store.find_similar(kind="drawing", drawing_code=code, source_dir="D:/library/device/")
    assert {row["file"] for row in scoped} == {drawing, purchase, stale}

    store._write("index.json", build_index(records))
    pending, = store.find_similar(kind="part", text=code)
    assert pending["file"] == model.lower() and pending["read_level"] == "drawing_reference"
    assert {link["pdf"] for link in pending["drawing_pdf_references"]} == {purchase, stale}
    assert all(link["revision_status"] == "unverified" for link in pending["drawing_pdf_references"])
    assert all("title_block_check" not in link for link in pending["drawing_pdf_references"])


def test_exact_revision_and_code_must_match_the_same_source_pair(tmp_path):
    store = Learned(tmp_path)
    source = "//nas/drawings/Project/P50.SLDPRT"
    old = "//nas/drawings/Project/P50.SLDDRW"
    new = "//nas/drawings/Project/P50B.SLDDRW"
    first = {"drawing": old, "drawing_code": "P50", "revision": "A", "basis": "compared_title_blocks",
             "title_block_comparison": {"page": 1}}
    second = {**first, "drawing": new, "drawing_code": "P50B", "revision": "B"}
    backup = source.replace("/Project/", "/Project-copy/")
    row = {"file": source, "name": "P50", "code": "P50", "title": "", "kind": "part", "source": "solidworks",
           "drawings": [old, new], "drawing_pdf_references": [first, second]}
    layouts = [{"file": file, "kind": "drawing", "native_drawing": {"model_references": [source], "sheets": [{"size": size}]}}
               for file, size in ((old, "A4"), (new, "A3"))]
    store._write("index.json", [row, {**row, "file": backup}, *layouts])
    assert store.find_similar(kind="part", drawing_code="P50", revision="B") == []
    match, = store.find_similar(kind="part", drawing_code="P50", revision="a", source_dir="//NAS/Drawings/Project/")
    assert match["file"] == source and match["drawings"] == [old]
    assert match["drawing_pdf_references"] == [first]
    assert match["drawing_layout_references"] == [{"file": old, **layouts[0]["native_drawing"]}]
    assert len(store.find_similar(kind="part", text="P50")) == 2


@pytest.mark.parametrize(("change", "status"), [
    (None, "compared_title_blocks"), ("version", "drawing_revision_mismatch"),
    ("number", "drawing_code_mismatch"), ("saved_index", "native_model_read_pending"),
    ("different_link", "unconfirmed_title_property_links"), ("blank", "missing_title_identity"),
])
def test_a4_title_comparison_uses_the_linked_revision_and_preserves_material_difference(change, status):
    from cadmcp.learn.production_titles import compare_a4_title_block

    drawing = {"properties": {"图号": '$PRPSHEET:"图号"', "版本": '$PRPSHEET:"版本"'}}
    model = {"properties": {"图号": "DEMO.ROD.0031", "版本": "C", "Revision": "2", "表面处理": "镀锌钝化"},
             "material": "冷拉圆钢", "mass_kg": .9276}
    printed = {"code": "DEMO.ROD.0031", "revision": "C", "material": "Q235",
               "surface_treatment": "镀锌钝化", "mass_text": "g 927.58"}
    if change == "version":
        printed["revision"] = "2"
    if change == "number":
        printed["code"] += "1"
    if change == "saved_index":
        model["read_level"] = "saved_index"
    if change == "different_link":
        drawing["properties"]["版本"] = '$PRPSHEET:"Revision"'
    if change == "blank":
        printed["revision"] = ""
    result = compare_a4_title_block(drawing, model, printed)
    assert result["status"] == status
    if change is None:
        assert result["mass_check"]["status"] == "consistent_with_rounding"
        assert result["review_items"] == [{"field": "material", "reason": "different_text"}]


@pytest.mark.parametrize(("lower", "upper", "code_cell"), [
    ("DEMO.CAM.0009A", "示例支架", "lower"),
    ("示例支架", "DEMO.CAM.0009A", "upper"),
    ("DEMO.CAM.0009A", "DEMO.CAM.0009A", None),
    ("DEMO.CAM.0009B", "示例支架", None),
])
def test_bilingual_purchase_title_preserves_the_code_suffix_and_unprinted_revision(tmp_path, lower, upper, code_cell):
    from cadmcp.learn.production_titles import TitleBlocks, _bilingual_title_cells, configure_title_blocks

    # An invented local layout; the program itself ships no bilingual template.
    boxes = {key: [150 + 2*i, 10*i, 190 + 2*i, 10*i + 8] for i, key in enumerate((
        "material", "surface_treatment", "heat_treatment", "mass_text", "lower_identity", "upper_identity"), 1)}
    template = {"marks": [{"label": "材质", "box": [120, 10, 140, 18]}, {"label": "示例标识", "box": [120, 20, 140, 28]}],
                **boxes}
    path = tmp_path / "title_blocks.yaml"
    path.write_text(yaml.safe_dump({"bilingual": template}, allow_unicode=True), encoding="utf-8")
    loaded = TitleBlocks.model_validate({"bilingual": template}).bilingual
    fields = {m.box: m.label for m in loaded.marks}
    fields.update({loaded.lower_identity: lower, loaded.upper_identity: upper,
                   loaded.material: "AL6061", loaded.mass_text: "86.4"})
    assert _bilingual_title_cells(lambda bounds: fields.get(bounds, ""), "DEMO.CAM.0009A") is None
    try:
        configure_title_blocks(path)
        read = _bilingual_title_cells(lambda bounds: fields.get(bounds, ""), "DEMO.CAM.0009A")
        if code_cell is None:
            assert read is None
        else:
            assert read == {"code": "DEMO.CAM.0009A", "code_cell": code_cell, "title": "示例支架", "revision": "",
                            "material": "AL6061", "surface_treatment": "", "heat_treatment": "", "mass_text": "86.4"}
            fields.pop(loaded.marks[0].box)
            assert _bilingual_title_cells(lambda bounds: fields.get(bounds, ""), "DEMO.CAM.0009A") is None
    finally:
        configure_title_blocks(None)


def test_title_block_file_is_checked_and_used_by_the_service(tmp_path):
    from cadmcp.learn.production_titles import SAMPLE_A4, a4_template, configure_title_blocks, title_block_hint

    path = tmp_path / "title_blocks.yaml"
    local = SAMPLE_A4.model_dump(mode="json")
    local["code"]["label"] = "编号"
    path.write_text(yaml.safe_dump({"a4": local}, allow_unicode=True), encoding="utf-8")
    try:
        configure_title_blocks(path)
        assert a4_template().code.label == "编号" and title_block_hint() == ""
        path.write_text("a4: {code: 1}", encoding="utf-8")
        with pytest.raises(CadError, match="标题栏版式"):
            configure_title_blocks(path)
    finally:
        configure_title_blocks(None)
    assert a4_template() == SAMPLE_A4 and "LEARN.md" in title_block_hint()


def test_quantity_cell_follows_the_local_title_block_file(tmp_path):
    from cadmcp.adapters.solidworks.executor import MM, OpFailed
    from cadmcp.adapters.solidworks.title_metadata import _quantity_target
    from cadmcp.learn.production_titles import configure_title_blocks, legacy_property_names

    # An invented frame: a 60 x 12 name cell with a 10 mm blank cell above it.
    lines = [tuple(v * MM for v in line) for line in
             [(100, 20, 100, 42), (160, 20, 160, 42), (100, 20, 160, 20), (100, 32, 160, 32), (100, 42, 160, 42)]]
    notes = [('$PRP:"Description"', (130 * MM, 26 * MM))]
    path = tmp_path / "title_blocks.yaml"
    path.write_text("quantity: {name_cell_mm: [60, 12], cell_height_mm: 10, text_x_mm: [2, 30, 40], text_y_mm: 5}\nlegacy_properties: [示例料号]",
                    encoding="utf-8")
    with pytest.raises(OpFailed, match="LEARN.md"):
        _quantity_target(lines, notes)
    try:
        configure_title_blocks(path)
        assert _quantity_target(lines, notes) == pytest.approx((100 * MM, 32 * MM, 160 * MM, 42 * MM))
        assert legacy_property_names() == ("示例料号",)
    finally:
        configure_title_blocks(None)


def test_pending_title_models_preserve_project_path_and_inventory_fingerprint():
    from cadmcp.learn.production_titles import pending_model_snapshots

    pending = {"status": "native_model_read_pending", "model_references": [r"\\server\z-drive\Project\Part.SLDPRT"],
               "source_stats": {"model": {"size": 2048, "mtime": 1700}}}
    assembly = {**pending, "model_references": [r"Z:\Another\Part.SLDASM"]}
    collision = {**pending, "model_references": [r"\\server\other-share\Project\Part.SLDPRT"]}
    already_read = {**pending, "status": "compared_title_blocks", "model_references": [r"Z:\Project\Read.SLDPRT"]}
    assert pending_model_snapshots([pending, assembly, collision, already_read], ("Z:/", r"\\server\z-drive")) == {
        r"project\part.sldprt": {(2048, 1700)}, r"another\part.sldasm": {(2048, 1700)},
    }


@pytest.mark.parametrize(("printed", "model_kg", "status", "delta_g"), [
    ("g\n412.56", 0.4126, "consistent_with_rounding", -0.04),
    ("0.036 kg", 0.0357, "consistent_with_rounding", 0.3),
    ("2.374kg", 2.3744, "consistent_with_rounding", -0.4),
    ("187402.35g", 187.4116, "different_beyond_rounding", -9.25),
    ("0.00 kg", 0.0041, "printed_zero_for_nonzero_model", -4.1),
    ("0.053g\n0.053", 0.0528, "ambiguous_printed_mass", None),
    ("0.0528", 0.0528, "ambiguous_printed_mass", None),
    ("kg 0.05 g", 0.0528, "ambiguous_printed_mass", None),
    ("", 0.0528, "missing_printed_mass", None),
    ("47 g", None, "missing_model_mass", None),
])
def test_drawing_weight_uses_explicit_unit_and_rounding(printed, model_kg, status, delta_g):
    result = compare_mass_field(printed, model_kg, native_resolution_kg=0.0001)
    assert result["status"] == status
    assert result.get("delta_g") == delta_g


def test_title_block_comparison_belongs_to_the_reviewed_model(tmp_path):
    from cadmcp.learn.store import build_index

    native = "D:/project/P1A0.SLDPRT"
    second = "D:/project/P2A0.SLDPRT"
    backup = "D:/backup/P1A0.SLDPRT"
    drawing = "D:/project/P1A0.SLDDRW"
    comparison = {"model": native, "purchase_pdf": "D:/project/purchase/P1A0.pdf", "page": 1,
                  "purchase": {"material": "S45C"}, "native": {"material": "AL6061"},
                  "review_items": [{"field": "material", "reason": "different_text"}]}
    rows = [{"source": "solidworks", "kind": "part", "name": Path(path).stem, "abs": path}
            for path in (native, second, backup)]
    rows.append({"source": "solidworks", "kind": "drawing", "name": "P1A0", "abs": drawing,
                 "references": [native, second],
                 "drawing": {"title_block_comparisons": [comparison, {**comparison, "model": backup}]}})
    store = Learned(tmp_path)
    store._write("index.json", build_index(rows))

    matches = {row["file"]: row for row in store.find_similar(text="P1A0 P2A0")}
    assert matches[native]["drawing_title_block_references"] == [{"file": drawing, **comparison}]
    assert matches[second]["drawings"] == [drawing]
    assert all("drawing_title_block_references" not in matches[path] for path in (second, backup))


def test_production_references_stay_with_exact_model(tmp_path):
    from cadmcp.learn.store import build_index

    evidence = {"drawing_code": "P1A0", "purchasing_rows": [
        {"file": "D:/project/ecn.xls", "sheet": "Sheet1", "row": 15, "revision": "A1",
         "review": {"drawing_code_revision": "A0", "reason": "revision_column_mismatch"}},
    ]}
    a0 = {"source": "step", "kind": "part", "name": "P1A0", "abs": "D:/project/P1A0.step",
          "production_references": evidence}
    a1 = {"source": "solidworks", "kind": "part", "name": "P1A1", "abs": "D:/project/P1A1.sldprt"}
    backup = {"source": "step", "kind": "part", "name": "P1A0", "abs": "D:/backup/P1A0.step"}
    store = Learned(tmp_path)
    store._write("index.json", build_index([backup, a0, a1]))
    matches = {row["file"]: row for row in store.find_similar(text="P1A0 P1A1")}
    assert matches[a0["abs"]]["production_references"] == evidence
    assert all("production_references" not in matches[row["abs"]] for row in (a1, backup))
    assert store.find_similar(text="P1A0", limit=1)[0]["file"] == a0["abs"]


def test_search_prefers_observed_assembly_usage_to_a_verified_archive_copy(tmp_path):
    from cadmcp.learn.store import build_index

    evidence = {"drawing_code": "P1A0", "purchasing_rows": [], "assembly_interface_evidence": {"scope": "静态姿态"}}
    archive = {"source": "solidworks", "kind": "part", "name": "P1A0", "abs": "D:/archive/P1A0.SLDPRT",
               "production_references": evidence}
    original = {**archive, "abs": "D:/project/P1A0.SLDPRT", "production_references": {**evidence,
                "assembly_usage": {"assembly": "D:/project/Machine.SLDASM", "configuration": "Default"}}}
    store = Learned(tmp_path)
    store._write("index.json", build_index([archive, original]))
    first, second = store.find_similar(kind="part", text="P1A0", limit=2)
    assert (first["file"], second["file"]) == (original["abs"], archive["abs"])
    assert second["production_references"] == evidence


def test_search_keeps_the_source_of_a_reused_standalone_part_readback(tmp_path):
    from cadmcp.learn.store import build_index

    original = "D:/project/P1.SLDPRT"
    backup = "D:/backup/P1.SLDPRT"
    snapshot = {"method": "standalone_part", "source_sha256": "e" * 64,
                "reused_from": original, "reuse_method": "saved_standalone_record"}
    part = {"source": "solidworks", "kind": "part", "name": "P1", "abs": backup, "readback_snapshot": snapshot}
    drawing = {"source": "solidworks", "kind": "drawing", "name": "P1", "abs": "D:/project/P1.SLDDRW",
               "references": [original]}
    store = Learned(tmp_path)
    store._write("index.json", build_index([part, drawing]))
    found = {row["file"]: row for row in store.find_similar(kind="part", text="P1")}
    assert found[backup]["readback_snapshot"] == snapshot
    assert "readback_snapshot" not in found[original] and found[original]["read_level"] == "drawing_reference"


def test_large_design_review_reference_candidates_are_searchable_without_confirmed_assembly_usage(tmp_path):
    from cadmcp.learn.store import build_index

    part_path = "D:/archive/FixturePart.SLDPRT"
    snapshot = {"basis": "solidworks_large_design_review", "source_sha256": "e" * 64,
                "configuration": "Default", "top_level_occurrences": [{"instance": "FixturePart<1>"}],
                "saved_references": [{"path": "E:/old/FixturePart.SLDPRT"}], "search_candidates": [{"path": part_path}]}
    saved = {"source": "solidworks", "kind": "assembly", "name": "FixtureAssembly",
             "abs": "D:/archive/FixtureAssembly.SLDASM", "saved_assembly_snapshot": snapshot}
    part = {"source": "solidworks", "kind": "part", "name": "FixturePart", "abs": part_path}
    store = Learned(tmp_path)
    store._write("index.json", build_index([saved, part]))
    assembly, = store.find_similar(kind="assembly", text="FixtureAssembly")
    assert assembly["saved_assembly_snapshot"] == snapshot
    assert "assembly_references" not in assembly
    found, = store.find_similar(kind="part", text="FixturePart")
    assert "archive_uses" not in found


def test_resolved_assembly_receipt_checks_disk_files_and_loaded_occurrences(tmp_path):
    from hashlib import sha256
    from cadmcp.learn.assembly_recovery import recovered_assembly_record

    parent = tmp_path / "Assembly.SLDASM"
    part = tmp_path / "Part.SLDPRT"
    for path in (parent, part):
        path.write_bytes(path.name.encode())
    snapshots = {str(path): {"size": path.stat().st_size, "mtime_ns": path.stat().st_mtime_ns,
                             "sha256": sha256(path.read_bytes()).hexdigest()} for path in (parent, part)}
    source = str(parent)
    child = str(part)
    record = {"source": "solidworks", "kind": "assembly", "status": "ok", "abs": source,
              "size": snapshots[source]["size"], "mtime": snapshots[source]["mtime_ns"] // 10**9,
              "references": [child], "configuration": "Default",
              "components": [{"name": "Part-1", "file": child, "configuration": "Default"}],
              "readback_snapshot": {"method": "resolved_local_archive_copy", "source_sha256": snapshots[source]["sha256"],
                                    "loaded_model_sha256": {child: snapshots[child]["sha256"]}}}
    evidence = {"stage": "complete", "processed": 1, "solidworks_exited": True, "source": source,
                "record": record, "snapshots": snapshots, "configuration": "Default",
                "occurrences": [{"instance": "Part-1", "archive_path": child, "configuration": "Default"}],
                "native": {"source": "cad", "kind": "assembly", "file": source, "reference_scope": "active_occurrences",
                           "references": [child], "unresolved_references": []}}
    assert recovered_assembly_record(evidence, scope=tmp_path) == record
    evidence["occurrences"][0]["archive_path"] = source
    with pytest.raises(ValueError, match="occurrences"):
        recovered_assembly_record(evidence, scope=tmp_path)
    evidence["occurrences"][0]["archive_path"] = child
    part.write_bytes(b"X" * part.stat().st_size)
    with pytest.raises(ValueError, match="(snapshot|checksum) changed"):
        recovered_assembly_record(evidence, scope=tmp_path)


@pytest.mark.parametrize("readback", [read_dwg_json, read_dwg_json_stream])
def test_dwg_readback_indexes_dimension_block_text_without_treating_it_as_a_measurement(tmp_path, readback):
    from cadmcp.learn.store import build_index

    if readback is read_dwg_json_stream:
        pytest.importorskip("ijson")
    native = tmp_path / "P1.json"
    native.write_text(json.dumps({
        "FILEHEADER": {"version": "AC1015"},
        "HEADER": {"INSUNITS": 4, "EXTMIN": [0, 0, 0], "EXTMAX": [297, 210, 0]},
        "OBJECTS": [
            {"object": "LAYER", "name": "DIM", "handle": [0, 1, 1]},
            {"object": "BLOCK_HEADER", "name": "_D", "handle": [0, 1, 2]},
            {"entity": "MTEXT", "handle": [0, 1, 3], "ownerhandle": [4, 1, 2, 2], "text": "%%c6.6"},
            {"entity": "MTEXT", "handle": [0, 1, 4], "ownerhandle": [4, 1, 2, 2], "text": r"\U+8D2F\U+7A7F"},
            {"entity": "DIMENSION_DIAMETER", "handle": [0, 1, 5], "layer": [5, 1, 1, 1], "entmode": 2,
             "text_midpt": [14, 15], "block": [5, 1, 2, 2], "act_measurement": -1.0, "user_text": "<> 贯穿"},
            {"entity": "TEXT", "handle": [0, 1, 6], "text_value": "未注尺寸公差按 GB/T 1804-m 执行"},
            {"object": "LAYOUT", "layout_name": "Model", "plotsettings.paper_width": 215.9,
             "plotsettings.paper_height": 279.4},
        ],
    }), encoding="utf-8")
    raw = {"abs": "Z:/P1.DWG", "name": "P1", "source": "dwg", "kind": "drawing", "texts": [], "errors": []}
    record = readback(native, raw)
    [dimension] = record["drawing"]["dims"]
    assert dimension["text"] == "Φ6.6贯穿" and dimension["value"] is None and dimension["text_basis"] == "dimension_block"
    assert dimension["handle"] == 5 and dimension["position"] == [14, 15] and dimension["layer"] == "DIM"
    assert record["drawing"]["notes"] == ["未注尺寸公差按 GB/T 1804-m 执行"] and record["drawing"]["sheets"] == []
    store = Learned(tmp_path)
    store._write("index.json", build_index([record]))
    [found] = store.find_similar(kind="drawing", text="P1")
    assert found["dwg_drawing"]["dimension_examples"] == [dimension]
    assert found["dwg_drawing"]["model_extents_mm"] == [297., 210., 0.]
    assert found["dwg_drawing"]["layouts"][0]["paper_setting"] == [215.9, 279.4]
    assert found["drawing_tolerance_references"] == []


@pytest.mark.parametrize("readback", [read_dwg_json, read_dwg_json_stream])
def test_dwg_readback_keeps_undefined_transforms_out_of_recorded_positions(tmp_path, readback):
    if readback is read_dwg_json_stream:
        pytest.importorskip("ijson")
    native = tmp_path / "P1.json"
    native.write_text('{"OBJECTS":[{"entity":"MTEXT","text":"literal nan",'
                      '"ins_pt":[nan, 2, 0],"transmatrix":[inf, 1]}]}', encoding="utf-8")
    record = readback(native, {"texts": [], "errors": []})
    assert record["texts"] == ["literal nan"]
    assert "position" not in record["drawing"]["note_details"][0]
    assert "2 项未定义" in record["errors"][0]


def test_dwg_stream_preserves_long_quoted_payload_when_repairing_a_later_number():
    from cadmcp.learn.dwg import _normalized_stream

    original = b"x" * (2**20 + 20) + b", nan,"
    source = BytesIO(b'{\n"payload": "' + original + b'",\n"transform": [1, nan, 0]\n}')
    normalized = BytesIO()
    assert _normalized_stream(source, normalized) == 1
    data = json.load(normalized)
    assert data["payload"].encode() == original
    assert data["transform"] == [1, None, 0]


def test_dwg_readback_keeps_other_dimensions_when_an_entity_handle_is_ambiguous(tmp_path):
    native = tmp_path / "P1.json"
    native.write_text(json.dumps({"OBJECTS": [
        {"object": "BLOCK_HEADER", "handle": [0, 1, 1], "entities": [[4, 1, 2, 2]]},
        {"entity": "MTEXT", "handle": [0, 1, 2], "ownerhandle": [4, 1, 1, 1], "text": "12"},
        {"entity": "CIRCLE", "handle": [0, 1, 2]},
        {"entity": "DIMENSION_LINEAR", "handle": [0, 1, 3], "block": [4, 1, 1, 1]},
        {"entity": "DIMENSION_LINEAR", "handle": [0, 1, 4], "user_text": "15", "act_measurement": 15},
    ]}), encoding="utf-8")
    found = read_dwg_json(native, {"texts": [], "errors": []})
    first, last = found["drawing"]["dims"]
    assert first["text"] == "" and first["text_basis"] == "unresolved" and first["ambiguous_dimension_block"]
    assert last["text"] == "15" and last["value"] == 15
    assert found["dwg_drawing"]["duplicate_entity_handle_examples"] == [2]
    assert "重复的图元句柄" in found["errors"][0]


def test_explicit_drawing_search_returns_export_evidence(tmp_path):
    from cadmcp.learn.store import build_index

    original = {"file": "D:/project/P1.drw.7", "kind": "drawing", "iteration": 7,
                "basis": "same_directory_and_basename", "kind_comparison": "same"}
    part = {"source": "step", "kind": "part", "name": "P1", "abs": "D:/project/P1.step",
            "bbox_mm": [20, 10, 5], "bbox_approx": True}
    drawing = {"source": "pdf", "kind": "drawing", "name": "P1", "abs": "D:/project/P1.pdf",
               "texts": ["GB/T 1804-m"], "creo_export_sources": [original]}
    sibling = {"source": "pdf", "kind": "drawing", "name": "P1", "abs": "D:/other-project/pdf/P1.pdf",
               "creo_export_sources": [{**original, "file": "D:/other-project/creo/P1.drw.7",
                                        "basis": "unique_sibling_directories_and_basename"}]}
    backup = {"source": "pdf", "kind": "drawing", "name": "P1", "abs": "D:/backup/P1.pdf"}
    store = Learned(tmp_path)
    store._write("index.json", build_index([backup, sibling, drawing, part]))
    found, next_match, last_match = store.find_similar(kind="drawing", text="P1", limit=3)
    assert found["file"] == drawing["abs"] and found["creo_export_sources"] == [original]
    assert [next_match["file"], last_match["file"]] == [sibling["abs"], backup["abs"]]
    assert found["drawing_tolerance_references"][0]["file"] == drawing["abs"]
    model, = store.find_similar(text="P1")
    assert model["file"] == part["abs"] and model["bbox_approx"]
    assert store.status()["indexed_drawings"] == 3 and store.status()["indexed_models"] == 1


def test_drawing_search_returns_matching_ocr_pages_as_candidates(tmp_path):
    from cadmcp.learn.store import build_index

    scan = {"source": "pdf", "kind": "drawing", "name": "扫描件", "abs": "D:/project/扫描件.pdf",
            "ocr_candidate_pages": [{"page": 1, "lines": ["图号 DEMO-77C01"]},
                                    {"page": 2, "lines": ["图号 DEMO-77C0", "GB/T 1804-m"]}]}
    native = {"source": "solidworks", "kind": "drawing", "name": "DEMO-77C0", "abs": "D:/project/DEMO-77C0.SLDDRW"}
    store = Learned(tmp_path)
    store._write("index.json", build_index([scan, native]))

    preferred, candidate = store.find_similar(kind="drawing", text="demo-77c0")
    assert preferred["file"] == native["abs"]
    assert candidate["file"] == scan["abs"]
    assert candidate["ocr_matches"] == [{"page": 2, "lines": ["图号 DEMO-77C0"], "method": "ocr"}]
    assert "ocr_candidate_pages" not in candidate
    assert candidate["drawing_tolerance_references"] == []
    assert all(row["file"] != scan["abs"] for row in store.find_similar(kind="drawing", text="DEMO-77"))


def test_library_candidates_skip_unreadable_component_names():
    from cadmcp.learn.aggregate import build_draft

    assemblies = [{"source": "step", "kind": "assembly", "name": f"assembly{i}",
                   "file": f"assembly{i}.step", "components": [{"name": "6201\ufffd"}, {"name": "6202"},
                                                                 {"name": "10000.01.02.03.04B 示例支撑板"}]}
                  for i in range(2)]
    items = build_draft(assemblies)["items"]
    assert [item["key"] for item in items if item["category"] == "library"] == ["6202"]


def test_archive_library_keeps_current_models_bound_to_their_source_paths(svc):
    code = "SMC-Sample-Q42"
    candidate_a = f"//nas/Line-A/{code}.SLDPRT"
    candidate_b = f"//nas/Line-B/{code}.SLDPRT"
    unreferenced = f"//nas/Other/{code}.SLDPRT"
    models = [{"source": "solidworks", "kind": "part", "name": code, "abs": file, "file": file,
               "bbox_mm": dimensions} for file, dimensions in ((candidate_a, [40, 25, 10]), (candidate_b, [80, 25, 10]),
                                                                (unreferenced, [100, 30, 10]))]
    models[0]["properties"] = {"品牌": "VerifiedSupplier"}
    assemblies = [{"source": "solidworks", "kind": "assembly", "name": "Fixture", "file": "Fixture.SLDASM",
                   "abs": f"//nas/{line}/Fixture.SLDASM", "references": [reference],
                   "components": [{"name": "Cylinder-1", "file": reported}]}
                  for line, reference, reported in (("Line-A", candidate_a, candidate_a.upper()),
                                                     ("Line-B", candidate_b, f"{code}.SLDPRT"))]
    svc.learned.make_draft(records=[*assemblies, *models])
    assert svc.search_library(code)["items"] == []
    item, = svc.search_library(code, include_archive=True)["items"]
    assert item["file"] is None and item["used_in"] == 2 and item["origin"] == "archive"
    choices = {drawing_path_key(row["file"]): row for row in item["source_candidates"]}
    assert set(choices) == {drawing_path_key(candidate_a), drawing_path_key(candidate_b)}
    for model, owner in zip(models[:2], assemblies, strict=True):
        match = choices[drawing_path_key(model["abs"])]
        assert match["bbox_mm"] == model["bbox_mm"] and match["basis"] == "loaded_reference"
        assert match["used_by"] == match["loaded_by"] == [owner["abs"]]
    assert svc.search_library("VerifiedSupplier", include_archive=True)["items"] == [item]
    assert svc.learned.approved_items() == []

    svc.learned.make_draft(records=[*assemblies[:1], *models])
    selected, = svc.search_library(code, include_archive=True)["items"]
    assert drawing_path_key(selected["file"]) == drawing_path_key(candidate_a)
    assert selected["bbox_mm"] == models[0]["bbox_mm"]


@pytest.mark.parametrize("separator", [b"", b"\r\n"])
def test_iges_reads_paired_entity_records_and_checks_completion(tmp_path, separator):
    path = tmp_path / "measured.iges"
    assert classify(path) == ("igs", "model")
    rows = [("S", 1, ""), ("G", 1, "1H,,1H;"),
            ("D", 1, f"{128:8d}"), ("D", 2, f"{128:8d}{'':24}{0:8d}"),
            ("D", 3, f"{106:8d}"), ("D", 4, f"{106:8d}{'':24}{11:8d}"),
            ("P", 1, "128;"), ("P", 2, "106;"),
            ("T", 1, "S      1G      1D      4P      2")]
    payload = [f"{content:72}{section}{number:7}".encode("ascii") for section, number, content in rows]
    path.write_bytes(separator.join(payload))
    record = read_iges(path, new_record(path, tmp_path, "igs", "model"))
    assert record["iges_entities"] == [{"type": 106, "form": 11, "count": 1},
                                       {"type": 128, "form": 0, "count": 1}]
    assert record["errors"] and "bbox_mm" not in record
    path.write_bytes(separator.join(payload[:-1]))
    with pytest.raises(ValueError, match="terminate"):
        read_iges(path, new_record(path, tmp_path, "igs", "model"))


def test_offline_readers(tmp_path):
    _pdf(tmp_path / "a.pdf", ["GB/T 1804-m", "Ra 3.2", "20H7"], off_page="Ra 6.3")
    rec = read_pdf(tmp_path / "a.pdf", new_record(tmp_path / "a.pdf", tmp_path, "pdf", "drawing"))
    assert rec["drawing"]["sheets"][0]["size"] == "A3"
    assert rec["texts"] == ["GB/T 1804-m", "Ra 3.2", "20H7"]
    _dxf(tmp_path / "b.dxf", ["{\\fSimSun|b0;技术要求\\P1. 未注圆角R2}"])
    rec = read_dxf(tmp_path / "b.dxf", new_record(tmp_path / "b.dxf", tmp_path, "dxf", "drawing"))
    assert rec["drawing"]["sheets"][0]["size"] == "A3"
    assert tm.fillet_notes("\n".join(rec["texts"])) == [2.0]
    assert rec["drawing"]["dims"][0]["value"] == 20.0 and "Φ20H7" in rec["texts"]
    (tmp_path / "c.step").write_text(
        "ISO-10303-21;\nDATA;\n#1=PRODUCT('SHAFT-01','shaft',$,(#2));\n#3=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "#4=CARTESIAN_POINT('',(200.,30.,30.));\n#5=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n", encoding="utf-8")
    rec = read_step(tmp_path / "c.step", new_record(tmp_path / "c.step", tmp_path, "step", "model"))
    assert rec["kind"] == "part" and rec["bbox_mm"] == [200, 30, 30] and rec["properties"]["product"] == "SHAFT-01"


def test_step_reads_wrapped_entities_and_quoted_delimiters(tmp_path):
    path = tmp_path / "wrapped.step"
    path.write_bytes(b"ISO-10303-21; DATA; /* #9=PRODUCT('bad','', '',()); */\r\n"
                     b"#1=PROD\r\nUCT( 'p;''art',\r\n'a\r\nb','',());\r\n"
                     b"#2=CARTESIAN_POINT('',(0.,0.,0.)); #3=CARTESIAN_POINT('',(0.,\r\n2.E0,3.));\r\n"
                     b"#4=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(\r\n.CENTI.,.METRE.));\r\n"
                     b"ENDSEC; END-ISO-10303-21;")
    result = read_step(path, new_record(path, tmp_path, "step", "model"))
    assert result["kind"] == "part" and result["properties"]["product"] == "p;'art"
    assert result["bbox_mm"] == [0, 20, 30] and not result["errors"]


def test_step_reports_missing_terminator_and_avoids_fabricating_units(tmp_path):
    path = tmp_path / "unfinished.step"
    start = b"ISO-10303-21; DATA; #1=PRODUCT('P','P','',()); #2=CARTESIAN_POINT('',(0.,0.,0.));"
    path.write_bytes(start + b"#3=CARTESIAN_POINT('',(1.,2.,3")
    result = read_step(path, new_record(path, tmp_path, "step", "model"))
    assert result["properties"]["product"] == "P" and "bbox_mm" not in result
    assert any("结束标记" in msg for msg in result["errors"])
    path.write_bytes(start + b"#3=CARTESIAN_POINT('',(1.,2.,3.)); ENDSEC; END-ISO-10303-21;")
    result = read_step(path, new_record(path, tmp_path, "step", "model"))
    assert "bbox_mm" not in result and not result["errors"]
    path.write_bytes(b"")
    with pytest.raises(ValueError, match="文件为空"):
        read_step(path, new_record(path, tmp_path, "step", "model"))


def test_step_recognizes_standard_short_entities(tmp_path):
    path = tmp_path / "compact.step"
    path.write_bytes(b"ISO-10303-21; DATA; #1=PRDCT('sensor','sensor','',());"
                     b"#2=CRTPNT('',(1.,0.,3.)); #3=CRTPNT('',(11.,20.,33.));"
                     b"#4=(LNGUNT()NMDUNT(*)SUNT(.MILLI.,.METRE.)); ENDSEC; END-ISO-10303-21;")
    info = read_step(path, new_record(path, tmp_path, "step", "model"))
    assert info["kind"] == "part" and info["properties"]["product"] == "sensor"
    assert info["bbox_mm"] == [10, 20, 30]


def test_step_recognizes_explicit_two_dimensional_drawing(tmp_path):
    path = tmp_path / "sheet.step"
    header = (b"ISO-10303-21; DATA; #1=(GEOMETRIC_REPRESENTATION_CONTEXT(2)"
              b"REPRESENTATION_CONTEXT('Sheet','2')); #2=DRAWING_SHEET_REVISION('Sheet',(#18,#25),#1,'V1');"
              b"#5=(GEOMETRIC_REPRESENTATION_CONTEXT(3)REPRESENTATION_CONTEXT('Unused','3'));")
    trailer = b"ENDSEC; END-ISO-10303-21;"
    path.write_bytes(header + trailer)
    info = read_step(path, new_record(path, tmp_path, "step", "model"))
    assert info["kind"] == "drawing" and info["step_drawing"] == {"sheet_revision_count": 1, "coordinate_dimension": 2}
    assert "bbox_mm" not in info
    path.write_bytes(header + b"#3=CRTPNT('',(0.,0.,0.)); #4=PRDCT('model','model','',());" + trailer)
    mixed = read_step(path, new_record(path, tmp_path, "step", "model"))
    assert mixed["kind"] == "part" and "step_drawing" not in mixed


def test_discover_keeps_latest_creo_iteration(tmp_path):
    for name in ("a.prt.1", "a.prt.3", "a.prt.2", "~$x.SLDPRT", "b.SLDDRW", "c.txt"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    (tmp_path / "backup").mkdir()
    (tmp_path / "backup" / "d.SLDPRT").write_text("x", encoding="utf-8")
    names = sorted(p.name for _, p in discover([tmp_path]))
    assert names == ["a.prt.3", "b.SLDDRW"]
    assert classify(tmp_path / "a.prt.3") == ("creo", "part")


class FakeAdapter:
    cad = "solidworks"

    def __init__(self, data):
        self.data = data

    def learn_survey(self, path):
        d = self.data[path.name]
        return d.get("inspect"), d.get("native"), d.get("extras"), []


def _project(tmp_path):
    """3 个零件 + 3 张图 + 2 个装配（共用两个标准件/外购件）。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    data = {}
    common = [{"name": "公司", "value": "某某机械"}, {"name": "审核", "value": "张工"}]
    for i, (bbox, mat) in enumerate((([200, 30, 30], "45#"), ([180, 28, 28], "45#"), ([100, 80, 10], "Q235")), 1):
        (proj / f"P{i}.SLDPRT").write_text("x", encoding="utf-8")
        (proj / f"P{i}.SLDDRW").write_text("x", encoding="utf-8")
        data[f"P{i}.SLDPRT"] = {"inspect": {
            "kind": "part", "material": mat, "bbox_mm": bbox, "mass_kg": 1.0,
            "features": [{"name": "倒角1", "type": "Chamfer"}, {"name": "旋转1", "type": "Revolution"}],
            "dimensions": [{"name": "D1@倒角1", "value": 1.0, "unit": "mm", "feature": "倒角1"}],
            "properties": common + [{"name": "图号", "value": f"GW-2024-00{i}1"}, {"name": "名称", "value": f"传动轴{i}"}]}}
        data[f"P{i}.SLDDRW"] = {"inspect": {"kind": "drawing", "properties": common},
                                "native": {"references": [str(proj / f"P{i}.SLDPRT")],
                                           "note_texts": ["技术要求\n1. 未注尺寸公差按 GB/T 1804-m。\n2. 锐边倒钝，去除毛刺。\n3. 调质处理 220~250HBW"]},
                                "extras": {"sheets": [{"size": "A3", "scale": "1:2"}], "views": [{"type": "named"}],
                                           "dims": [{"kind": "diameter", "value": 20, "tol": "fit_with_tol", "fit": "h6"}]}}
    for name in ("A1", "A2"):
        (proj / f"{name}.SLDASM").write_text("x", encoding="utf-8")
        data[f"{name}.SLDASM"] = {"inspect": {"kind": "assembly", "properties": common, "components": [
            {"instance": "GB_T70.1-M6x20-1", "file": "C:/lib/GB_T70.1-M6x20.SLDPRT"},
            {"instance": "SMC-CDQ2B20-1", "file": "C:/lib/气缸 CDQ2B20-10.SLDPRT"},
            {"instance": "P1-1", "file": str(proj / "P1.SLDPRT")}]}}
    _pdf(proj / "old.pdf", ["GB/T 1804-m", "Ra 3.2"])
    return proj, FakeAdapter(data)


def test_scan_draft_approve_and_apply(tmp_path):
    proj, adapter = _project(tmp_path)
    learned = Learned(tmp_path / "learned")
    stats = scan([proj], learned.corpus, {"solidworks": adapter}, log=lambda _: None)
    assert stats["ok"] == 9 and stats["error"] == 0
    assert scan([proj], learned.corpus, {"solidworks": adapter}, log=lambda _: None)["unchanged"] == 9  # 续跑跳过
    draft = learned.make_draft()
    items = {i["id"]: i for i in draft["items"]}
    assert items["drawing.general_tolerance"]["value"] == "GB/T 1804-m"
    assert items["drawing.general_tolerance"]["support"] == 4  # 3 张 SW 图 + 1 份 PDF
    assert any(i["value"] == "锐边倒钝，去除毛刺。" for i in draft["items"] if i["category"] == "notes")
    assert items["title_block.公司"]["value"] == "某某机械" and items["title_block.审核"]["value"] == "张工"
    assert items["design.part_no_format"]["value"] == "AA-9999-9999"
    assert items["design.materials"]["value"][0] == {"material": "45#", "count": 2}
    assert 1.0 in items["design.chamfers"]["value"]
    assert {"fit": "h6", "count": 3} in items["drawing.fits"]["value"]
    assert items["library.GB_T70.1-M6x20"]["value"]["category"] == "standard"
    assert items["library.气缸 CDQ2B20-10"]["value"]["category"] == "purchased"
    assert "P1" not in {i["key"] for i in draft["items"] if i["category"] == "library"}
    assert all(not i["enabled"] for i in draft["items"])
    assert "现有项目学习报告" in (learned.root / "report.md").read_text(encoding="utf-8")
    assert learned.approved_items() == []  # 草案不生效

    # 在 draft.yaml 里勾选后 approve
    data = yaml.safe_load((learned.root / "draft.yaml").read_text(encoding="utf-8"))
    for i in data["items"]:
        i["enabled"] = i["id"] in ("drawing.general_tolerance", "title_block.公司", "title_block.审核", "library.GB_T70.1-M6x20")
    (learned.root / "draft.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert learned.approve(by="王工")["approved"] == 4
    assert learned.drawing_defaults() == {"general_tolerance": "GB/T 1804-m",
                                          "title_block": {"公司": "某某机械", "checker": "张工"}}
    # 重新出草案时已确认的条目保持勾选
    assert {i["id"] for i in learned.make_draft()["items"] if i["enabled"]} >= {"drawing.general_tolerance"}
    with pytest.raises(ValueError):
        learned.approve(["no.such"])
    learned.revoke(["title_block.审核"])
    assert "checker" not in learned.drawing_defaults()["title_block"]

    similar = learned.find_similar("part", [29, 29, 190], "45", "传动轴")
    assert [r["name"] for r in similar[:2]] == ["P1", "P2"] and similar[0]["drawings"]


def test_service_applies_learned_defaults(tmp_path, svc):
    learned = svc.learned
    learned.root.mkdir(parents=True)
    (learned.root / "conventions.yaml").write_text(yaml.safe_dump({"items": [
        {"id": "drawing.general_tolerance", "category": "drawing", "key": "general_tolerance", "value": "GB/T 1804-c",
         "support": 5, "of": 5, "note": ""},
        {"id": "title_block.设计", "category": "title_block", "key": "设计", "value": "AI", "support": 5, "of": 5, "note": ""},
        {"id": "library.GB_T70.1-M6x20", "category": "library", "key": "GB_T70.1-M6x20", "support": 3, "of": 3, "note": "",
         "value": {"code": "GB_T70.1-M6x20", "title": "内六角螺钉", "category": "standard", "file": "C:/lib/x.SLDPRT"}},
    ]}, allow_unicode=True), encoding="utf-8")
    svc.change_begin("L")
    svc.build(PartSpec.model_validate({"name": "P", "part_no": "P-1", "title": "板", "material": "Q235",
                                       "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 50},
                                                "thickness": 10}}))
    r = svc.build(DrawingSpec.model_validate({"model": "P"}))
    assert r["learned_defaults"] == {"general_tolerance": "GB/T 1804-c", "title_block": {"designer": "AI"}}
    assert "GB/T 1804-c" in json.dumps(r, ensure_ascii=False)
    r = svc.build(DrawingSpec.model_validate({"model": "P", "name": "P_2", "general_tolerance": "GB/T 1804-f",
                                              "title_block": {"designer": "李工"}}))
    assert "learned_defaults" not in r  # spec 写了的以 spec 为准
    found = svc.search_library("GB_T70")["items"]
    assert found and found[-1]["origin"] == "learned"
    assert svc.get_conventions()["drawing_defaults"]["general_tolerance"] == "GB/T 1804-c"
    with pytest.raises(Exception):
        svc.find_similar()


def test_source_general_tolerance_blocks_release_until_spec_selects_a_grade(svc):
    original = {"file": "DEMO.TRAY.0004.pdf",
                "notes": ["图中线性尺寸的一般公差按 GB/T 1804-H 级，形位精度按 GB/T 1184-k 级。"]}
    svc.change_begin("ToleranceSource")
    svc.build(PartSpec.model_validate({"name": "P", "part_no": "P-1", "title": "板", "material": "Q235",
                                       "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 50},
                                                "thickness": 10}}))
    spec = DrawingSpec(model="P", tolerance_reference=original)
    review = svc.build(spec)
    dimension, geometry = review["tolerance_review"]
    assert dimension["status"] == "invalid" and dimension["selected"] is None
    assert dimension["reference"][0]["value"] == "GB/T 1804-H"
    assert geometry["selected"] == "GB/T 1184-K" and geometry["origin"] == "reference"
    assert not review["rules"]["passed"]
    assert any("未注尺寸公差待审定" in note for note in svc._get("P_DRW").resolved.notes)
    saved = Path(review["file"]).with_suffix(".spec.json")
    reloaded = DrawingSpec.model_validate_json(saved.read_bytes())
    assert "general_tolerance" not in reloaded.model_fields_set
    assert not svc.build(reloaded)["rules"]["passed"]
    with pytest.raises(CadError, match="drawings_no_error") as blocked:
        svc.commit("A")
    assert blocked.value.code == CHECKS_NOT_PASSED

    corrected = svc.build(spec.model_copy(update={"general_tolerance": "GB/T 1804-f"}))
    assert corrected["rules"]["passed"]
    assert corrected["tolerance_review"][0]["selected"] == "GB/T 1804-f"
    assert any(row["rule"] == "D026" and row["severity"] == "warning" for row in corrected["rules"]["findings"])
    result = svc.commit("A")
    manifest = json.loads((Path(result["release"]) / "change_report.json").read_text(encoding="utf-8"))
    assert manifest["general_tolerance_reviews"]["P_DRW"] == corrected["tolerance_review"]


def test_learning_uses_the_printable_tolerance_notes_without_losing_invalid_sources():
    from cadmcp.adapters.solidworks.learn import _printable_tolerance_notes
    from cadmcp.learn.aggregate import build_draft

    off_page = SimpleNamespace(GetText=lambda: "GB/T 1804-f, GB/T 1184-H", GetAnnotation=lambda: object(),
                               GetExtent=lambda: (.31, .01, 0., .45, .04, 0.), GetNext=lambda: None)
    printed = SimpleNamespace(GetText=lambda: "图中线性尺寸的一般公差按 GB/T 1804-H 级，形位精度按 GB/T 1184-k 级。",
                               GetAnnotation=lambda: object(), GetExtent=lambda: (.01, .01, 0., .12, .04, 0.),
                               GetNext=lambda: off_page)
    view = SimpleNamespace(GetFirstNote=lambda: printed)
    ex = SimpleNamespace(_qi=lambda obj, _: obj, _native_annotation_visible=lambda _: True)
    notes = _printable_tolerance_notes(ex, [view], (.297, .21))
    assert notes == [printed.GetText()]
    record = {"file": "tray.SLDDRW", "abs": "/tray.SLDDRW", "name": "tray", "source": "solidworks", "kind": "drawing",
              "texts": [printed.GetText(), off_page.GetText()], "drawing": {"printable_tolerance_notes": notes}}
    draft = build_draft([record])
    assert {item["id"]: item["value"] for item in draft["items"] if item["applies"] == "auto"} == {
        "drawing.general_geometric_tolerance": "GB/T 1184-K"}
    [issue] = draft["tolerance_issues"]
    assert issue["status"] == "invalid" and issue["declarations"][0]["text"] == printed.GetText()
    assert tm.general_tolerance("按ＧＢ／Ｔ１８０４—２０００—Ｍ执行") == "GB/T 1804-m"
    assert tm.general_tolerance("GB/T1804-m；GB/T1804-f") is None


def test_cli_learn_offline(tmp_path, capsys):
    proj = tmp_path / "p"
    proj.mkdir()
    _pdf(proj / "a.pdf", ["GB/T 1804-m"])
    _pdf(proj / "b.pdf", ["GB/T 1804-m"])
    ld = str(tmp_path / "learned")
    assert main(["learn", "scan", str(proj), "--learn-dir", ld, "--workspace", str(tmp_path / "ws")]) == 0
    assert main(["learn", "draft", "--learn-dir", ld]) == 0
    assert main(["learn", "approve", "--ids", "drawing.general_tolerance", "--learn-dir", ld]) == 0
    assert main(["learn", "status", "--learn-dir", ld]) == 0
    out = capsys.readouterr().out
    assert '"approved": 1' in out and '"records": 2' in out


def test_from_native_drawing_dims_fallback(tmp_path):
    (tmp_path / "d.SLDDRW").write_text("x", encoding="utf-8")
    rec = from_native(new_record(tmp_path / "d.SLDDRW", tmp_path, "solidworks", "drawing"), None,
                      {"dimensions": [{"kind": "diameter", "value_mm": 20, "prefix": "Φ", "suffix": "H7"}],
                       "note_texts": [], "dangling_annotations": [{"id": "D1", "visible": True}]}, None)
    assert rec["drawing"]["dims"] == [{"kind": "diameter", "value": 20, "text": "ΦH7"}]
    assert rec["drawing"]["dangling_annotations"] == [{"id": "D1", "visible": True}]


def test_sw_drawing_extras_reads_sheets_views_and_fits():
    from math import radians
    from types import MethodType
    from types import SimpleNamespace as NS

    from cadmcp.adapters.solidworks.executor import SwExecutor
    from cadmcp.adapters.solidworks.learn import drawing_extras

    tol = NS(Type=8, GetMaxValue=lambda: 0.0, GetMinValue=lambda: -0.000013, GetHoleFitValue=lambda: "",
             GetShaftFitValue=lambda: "h6")
    dim = NS(SystemValue=0.02, Tolerance=tol)
    display = NS(GetDimension2=lambda i: dim, Type2=6, GetText=lambda k: "<MOD-DIAM>" if k == 1 else "")
    angular_tol = NS(Type=2, GetMaxValue=lambda: radians(.5), GetMinValue=lambda: radians(-.5))
    angular_dim = NS(SystemValue=radians(90), Tolerance=angular_tol)
    angle = NS(GetDimension2=lambda i: angular_dim, Type2=3, GetText=lambda k: "")
    arc = NS(GetDimension2=lambda i: NS(SystemValue=.015), Type2=4, GetText=lambda k: "")
    chamfer = NS(GetDimension2=lambda i: NS(SystemValue=radians(45),
                                          GetSystemChamferValues=lambda length, angle: (True, .002, radians(45))),
                  Type2=10, GetText=lambda k: "4-" if k == 1 else "")
    symmetric_tol = NS(Type=4, GetMaxValue=lambda: .00003, GetMinValue=lambda: 0.)
    symmetric = NS(GetDimension2=lambda i: NS(SystemValue=.010, Tolerance=symmetric_tol), Type2=2, GetText=lambda k: "")
    broken = NS(GetDimension2=lambda i: (_ for _ in ()).throw(RuntimeError("COM")))
    view = NS(Type=6, ScaleDecimal=0.5, GetOrientationName=lambda: "*前视",
              GetDisplayDimensions=lambda: (display, angle, arc, chamfer, symmetric, broken))
    sheet = NS(GetProperties2=lambda: (6, 12, 1.0, 2.0, True, 0.297, 0.21, False), GetTemplateName=lambda: "C:/t/a4.slddrt")
    drawing = NS(GetSheetNames=lambda: ("图纸1",), Sheet=lambda n: sheet, GetViews=lambda: ((sheet, view),))
    ex = NS(model=drawing, _qi=lambda m, i: m, _k=lambda n, d: d)
    ex._dim_value = MethodType(SwExecutor._dim_value, ex)
    out = drawing_extras(ex)
    assert out["sheets"] == [{"name": "图纸1", "size": "A4", "w": 297, "h": 210, "paper": "A4", "first_angle": True,
                              "scale": "1:2", "template": "C:/t/a4.slddrt"}]
    assert out["views"] == [{"type": "standard", "scale": 0.5, "orientation": "*前视"}]
    assert out["dims"] == [{"kind": "diameter", "value": 20.0, "unit": "mm", "text": "<MOD-DIAM>", "tol": "fit_with_tol",
                            "upper": 0.0, "lower": -0.013, "fit": "h6"},
                           {"kind": "angular", "value": 90.0, "unit": "deg", "tol": "bilateral", "upper": .5, "lower": -.5},
                           {"kind": "arc_length", "value": 15.0, "unit": "mm"},
                           {"kind": "chamfer", "value": 2.0, "unit": "mm", "angle_deg": 45.0, "text": "4-"},
                           {"kind": "linear", "value": 10.0, "unit": "mm", "tol": "symmetric", "upper": .03, "lower": -.03}]
