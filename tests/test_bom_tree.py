import json

import pytest

from cadmcp.learn.pdf_bom import compare_occurrences


def component(name, file, **kw):
    return dict(name=name, file="Z:/" + file, **kw)


def assembly(name, *components, **kw):
    return dict(abs="Z:/" + name, kind="assembly", source="solidworks", status="ok",
                components=components, configuration="A", **kw)


def review(root, *records, qty=2):
    (root / "records.jsonl").write_text(
        "".join(json.dumps(r)+"\n" for r in records), encoding="utf-8-sig")
    report = dict(issues=[], rows=[dict(filename_runs=["Hinge X-", "1"], quantity=qty, issues=[])])
    compare_occurrences(report, root, "Z:/Root.SLDASM", trace_subassemblies=True)
    return report, report["rows"][0]


def test_parent_multiplicity_and_suppression(tmp_path):
    top = assembly("Root.SLDASM", component("left", "Sub.sldasm"),
                   component("right", "Sub.sldasm", suppressed=False, configuration="A"),
                   component("inactive", "Sub.sldasm", suppressed=True))
    sub = assembly("Sub.SLDASM", *(component(f"h{i}", "Hinge X-1.sldprt", configuration="A", suppressed=False)
                                  for i in range(2)))
    result, row = review(tmp_path, top, sub)
    tree = row["tree_review"]
    assert tree["status"] == "candidate_difference" and not tree["quantity_verified"]
    assert result["tree_review"]["excluded_suppressed"] == 1
    assert row["quantity"] == 2 and "check_parent_unit" in row["issues"]
    hit, = tree["candidates"]
    assert hit["instances"] == 4 and hit["parent_instances"] == 2
    assert hit["unknown_suppression"] == hit["unknown_configuration"] == 2
    assert hit["unverified_parent_version"] == 4
    assert sorted(hit["examples"]) == [["left", "h0"], ["left", "h1"], ["right", "h0"], ["right", "h1"]]


@pytest.mark.parametrize("reason", ["cycle", "missing_assembly", "version_mismatch", "configuration_mismatch"])
def test_do_not_expand_wrong_branch(tmp_path, reason):
    child = component("sub", "Sub.sldasm", configuration="B" if reason == "configuration_mismatch" else "A")
    root = assembly("Root.SLDASM", child)
    sub = assembly("Sub.sldasm", component("leaf", "Hinge X-1.sldprt"))
    rows = [root, sub]
    if reason == "cycle":
        child["file"] = root["abs"]
    if reason == "missing_assembly":
        rows.append(dict(abs=sub["abs"], status="error"))
    if reason == "version_mismatch":
        root["readback_snapshot"] = dict(method="nested_assembly_mirror", source_sha256="a"*64,
                                          loaded_model_sha256={sub["abs"]: "b"*64})
        sub["readback_snapshot"] = dict(source_sha256="c"*64)
    result, row = review(tmp_path, *rows)
    assert row["tree_review"]["status"] == "no_match"
    assert result["tree_review"]["incomplete_branches"] == {reason: 1}


def test_distinct_paths_or_configurations_do_not_merge(tmp_path):
    top = assembly("Root.SLDASM", component("a", "Hinge X-1.sldprt", configuration="A"),
                   component("b", "Hinge X-1.sldprt", configuration="B"),
                   component("c", "other/Hinge X-1.sldprt", configuration="A"))
    _, row = review(tmp_path, top)
    assert row["tree_review"]["groups"] == 3 and row["tree_review"]["status"] == "ambiguous_source"


def test_missing_quantity_stays_blank_and_expansion_bounded(tmp_path, monkeypatch):
    top = assembly("Root.SLDASM", component("a", "Hinge X-1.sldprt"))
    _, row = review(tmp_path, top, qty=None)
    assert row["tree_review"]["status"] == "missing_printed_quantity" and row["quantity"] is None
    monkeypatch.setattr("cadmcp.learn.bom_tree._MAX_EDGES", 0)
    with pytest.raises(ValueError, match="traversal"):
        review(tmp_path, top)
