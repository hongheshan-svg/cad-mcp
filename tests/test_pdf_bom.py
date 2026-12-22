import hashlib
import json

import pytest

from cadmcp.gateway import server
from cadmcp.learn.pdf_bom import inspect_grid


def grid():
    lines = [((0, y), (50, y)) for y in (0, 5, 10, 15)]
    lines.extend(((x, 0), (x, 15)) for x in range(0, 51, 10))
    texts = [((x+1, 1, x+9, 4), s) for x, s in zip(range(0, 50, 10),
             ("序号", "SW-文件名称(File Name)", "材料", "数量", "备注"))]
    for i, title, qty in [(1, "门板", "4"), (2, "电控板", "1")]:
        y = 5*i
        texts.extend([((1, y+1, 4, y+3), str(i)), ((11, y+2.6, 19, y+4.7), "P-01"),
                      ((12, y+.1, 18, y+2), title), ((31, y+1, 34, y+3), qty)])
    return lines, texts


def test_repeated_number_is_never_summed():
    lines, texts = grid()
    result = inspect_grid(lines[::-1], texts[::-1])
    assert result["repeated"] == [dict(number="p-01", items=[1, 2])]
    assert [r["quantity"] for r in result["rows"]] == [4, 1]
    assert result["rows"][0]["filename_runs"] == ["P-01", "门板"]


@pytest.mark.parametrize("extra", [[], [((31, 11, 32, 13), "1.5")],
                                   [((31, 11, 32, 13), "1"), ((33, 11, 34, 13), "2")]])
def test_unknown_quantity_keeps_item_and_note(extra):
    lines, texts = grid()
    row = inspect_grid(lines, texts[:-1]+extra+[((41, 11, 48, 13), "配好")])["rows"][1]
    assert row["quantity"] is None and row["note_runs"] == ["配好"]
    assert "unresolved_quantity" in row["issues"]


def test_crossed_rule_flags_both_rows():
    lines, texts = grid()
    texts[-2] = ((12, 9.8, 18, 12), "电控板")
    result = inspect_grid(lines, texts)
    assert not result["repeated"]
    for row in result["rows"]:
        assert row["uncertain_columns"] == [1] and row["number_candidate"] is None
    texts[-2] = ((12, 9.98, 18, 12), "电控板")
    assert inspect_grid(lines, texts)["repeated"]


def test_reject_missing_border_bad_header_or_multiple_tables():
    lines, texts = grid()
    for strokes, runs in [(lines[:-1], texts), (lines, texts[1:]), (lines, texts+[texts[0]])]:
        with pytest.raises(ValueError):
            inspect_grid(strokes, runs)


def test_mcp_requires_policy_and_hash(svc, tmp_path):
    server.init(svc)
    outside = tmp_path.parent / "outside.pdf"
    assert server.cad_read_pdf_bom(str(outside), "0"*64)["error"]["code"] == "POLICY_DENIED"
    path = svc.policy.workspace_root / "bom.pdf"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(b"incomplete")
    assert "digest" in server.cad_read_pdf_bom(str(path), "0"*64)["error"]["message"]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert server.cad_read_pdf_bom(str(path), digest)["error"]["code"] == "SPEC_INVALID"


@pytest.mark.parametrize("state, count", [(False, 1), (True, 0), (None, None)])
def test_direct_evidence_preserves_pdf_quantity(tmp_path, state, count):
    from cadmcp.learn.pdf_bom import compare_occurrences

    report = inspect_grid(*grid())
    asm = dict(abs="Z:/frame.SLDASM", source="solidworks", kind="assembly", status="ok",
               components=[dict(file="Z:/P-01 门板.sldprt", suppressed=state),
                           dict(file="Z:/P-01 电控板.sldprt", suppressed=False),
                           dict(file="Z:/other/P-01 电控板.sldprt", suppressed=False)])
    ledger = tmp_path / "records.jsonl"
    ledger.write_text(json.dumps(asm), encoding="utf8")
    compare_occurrences(report, tmp_path, asm["abs"])
    first, second = report["rows"]
    assert first["quantity"] == 4 and first["occurrence_review"]["recorded_active"] == count
    assert ("recorded_quantity_difference" in first["issues"]) == (count is not None)
    assert second["occurrence_review"]["recorded_active"] is None
    assert second["occurrence_review"]["paths"] == 2 and not report["assembly_binding_verified"]
    ledger.write_text(json.dumps(asm)+"\n"+json.dumps(dict(asm, status="error")), encoding="utf8")
    with pytest.raises(ValueError):
        compare_occurrences(report, tmp_path, asm["abs"])
