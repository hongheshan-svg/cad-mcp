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
