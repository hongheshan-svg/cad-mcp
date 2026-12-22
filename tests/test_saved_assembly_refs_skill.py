from pathlib import Path
from runpy import run_path

import pytest

audit = run_path(str(Path(__file__).parents[1] / "skills/mechanical-drawing/scripts/audit_saved_assembly_refs.py"))["audit"]


def test_compare_saved_dependencies_without_rebinding_names():
    refs = [{"path": p} for p in ("E:/A/\x7f板.sldprt", "e:/a/\x7f板.SLDPRT", "E:/A/架.SLDASM",
                                   "F:/A/人.SLDPRT", "E:/A/线.SLDASM")]
    inventory = (dict(format="solidworks", path=p) for p in
                 ("Z:/A/\x7f板.SLDPRT", "Z:/A/板.sldprt", "Z:/B/架.sldasm", "Z:/C/架.sldasm", "Z:/A/人.SLDPRT"))
    result = audit(refs, inventory, "E:/A", "Z:/A")
    assert result["saved_rows"] == 5 and result["distinct_paths"] == 4
    assert result["native_verified"] is False
    exact, many, external, missing = result["references"]
    assert exact["status"] == "relative_match" and exact["candidates"] == ["Z:\\A\\\x7f板.SLDPRT"]
    assert many["status"] == "ambiguous" and len(many["candidates"]) == 2
    assert external["status"] == "name_only" and external["expected"] is None
    assert missing["status"] == "no_name_match" and not missing["candidates"]


@pytest.mark.parametrize("path", ["E:/A/../a.sldasm", "E:a.sldprt", "a.sldprt", "E:/A/test.step", None])
def test_saved_reference_requires_absolute_native_file(path):
    with pytest.raises(ValueError):
        audit([{"path": path}], [], "E:/A", "Z:/A")


def test_saved_index_preserves_control_characters_and_counts_repeated_parts():
    refs = [{"path": p} for p in ("E:/A/\x7f板.sldprt", "F:/B/架.sldasm", "E:/A/架.sldprt", "E:/A/垫-1.sldprt")]
    index = {"text_fields": {"component_text": "\x7f板-1\tNOT SPECIFIED\n板-1\n架-2\n垫-1-1\n垫-1-2\n垫-1-3\n垫-1-3"}}
    result = audit(refs, [], "E:/A", "Z:/A", saved_index=index)
    assert not result["native_verified"]
    assert result["index_occurrences"] == dict(total=7, unresolved=["板-1", "架-2", "垫-1-3", "垫-1-3"],
                                               missing_from_inventory=["\x7f板-1", "垫-1-1", "垫-1-2"])
    assert result["references"][-1]["index_labels"] == ["垫-1-1", "垫-1-2"]
    index["truncated_fields"] = ["component_text"]
    with pytest.raises(ValueError, match="truncated"):
        audit(refs, [], "E:/A", "Z:/A", saved_index=index)
