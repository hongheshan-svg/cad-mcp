from pathlib import Path

from cadmcp.drawing_review import _comparison_html, _edit_outcomes_html, edit_review_evidence
from cadmcp.review_comparison import compare_reviews


def test_review_compares_verified_ordinate_groups_and_flat_dimensions():
    def package(coordinates, width):
        return {"drawings": [{"name": "Bracket", "file": "Bracket.SLDDRW", "basis": "registered_plan",
            "native": {"status": "verified", "dimensions": [], "note_details": [], "sheet_metal_dimensions": [
                {"ref": "ord:right.y", "kind": "ordinate", "view": "right", "coordinates_mm": coordinates,
                 "associative": True, "nominal": True},
                {"ref": "flat_w", "kind": "linear", "view": "flat_pattern", "value_mm": width,
                 "planned_mm": width, "associative": True, "nominal": True},
            ]}}]}

    before = package([0., 34., 118.], 67.913)
    after = package([0., 29., 123.], 70.163)
    comparison, = compare_reviews(before, after, lambda key: key)
    groups = {row["id"]: row for row in comparison["changes"]}
    assert set(groups) == {"ord:right.y", "flat_w"}
    assert groups["ord:right.y"]["before"]["coordinates_mm"] == [0., 34., 118.]
    assert groups["ord:right.y"]["after"]["coordinates_mm"] == [0., 29., 123.]
    assert groups["flat_w"]["after"]["value_mm"] == 70.163
    assert all(row["kind"] == "sheet_metal_dimension" for row in groups.values())

    del before["drawings"][0]["native"]["sheet_metal_dimensions"]
    legacy, = compare_reviews(before, after, lambda key: key)
    assert legacy["unavailable"] == ["sheet_metal_dimension"] and not legacy["changes"]


def test_sheet_metal_dimensions_verify_saved_identity_and_bend_attachment():
    from types import SimpleNamespace
    import pytest
    from cadmcp.detailing import Dim
    from cadmcp.drawing_quality import verify_saved_sheet_metal_dimensions

    plan = SimpleNamespace(flat_pattern=(70.2, 143.), dims=[
        Dim("flat_pattern", "linear", "u", 70.2, "70.2", "flat_w"),
        Dim("flat_pattern", "linear", "u", 27.36, "27.36", "flat_bend0"),
        Dim("right", "ordinate", "y", 0., "0", "ord:right.y=0"),
        Dim("right", "ordinate", "y", 29., "29", "ord:right.y=29"),
        Dim("right", "ordinate", "y", 123., "123", "ord:right.y=123"),
    ])

    def dimension(name, view, kind, value):
        return {"name": name, "view": view, "native_id": name, "kind": kind, "value_mm": value,
                "associative": True, "nominal": True}

    report = {"dimensions": [dimension("A", "展开", "linear", 70.2), dimension("B", "展开", "linear", 27.3602),
                dimension("C", "右视", "ordinate", 0.), dimension("D", "右视", "ordinate", 29.),
                dimension("E", "右视", "ordinate", 123.)],
              "flat_pattern_views": [{"name": "展开"}],
              "flat_bend_dimensions": [{"name": "B", "view": "展开", "bend_lines": [[[2., -10.], [2., 10.]]]}],
              "sheet_metal_dimension_bindings": {
                  "flat": {"flat_w": {"view": "展开", "id": "A"}, "flat_bend0": {"view": "展开", "id": "B"}},
                  "ordinates": [{"role": "right", "view": "右视", "axis": "y",
                                  "members": {"ord:right.y=123": "E", "ord:right.y=0": "C", "ord:right.y=29": "D"}}],
              }}
    width, bend, ordinates = verify_saved_sheet_metal_dimensions(plan, report)
    assert width["value_mm"] == 70.2 and bend["value_mm"] == 27.3602 and ordinates["coordinates_mm"] == [0., 29., 123.]

    report["flat_bend_dimensions"][0]["bend_lines"] = [None]
    with pytest.raises(ValueError, match="lost its native bend-line reference"):
        verify_saved_sheet_metal_dimensions(plan, report)
    report["flat_bend_dimensions"][0]["bend_lines"] = [[[2., -10.], [2., 10.]]]
    report["dimensions"][3]["associative"] = False
    with pytest.raises(ValueError, match="ord:right.y=29"):
        verify_saved_sheet_metal_dimensions(plan, report)


