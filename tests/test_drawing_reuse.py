import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from cadmcp.changeset import _sha256
from cadmcp.drawing_reuse import DrawingReuse
from cadmcp.drawing_set import ReviewFile
from cadmcp.errors import CadError
from cadmcp.gateway.drawing_set import check_drawing_set
from test_drawing_set import _drawing_tree, trial


def review(path):
    return ReviewFile(file=str(path), sha256=_sha256(path))


@pytest.mark.parametrize("fixture,quantity", [(trial, 2), (_drawing_tree, 4)])
def test_identical_sheets_are_selected_once_without_losing_occurrences(tmp_path, fixture, quantity):
    policy, scope = fixture(tmp_path)
    ref, = scope.parts
    scope.parts *= 2
    assert check_drawing_set(policy, scope)["counts"] == {"ambiguous": 1}
    alias = tmp_path / "another-review.json"
    alias.write_bytes(Path(ref.file).read_bytes())
    doc = review(alias)
    req = DrawingReuse(scope=scope, reviews=[doc, doc])
    result = check_drawing_set(policy, req)
    row, = result["coverage"]
    assert row["status"] == "linked" and int(row.get("installed", row["qty"])) == quantity
    match, = row["matches"]
    assert len(match["sources"]) == 2
    assert result["search"]["additional_sources"] == 1 and result["selected_parts"] == 1
    selected = type(scope)(**result["check_request"])
    assert selected.parts == [ref] and len(scope.parts) == 2
    assert check_drawing_set(policy, selected)["counts"] == {"linked": 1}
    assert result["status"] == "hold" and not result["registered"] and not result["production_release"]
    assert result["requires_native_view_check"] and not result["configuration_on_part_sheet_verified"]


def test_discover_by_bom_without_selecting_names_or_reading_unrelated_files(tmp_path):
    policy, scope = trial(tmp_path)
    scope.parts.clear()
    evidence = tmp_path / "p.json"
    data = json.loads(evidence.read_bytes())
    data["drawings"].append(dict(name="Other", native=dict(native_sha256={"missing.SLDPRT": "f"*64})))
    evidence.write_text(json.dumps(data), "utf8")
    req = DrawingReuse(scope=scope, reviews=[review(tmp_path/"a.json"), review(evidence)])
    result = check_drawing_set(policy, req)
    assert result["search"]["skipped_sheets"] == 2
    assert result["check_request"]["parts"][0]["drawing"] == "Part"
    (tmp_path / "Part.pdf").write_bytes(b"stale")
    with pytest.raises(CadError, match="changed"):
        check_drawing_set(policy, req)


@pytest.mark.parametrize("issue", ["digest", "revision", "unclassified", "absent", "none"])
def test_do_not_send_unresolved_candidates(tmp_path, issue):
    policy, scope = trial(tmp_path, old=issue == "digest", rev="T1" if issue == "revision" else "T2")
    scope.parts.clear()
    if issue in ("unclassified", "absent"):
        scope.requirements["Q"] = scope.requirements["P"]
    if issue == "unclassified":
        del scope.requirements["P"]
    ref = review(tmp_path / ("a.json" if issue == "none" else "p.json"))
    result = check_drawing_set(policy, DrawingReuse(scope=scope, reviews=[ref]))
    assert result["check_request"] is None
    if issue in ("digest", "revision"):
        assert result["counts"] == {"mismatch": 1}


@pytest.mark.parametrize("issue", ["different_pdf", "different_drawing", "changed_title", "changed_evidence"])
def test_no_merge_on_partial_or_inconsistent_identity(tmp_path, issue):
    policy, scope = trial(tmp_path)
    data = json.loads((tmp_path / "p.json").read_bytes())
    sheet, = data["drawings"]
    alias = tmp_path / "copy.json"
    if issue == "different_pdf":
        page = tmp_path / "other.pdf"
        page.write_bytes(b"other")
        sheet["pdf"].update(file=page.name, sha256=_sha256(page))
    elif issue == "different_drawing":
        path = tmp_path / "Other.SLDDRW"
        path.write_bytes(b"other")
        old = sheet["file"]
        sheet.update(name="Other", file=str(path))
        sheet["native"].update(name="Other", file=str(path))
        sheet["pdf"]["drawing_file"] = str(path)
        refs = sheet["pdf"]["loaded_native_references"]
        refs[str(path)] = refs.pop(old)
        for key in ("native", "pdf"):
            hashes = sheet[key]["native_sha256"]
            del hashes[old]
            hashes[str(path)] = _sha256(path)
    elif issue == "changed_title":
        for cell in sheet["native"]["title_metadata_cells"] + sheet["pdf"]["title_metadata_print_checks"]:
            if cell["property"] == "Revision":
                cell.update(text="T3", native_value="T3")
                if "printed" in cell:
                    cell.update(printed="T3")
    alias.write_text(json.dumps(data), "utf8")
    req = DrawingReuse(scope=scope, reviews=[review(alias)])
    if issue == "changed_evidence":
        alias.write_bytes(b"{}")
    if issue.startswith("changed"):
        with pytest.raises(CadError):
            check_drawing_set(policy, req)
    else:
        result = check_drawing_set(policy, req)
        assert result["counts"] == {"ambiguous": 1} and result["check_request"] is None


def test_require_sources_and_keep_reprint_separate(tmp_path):
    _, tree = _drawing_tree(tmp_path)
    tree.parts.clear()
    with pytest.raises(ValidationError):
        DrawingReuse(scope=tree)
    tree.reprint = dict(review=tree.root.structure, structures={"a": tree.root.structure, "b": tree.root.structure})
    with pytest.raises(ValidationError):
        DrawingReuse(scope=tree, reviews=[tree.root.structure])


def test_identical_model_under_another_name_needs_the_bindable_source(tmp_path):
    policy, scope = trial(tmp_path)
    record, = scope.parts
    scope.parts.clear()
    old = tmp_path / "current" / "Part.SLDPRT"
    renamed = tmp_path / "Renamed.SLDPRT"
    renamed.write_bytes(old.read_bytes())
    data = json.loads(Path(record.file).read_bytes())
    sheet, = data["drawings"]
    for side in ("native", "pdf"):
        hashes = sheet[side]["native_sha256"]
        hashes[str(renamed)] = hashes.pop(str(old))
    sheet["pdf"]["loaded_native_references"][sheet["file"]] = [str(renamed)]
    copy = tmp_path / "renamed.json"
    copy.write_text(json.dumps(data), "utf8")
    req = DrawingReuse(scope=scope, reviews=[review(copy)])
    first = check_drawing_set(policy, req)
    assert first["check_request"] is None and first["blockers"][0]["reason"] == "model_filename_differs"
    req.reviews.append(review(Path(record.file)))
    result = check_drawing_set(policy, req)
    assert result["check_request"]["parts"] == [record.model_dump()]
    assert not result["blockers"] and result["search"]["additional_sources"] == 1
