import hashlib
from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.solidworks import review_run as run


@pytest.mark.parametrize("fault", ["none", "part", "drawing", "memory", "dirty", "pdf", "changed", "existing",
                                  "locked_after_part", "unknown_after_drawing"])
def test_isolated_review_stages(tmp_path, monkeypatch, fault):
    names = ["probe.SLDPRT", "probe_Review.SLDDRW", "probe_Review.pdf"]
    part, sheet, pdf = [tmp_path / name for name in names]
    identity = dict(pid=42, started="old", revision="32.5")
    calls, unloaded, memory = [], [], []
    resident = {}
    host = Obj(CommandInProgress=False, GetDocumentCount=lambda: len(resident))
    ex = Obj(readback={})

    def execute(ops, folder, label):
        assert folder == tmp_path and ops == [label]
        calls.append(label)
        if label == fault:
            return dict(status="errors")
        ex.saved_path = path = part if label == "part" else sheet
        path.write_bytes(b"saved")
        ex.model = resident[path] = Obj(GetSaveFlag=lambda: fault == "dirty" and sheet.exists() and path == part)
        if label == "drawing":
            pdf.write_bytes(b"modified" if fault == "pdf" else b"pdf")
            ex.readback["drawing_pdf_inspection"] = dict(sha256=hashlib.sha256(b"pdf").hexdigest(),
                                                         planned_note_check=dict(status="verified"))
        return dict(status="ok")

    ex.run = execute

    def connect(version, recovery_host):
        assert recovery_host == identity and version == "2024"
        return Obj(sw=host, _executor=lambda: ex, _open_documents=lambda: resident,
                   project_host_identity=lambda: identity, unload_generated=unloaded.extend,
                   project_connection_identity=lambda: {} if fault == "changed" else identity)

    def headroom(amount):
        memory.append(amount)
        if fault == "memory" and calls:
            raise ValueError("low memory")

    monkeypatch.setattr(run, "SolidWorksAdapter", connect)
    def lock_state(pid):
        assert pid == identity["pid"]
        if fault == "locked_after_part" and part.exists():
            return "locked"
        if fault == "unknown_after_drawing" and sheet.exists():
            return "unknown"
        return "unlocked"

    monkeypatch.setattr(run, "_desktop_lock_state", lock_state)
    monkeypatch.setattr(run, "require_headroom", headroom)
    if fault == "existing":
        sheet.write_bytes(b"prior")
    result = {}
    args = ([["part"], ["drawing"]], names, identity, tmp_path, result)
    if fault == "none":
        run.execute_stages(*args)
        assert unloaded == [sheet, part]
        assert len(result["saved"]) == 3 and result["note_check"]["status"] == "verified"
    else:
        with pytest.raises(ValueError):
            run.execute_stages(*args)
        assert not unloaded
    if fault == "existing":
        assert not calls and sheet.read_bytes() == b"prior"
    elif fault in ("part", "memory", "changed", "locked_after_part"):
        assert calls == ["part"] and not sheet.exists()
    else:
        assert calls == ["part", "drawing"]
    if fault not in ("existing", "part"):
        assert result["saved"]["part"] == str(part) and part.read_bytes() == b"saved"


def test_cli_rejects_external_operations(tmp_path, monkeypatch):
    from cadmcp.gateway import server, turned_review

    monkeypatch.setattr(server, "_svc", None)
    monkeypatch.setattr(turned_review.cad_owner, "acquire", lambda mode: pytest.fail("unexpected CAD lock"))
    req = tmp_path / "request.json"
    req.write_text('{"drawing":{"part_no":"A","title":"review"},"operations":[{"op":"save_as"}]}', encoding="utf-8")
    result = turned_review.run_review(req, tmp_path, "body", True)
    assert not result["ok"] and not result["executed"] and result["stage"] == "compile"
    assert not list(tmp_path.glob("SWReview_*"))


@pytest.mark.parametrize("mode", ["dry", "owner", "missing", "busy", "documents", "locked", "unknown",
                                  "no_lock_state", "idle", "changed_pdf"])
def test_cli_existing_only_gate(tmp_path, monkeypatch, mode):
    from cadmcp.gateway import server, turned_review
    from cadmcp.adapters.solidworks import parallel

    calls = []
    monkeypatch.setattr(server, "_svc", None)
    monkeypatch.setattr(server, "cad_extract_shaft_envelope", lambda **kw: dict(ok=True, solidworks={}))
    monkeypatch.setattr(run, "compile_stages", lambda plan: ([[], []], ["part", "drawing", "review.pdf"]))
    owner = turned_review.cad_owner
    monkeypatch.setattr(owner, "held_here", lambda: False)
    monkeypatch.setattr(owner, "acquire", lambda mode_: calls.append("lock") is None and mode != "owner")
    monkeypatch.setattr(owner, "release", lambda: calls.append("release"))
    identity = dict(pid=42, revision="32.5", started="old")

    def probe(version):
        calls.append("probe")
        info = dict(identity, ok=mode != "missing", command_in_progress=mode == "busy",
                    documents=int(mode == "documents"))
        if mode != "no_lock_state":
            info["desktop_lock"] = mode if mode in ("locked", "unknown") else "unlocked"
        return info

    def execute(stages, names, host, folder, result):
        assert host == identity and folder.is_dir() and folder.parent == tmp_path
        calls.append("execute")
        from contextlib import closing
        import pypdfium2 as pdfium
        from cadmcp.changeset import _sha256

        pdf = folder / names[2]
        with closing(pdfium.PdfDocument.new()) as doc:
            doc.new_page(400, 200).close()
            doc.save(pdf)
        result["pdf_sha256"] = _sha256(pdf) if mode == "idle" else "0"*64

    monkeypatch.setattr(parallel, "probe_existing", probe)
    monkeypatch.setattr(run, "execute_stages", execute)
    req = tmp_path / "request.json"
    req.write_text('{"drawing":{"part_no":"A","title":"review"}}', encoding="utf-8")
    result = turned_review.run_review(req, tmp_path, "body", mode != "dry")
    assert result["executed"] == (mode in ("idle", "changed_pdf"))
    assert result["ok"] == (mode in ("idle", "dry"))
    assert not result["production_release"]
    if mode == "idle":
        from cadmcp.changeset import _sha256
        page, = result["sheet_previews"]
        assert page["pdf_sha256"] == result["pdf_sha256"]
        assert page["sha256"] == _sha256(tmp_path / result["output"] / page["file"])
    elif mode == "changed_pdf":
        assert result["stage"] == "preview" and "sheet_previews" not in result
        assert calls == ["lock", "probe", "execute", "release"]
        return
    assert calls == ({"dry": [], "owner": ["lock"], "idle": ["lock", "probe", "execute", "release"]}
                     .get(mode, ["lock", "probe", "release"]))