def test_review_comparison_tracks_logical_drawing_and_preserves_unnamed_note_counts():
    old = {"name": "fixture.drw.5", "file": "work/unit-a/fixture.drw.5", "basis": "native_file",
           "native": {"status": "verified", "dimensions": [],
                      "note_details": [{"sheet": 1, "text": "Old print date"}] * 2}}
    new = {"name": "fixture.drw.6", "file": "work/unit-a/fixture.drw.6", "basis": "native_file",
           "native": {"status": "verified", "dimensions": [],
                      "note_details": [{"sheet": 1, "text": "New print date"}]}}
    other = {**new, "file": "work/unit-b/fixture.drw.6", "native": {"status": "failed"}}

    def key(file):
        path = Path(file)
        return path.parent, path.stem

    compared, added = compare_reviews({"drawings": [old]}, {"drawings": [new, other]}, key)
    assert compared["status"] == "matched" and compared["name"] == new["name"]
    removed, added_note = compared["changes"]
    assert removed["before"] == {"text": "Old print date"} and removed["after"] is None and removed["count"] == 2
    assert added_note["before"] is None and added_note["after"] == {"text": "New print date"}
    assert added["status"] == "added"


def test_older_registered_review_compares_authored_notes_without_assuming_an_unlinked_field():
    note = {"id": "title-material", "sheet": 1, "view": "图页", "text": '$PRP:"Material"'}
    drawing = {"name": "plate", "file": "plate.SLDDRW", "basis": "registered_plan"}
    old = {**drawing, "native": {"status": "verified", "dimensions": [], "native_notes": [note]}}
    new = {**drawing, "native": {**old["native"], "note_details": [
        {**note, "text": "45钢", "symbolic_text": note["text"]},
    ]}}
    compared, = compare_reviews({"drawings": [old]}, {"drawings": [new]}, lambda file: file)
    assert compared["changes"] == []
    assert not compared["note_property_links_available"]


def test_review_comparison_reports_a_hole_deviation_change_at_the_same_nominal_diameter():
    drawing = {"name": "seal", "file": "seal.SLDDRW", "basis": "registered_plan"}
    measure = {"ref": "SealBore", "view": "Top", "kind": "diameter", "value_mm": 4,
               "diameter_tolerance": {"upper": .02, "lower": 0}, "diameter_tolerance_precision": 2}
    previous = {**drawing, "native": {"status": "verified", "dimensions": [], "hole_diameters": [measure]}}
    changed = {**measure, "diameter_tolerance": {"upper": .01, "lower": 0}}
    current = {**previous, "native": {**previous["native"], "hole_diameters": [changed]}}
    result, = compare_reviews({"drawings": [previous]}, {"drawings": [current]}, lambda file: file)
    difference, = result["changes"]
    assert difference["kind"] == "dimension"
    assert difference["before"]["diameter_tolerance"]["upper"] == .02
    assert difference["after"]["diameter_tolerance"]["upper"] == .01
    comparison = {"baseline": "baseline/review.json", "drawings": [result]}
    html = _comparison_html(comparison, lambda rows, *_: "".join(rows))
    assert "上偏差 +0.02 mm · 下偏差 0 mm" in html
    assert "上偏差 +0.01 mm · 下偏差 0 mm" in html


def test_review_comparison_tracks_section_deviation_and_shaft_display_precision():
    drawing = {"name": "fixture", "file": "fixture.SLDDRW", "basis": "registered_plan"}
    floor = {"ref": "pocket.floor_thickness", "view": "Section", "kind": "linear", "value_mm": 8,
             "deviations_mm": [-.03, .03], "tolerance_type": "symmetric", "nominal_precision": 0, "tolerance_precision": 2}
    shaft = {"ref": "JournalDiameter", "view": "Front", "kind": "diameter", "value_mm": 20,
             "diameter_tolerance": {"upper": .015, "lower": .002}, "precision": 3}

    def review(section, journal):
        return {"drawings": [{**drawing, "native": {"status": "verified", "dimensions": [], "note_details": [],
                                                  "section_floor_dimensions": [section], "shaft_diameter_tolerances": [journal]}}]}

    prior = review(floor, shaft)
    equivalent = review(floor, {**shaft, "diameter_tolerance": {"upper": .01500000000000001, "lower": .002}})
    same, = compare_reviews(prior, equivalent, lambda file: file)
    assert same["changes"] == []
    latest = review({**floor, "deviations_mm": [-.02, .03], "tolerance_type": "bilateral"}, {**shaft, "precision": 4})
    result, = compare_reviews(prior, latest, lambda file: file)
    differences = {row["id"]: row for row in result["changes"]}
    assert differences["pocket.floor_thickness"]["after"]["deviations_mm"] == [-.02, .03]
    assert differences["JournalDiameter"]["after"]["diameter_tolerance_precision"] == 4
    comparison = {"baseline": "baseline/review.json", "drawings": [result]}
    html = _comparison_html(comparison, lambda rows, *_: "".join(rows))
    assert "下偏差 -0.03 mm · 对称公差" in html and "下偏差 -0.02 mm · 双向公差" in html
    assert "下偏差 +0.002 mm · 偏差 3 位小数" in html and "下偏差 +0.002 mm · 偏差 4 位小数" in html


