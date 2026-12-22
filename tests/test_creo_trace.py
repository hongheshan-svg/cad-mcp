import json

import anyio
import pytest

from cadmcp.gateway import server
from cadmcp.learn.creo_trace import trace_drawing
from cadmcp.learn.store import Learned


def row(path, kind="part", **kw):
    return dict({"abs": path, "kind": kind, "source": "creo", "status": "ok",
                 "read_level": "saved_metadata", "sha256": "a"*64}, **kw)


def ledger(root, *rows):
    path = root / "creo-metadata.jsonl"
    path.write_text("".join(json.dumps(r)+"\n" for r in rows), encoding="utf8")
    return path


def test_mcp_drawing_references_by_folder_and_kind(svc, tmp_path):
    svc.learned = Learned(tmp_path)
    svc.learned.corpus.mkdir(exist_ok=True)
    ledger(svc.learned.corpus,
           row("Z:/A/print.drw.8", "drawing", read_level="saved_references",
               drawing_models=["body.PRT", "BODY.ASM", "pin.prt"]),
           row(r"Z:\a\BODY.prt.4", properties={"MATERIAL": "X"}, issues=["unverified_custom_units"]),
           row("Z:/B/body.prt.1"), row("Z:/a/body.asm", "assembly"), row("Z:/B/pin.prt"))
    api = server.init(svc)

    async def run():
        return (await api.call_tool("cad_trace_creo_drawing", {"drawing": "PRINT.drw"})).structured_content

    result = anyio.run(run)
    assert result["ok"] and not any(result[k] for k in ("binding_verified", "geometry_verified", "production_release"))
    part, asm, missing = result["drawings"][0]["references"]
    assert part["other_directory_paths"] == 1 and part["candidate"]["properties"]["MATERIAL"] == "X"
    assert part["candidate"]["issues"] == ["unverified_custom_units"]
    assert asm["candidate"]["kind"] == "assembly"
    assert missing["other_directory_paths"] == 1 and missing["candidate"] is None


def test_unusable_iteration_and_failed_rescan(tmp_path):
    drawing = row("a/x.drw.1", "drawing", drawing_models=["a.prt", "b.prt", "c.prt"])
    path = ledger(tmp_path, drawing, row("a/a.prt.1"), row("a/a.prt.2"),
                  row("a/b.prt"), {"abs": "a/b.prt", "status": "error"}, row("a/c.prt", "assembly"),
                  row("a/x.drw.2", "drawing", drawing_models=["../x.prt"]))
    result = trace_drawing(path, "x.drw", limit=1)
    assert result["drawing_paths"] == 2 and len(result["drawings"]) == 1
    refs = result["drawings"][0]["references"]
    assert [r["status"] for r in refs] == ["ambiguous_iteration", "unusable_local", "unusable_local"]
    assert not any(r["candidate"] for r in refs)
    assert trace_drawing(path, "x.drw.2")["drawings"][0]["status"] == "unusable_drawing"
    assert trace_drawing(path, "x.drw.3")["drawings"] == []
    ledger(tmp_path, drawing, dict(drawing, status="unsupported"))
    assert trace_drawing(path, "x.drw")["drawings"][0]["references"] == []


@pytest.mark.parametrize("name", ["../a.drw", r"C:\x.drw", "x.prt", "x.drw.-1", "x.drw.1.2"])
def test_reject_paths_and_non_drawing_queries(tmp_path, name):
    with pytest.raises(ValueError):
        trace_drawing(tmp_path / "missing", name)
