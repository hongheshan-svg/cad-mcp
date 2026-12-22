import hashlib
import json

import pytest

from cadmcp.learn.bom_sources import reconcile
from test_step_structure import exchange, item, link


def fixture(root, *, labels=("Panel", "Cover"), product="Panel_A", extra=False):
    header = ["序号", "SW-文件名称(File Name)", "材料", "数量", "备注"]
    rows = [[str(i), n, "SPCC", "2", "参考"] for i, n in enumerate(labels, 1)]
    drawing = dict(source="solidworks", kind="drawing", status="ok", abs="Z:/Root.SLDDRW",
                   references=["Z:/Root.SLDASM"], drawing={"native_bom": {"tables": [{"cells": rows+[header]}]}})
    top = dict(source="solidworks", kind="assembly", status="ok", abs="Z:/Root.SLDASM",
               components=[dict(name=str(i), file="Z:/Door.SLDASM") for i in range(3)])
    sub = dict(top, abs="Z:/Door.SLDASM", components=[dict(name="P", file="Z:/Panel.SLDPRT")])
    ledger = root / "records.jsonl"
    ledger.write_text("".join(json.dumps(r)+"\n" for r in (drawing, top, sub)), encoding="utf8")
    data = exchange(item(1, "Root"), item(2, "Door"), item(3, product),
                    link(10, 1, 2), link(11, 1, 2), link(12, 2, 3),
                    *([item(4, "Panel"), link(13, 2, 4)] if extra else []))
    step = root / "package.step"
    step.write_bytes(data)
    printed = dict(rows=[dict(item=1, quantity=2, filename_runs=["Panel"], uncertain_columns=[],
                              material_runs=["SPCC"], note_runs=[])])
    return [printed, ledger, drawing["abs"], step, hashlib.sha256(data).hexdigest(), "A"]


def test_missing_row_and_quantity_difference_on_shared_subassembly(tmp_path):
    result = reconcile(*fixture(tmp_path))
    panel, cover = result["rows"]
    assert panel["step_candidates"] == 2 and panel["step_paths"] == [["#10", "#12"], ["#11", "#12"]]
    assert panel["issues"] == ["pdf_note_difference", "assembly_quantity_difference"]
    assert panel["assembly_review"]["candidates"][0]["instances"] == 3
    assert result["parents"][0]["assembly_minus_step"] == 1
    assert {"not_in_extracted_pdf", "no_step_match"} <= set(cover["issues"])
    assert not result["quantity_verified"] and not result["production_release"]


def test_suffix_must_be_explicit_and_cannot_alias_two_items(tmp_path):
    args = fixture(tmp_path)
    args[-1] = None
    assert "no_step_match" in reconcile(*args)["rows"][0]["issues"]
    result = reconcile(*fixture(tmp_path, labels=("Panel", "Panel_A")))
    for row in result["rows"]:
        assert not row["step_candidates"] and "shared_step_name" in row["issues"]
    row = reconcile(*fixture(tmp_path, extra=True))["rows"][0]
    assert "ambiguous_step_definitions" in row["issues"] and row["step_candidates"] is None


def test_reject_wrong_hash_wrong_root_superseded_and_repeated_pdf_item(tmp_path):
    args = fixture(tmp_path)
    args[-2] = "0"*64
    with pytest.raises(ValueError, match="SHA-256"):
        reconcile(*args)
    args = fixture(tmp_path)
    args[0]["rows"] *= 2
    with pytest.raises(ValueError, match="duplicate PDF"):
        reconcile(*args)
    args = fixture(tmp_path)
    ledger = args[1]
    ledger.write_text(ledger.read_text(encoding="utf-8").replace("Root.SLDASM", "Other.SLDASM"), encoding="utf-8")
    with pytest.raises(ValueError, match="STEP root"):
        reconcile(*args)
    with ledger.open("a") as stream:
        stream.write(json.dumps(dict(abs=args[2], status="error")))
    with pytest.raises(ValueError, match="drawing readback"):
        reconcile(*args)