def test_review_edit_evidence_rechecks_the_entire_receipt(tmp_path):
    work = tmp_path / "work"
    fixture = work / "Fixture.SLDASM"
    catalog = tmp_path / "Shim.SLDPRT"
    drawing = work / "Fixture.SLDDRW"
    edit = {"file": "Bracket.SLDPRT", "description": "Bracket edit", "findings": [], "refreshed": [
        {"file": drawing.name, "status": "ok", "annotation_references_verified_after_save": True,
         "pdf_inspection": {"page_count": 2}, "pdf_native_sha256": {drawing.name: "drawing", fixture.name: "assembly"},
         "pdf_external_sha256": {str(catalog): "original"}},
    ], "assembly_verification": {fixture.name: {"before": {"interferences": [{"volume_mm3": 12}]},
         "after": {"file": str(fixture), "sha256": "assembly", "references": {str(catalog): "original"}, "interferences": []}}}}
    checked = {drawing: "drawing", fixture: "assembly", catalog: "original"}
    for snapshot, status in ((checked, "matched"), ({**checked, catalog: "replacement"}, "changed"),
                             ({drawing: "drawing", fixture: "assembly"}, "incomplete")):
        result = edit_review_evidence(edit, work, snapshot, {drawing: "001.pdf"})
        row, = result["refreshed"]
        assert row["input_match"]["status"] == status
        assert result["assembly_verification"][fixture.name]["input_match"] == row["input_match"]
        assert row["pdf_page_count"] == 2 and row["current_pdf"] == "001.pdf"
    changed = edit_review_evidence(edit, work, {**checked, catalog: "replacement"}, {drawing: "001.pdf"})
    assert changed["refreshed"][0]["input_match"]["changed_files"] == [str(catalog)]
    html = _edit_outcomes_html([changed], lambda rows, *_: "".join(rows))
    assert all(term in html for term in ('当前 PDF', '改版 PDF 2 页', '改版干涉对照', '标注关联已核对',
                                        '输入已有变化', 'Shim.SLDPRT', '<td>1</td><td>0</td>'))


def test_review_comparison_uses_only_reconciled_assembly_bom_rows():
    file = "work/fixture.SLDDRW"
    drawing = {"name": "fixture", "file": file, "basis": "registered_plan",
               "native": {"status": "verified", "dimensions": [], "note_details": []}}
    mount = {"item": 2, "part_no": "FX-201", "qty": 1, "title": "Mount", "material": "AL6061", "file": "work/mount.SLDPRT"}
    block = {"item": 1, "part_no": "FX-202", "qty": 1, "title": "Gauge", "material": "AL6061", "file": "work/gauge.SLDPRT"}
    holder = {"item": 1, "part_no": "FX-203", "qty": 1, "title": "Holder", "material": "S45C", "file": "work/holder.SLDPRT"}
    shim = {"item": 3, "part_no": "FX-204", "qty": 1, "title": "Shim", "material": "S45C", "file": "work/shim.SLDPRT"}

    def review(*boms):
        return {"drawings": [drawing], "assemblies": [{"file": "work/fixture.SLDASM", "boms": list(boms)}]}

    original = {"drawing": file, "status": "verified", "source": "cad", "configuration": "Standard",
                "drawing_bom_verification": {"file": file, "rows": [block, mount, shim]}}
    changed_mount = {**mount, "item": 4, "qty": 2, "material": "S45C", "file": "work/steel_mount.SLDPRT"}
    revised = {**original, "configuration": "Wide",
               "drawing_bom_verification": {"file": file, "rows": [shim, changed_mount, holder]}}
    unchanged, = compare_reviews(review(original), review(original), lambda path: path)
    assert unchanged["bom_compared"] and unchanged["changes"] == []

    result, = compare_reviews(review(original), review(revised), lambda path: path)
    assert result["bom_compared"] and result["unavailable"] == []
    source, *rows = result["changes"]
    assert (source["kind"], source["before"]["configuration"], source["after"]["configuration"]) == (
        "bom_configuration", "Standard", "Wide")
    by_code = {row["id"]: row for row in rows}
    assert by_code.keys() == {"FX-201", "FX-202", "FX-203"}
    assert by_code["FX-202"]["after"] is None and by_code["FX-203"]["before"] is None
    assert by_code["FX-201"]["before"]["qty"] == 1
    assert by_code["FX-201"]["after"] == {key: changed_mount.get(key) for key in
                                            ("item", "qty", "title", "material", "file", "displayed_label")}

    for not_verified in (review(), review({**revised, "status": "incomplete"}), review({**revised, "source": "specification"})):
        pending, = compare_reviews(review(original), not_verified, lambda path: path)
        assert pending["unavailable"] == ["bom"] and pending["changes"] == []
