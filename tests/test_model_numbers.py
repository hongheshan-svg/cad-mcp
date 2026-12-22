import json

import anyio
import pytest

from cadmcp.gateway import server
from cadmcp.learn.model_numbers import review_numbers
from cadmcp.learn.store import Learned


def write(root, rows, name="records.jsonl"):
    (root / name).write_text("".join(json.dumps(r)+"\n" for r in rows), encoding="utf8")


def sw(path, number, **extra):
    return dict(abs=path, source="solidworks", status="ok", properties={"图号": number},
                **{"kind": "part", **extra})


def test_mcp_separates_filename_and_property_evidence(svc, tmp_path):
    svc.learned = Learned(tmp_path)
    root = svc.learned.corpus
    root.mkdir(exist_ok=True)
    part = "Z:/a/X02 frame.SLDPRT"
    assy = "Z:/a/X01 cover.SLDASM"
    write(root, [sw(part, "X01"), sw(assy, "X01", kind="assembly", components=[{"file": part}])])
    api = server.init(svc)

    async def run():
        return (await api.call_tool("cad_review_model_numbers", dict(
            numbers=["x01", "X02"], check_names=True, limit=1))).structured_content

    result = anyio.run(run)
    a, b = result["results"]
    assert a["declared_paths"] == 2 and a["differences"] == ["kind"]
    assert a["models"][0]["assembly_paths"] == [assy]
    assert b["declared_paths"] == 0 and b["flags"] == ["filename_number_difference"]
    assert not result["identity_verified"] and not result["production_release"]
    assert not review_numbers(root, ["x02"])["results"][0]["paths"]


def test_latest_failure_revokes_fields_and_assembly_refs(tmp_path):
    old = sw("/p.sldprt", "X")
    owner = sw("/a.sldasm", "Z", kind="assembly", components=[{"file": old["abs"]}])
    write(tmp_path, [old, owner, dict(owner, status="error"), sw("/q.sldprt", "X"),
                     dict(abs="/q.sldprt", status="error"), sw("/X blank.sldprt", '$PRP:"图号"')])
    result = review_numbers(tmp_path, ["X"], True)["results"][0]
    assert result["paths"] == 2 and result["declared_paths"] == 1
    assert not any(r["assembly_paths"] for r in result["models"])
    assert "missing_number" in result["flags"]


def test_cross_source_difference_not_hidden_by_limit(tmp_path):
    rows = [sw("/a", "x", bbox_mm=[1, 2, 3]), sw("/b", "x", bbox_mm=[1, 2, 4])]
    for r in rows:
        r["properties"]["材料"] = "A"
        r["readback_snapshot"] = dict(source_sha256="a"*64)
    write(tmp_path, rows)
    write(tmp_path, [dict(abs="/x.prt.1", source="creo", kind="part", read_level="saved_metadata",
                          status="ok", properties={"ARTICLE": "X", "MATERIAL": "B"})], "creo-metadata.jsonl")
    result = review_numbers(tmp_path, ["X"], limit=1)["results"][0]
    assert result["paths"] == 3 and len(result["models"]) == 1
    assert result["differences"] == ["material", "bbox_mm"]
    assert result["unique_known_hashes"] == result["unhashed_paths"] == 1


@pytest.mark.parametrize("numbers", [[], ["x", " X "], [""], ["-"]])
def test_invalid_numbers(tmp_path, numbers):
    with pytest.raises(ValueError):
        review_numbers(tmp_path, numbers)
