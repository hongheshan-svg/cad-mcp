"""Cross-stage tests. Native COM measurements have separate component-level coverage."""
import copy
import hashlib
import json
from types import SimpleNamespace as Obj

import pytest

pytest.importorskip("OCP")

from cadmcp.adapters.solidworks import arc_mate_drawing, arc_mate_readback, arc_mate_review
from cadmcp.adapters.solidworks import memory, parallel, review_run
from cadmcp.changeset import _sha256
from cadmcp.gateway import cad_owner, server, turned_review
from cadmcp.learn.arc_mate import design_arc_mate
from cadmcp.learn.step_pair import _write_step
from test_arc_mate import request, source


@pytest.fixture(scope="module")
def prepared(source):
    q = request()
    report = design_arc_mate(q, lambda ref: source)
    return arc_mate_review.compile_review(q, report)


def test_review_replays_cut_and_draws_only_saved_part(prepared):
    arc = prepared
    files = arc.manifest["files"]
    arc.check(arc.stages, files)
    assert not arc.manifest["executed"] and not arc.manifest["production_release"]
    assert arc.manifest["difference"]["same_solid"]
    assert arc.manifest["spec_sha256"][:16] in files[0]
    first, second = arc.stages
    assert first[-2].op == "verify_port_body"
    assert next(o.args["exact_rim"] for o in first if o.op == "cosmetic_thread")
    assert sum(op.op == "sketch_circles" for op in first) == 2
    assert all(o.args["model"] == files[0] and o.args["from_saved_part"] for o in second if o.op == "model_view")
    assert len(arc.drawing["holes"]) == 3
    assert any("禁止投产" in line for line in second[-1].args["expected_notes"])
    assert len(second[-1].args["expected_hole_table"]["rows"]) == 3
    json.dumps(arc.manifest, allow_nan=False)


@pytest.mark.parametrize("tag,wrong", [("A1", "Φ11 通"), ("B1", "M8-6H 通")])
def test_located_hole_with_wrong_callout(prepared, tag, wrong):
    drawing = copy.deepcopy(prepared.drawing)
    row = next(row for row in drawing["table"]["rows"] if row[0] == tag)
    row[-1] = wrong
    with pytest.raises(ValueError, match="hole table"):
        arc_mate_review._check_table(prepared.part, drawing)


def test_equal_volume_wrong_hole_is_not_the_selected_trial(prepared, tmp_path):
    arc = copy.deepcopy(prepared)
    holes = next(op.args for op in arc.stages[0] if op.op == "sketch_circles" and op.args["sketch"] == "SK_Fasten")
    x, y, z = holes["points"][0]
    holes["points"][0] = (x+.5, y, z)
    with pytest.raises(ValueError, match="changed"):
        arc.check(arc.stages, arc.manifest["files"])
    data = _write_step(arc_mate_review._replay(arc.stages[0]))
    result = {}
    ex = Obj(export_copy=lambda path, fmt: path.write_bytes(data))
    with pytest.raises(ValueError, match="differs"):
        prepared.check_export(ex, tmp_path/"changed.step", result)
    d = result["step_readback"]["difference"]
    assert abs(d["volume_delta_mm3"]) < .00001 and not d["same_solid"]
    assert d["added"]["volume_mm3"] > 0 and d["removed"]["volume_mm3"] > 0


def test_changed_review_targets_rejected(prepared):
    arc = copy.deepcopy(prepared)
    arc.drawing["holes"]["B1"]["center_mm"][0] += .01
    with pytest.raises(ValueError, match="changed"):
        arc.check(arc.stages, arc.manifest["files"])
    arc = copy.deepcopy(prepared)
    arc.manifest["files"][1] = "../another.SLDDRW"
    with pytest.raises(ValueError, match="changed"):
        arc.check(arc.stages, arc.manifest["files"])


@pytest.mark.parametrize("fault", ["ok", "locked", "another_sw", "memory", "wrong_step", "wrong_source",
                                    "sheet_dirty", "reopened_dirty", "pdf_changed", "stale_part",
                                    "changed_drawing", "wrong_title", "wrong_view", "changed_after_unload"])
def test_staged_run(monkeypatch, prepared, tmp_path, fault):
    from cadmcp import pdf_delivery
    arc = copy.deepcopy(prepared)
    names = arc.manifest["files"]
    root = tmp_path.resolve()
    model, sheet, pdf = [root/n for n in names]
    host = dict(pid=17, started="today", revision="32")
    calls, resident, result = [], {}, {}
    doc = Obj(GetSaveFlag=lambda: False)
    drawing = Obj(GetSaveFlag=lambda: (fault == "sheet_dirty" and sheet.exists())
                  or (fault == "reopened_dirty" and pdf.exists()),
                  GetPathName=lambda: str(sheet) if sheet.exists() else "", IsOpenedReadOnly=lambda: True)
    ex = Obj(readback={}, drawing_title_metadata_cells=lambda: [{"native_value": "AI"}])
    sw = Obj(CommandInProgress=False, GetDocumentCount=lambda: len(resident))

    def run(ops, out, label):
        calls.append(ops[0].op)
        if label == "part":
            ex.saved_path, ex.model = model, doc
            model.write_bytes(b"part")
            resident[model] = doc
        elif ops[0].op == "new_drawing":
            resident[sheet] = ex.model = drawing
        elif ops[0].op == "save_as":
            ex.saved_path = sheet
            sheet.write_bytes(b"sheet")
        else:
            assert ops[0].op == "export"
            pdf.write_bytes(b"pdf")
            ex.readback["drawing_pdf_inspection"] = dict(
                sha256=_sha256(pdf), planned_note_check=dict(status="verified"))
            if fault == "changed_drawing":
                sheet.write_bytes(b"edited")
            if fault == "pdf_changed":
                pdf.write_bytes(b"other")
        return dict(status="ok")

    def reopen(adapter, executor, path, ops, guard, *, part):
        calls.append("reopen")
        return dict(part_sha256=_sha256(model), configuration="test", spec_sha256=arc.manifest["spec_sha256"],
                    source_sha256="bad" if fault == "wrong_source" else arc.manifest["source_sha256"])

    def export(path, fmt):
        assert fmt == "step" and not sheet.exists()
        calls.append("step")
        if fault == "stale_part":
            model.write_bytes(b"another")
        if fault == "wrong_step":
            from cadmcp.learn.slot_bridge import _box
            path.write_bytes(_write_step(_box(0, 1, 0, 1, 0, 1)))
        else:
            path.write_bytes(arc.reference)

    def verify(executor, recipe, path, config, *, baseline=None):
        assert path == model and config == "test"
        calls.append("after" if baseline else "before")
        if baseline:
            assert baseline == result["drawing_before_save"] and pdf.exists()
            if fault == "wrong_view":
                raise ValueError("view changed")
        return dict(part_sha256=_sha256(model))

    def title(path, cells, require_ai):
        assert path == pdf and require_ai
        if fault == "wrong_title":
            raise ValueError("missing designer")
        return cells

    def unload(paths):
        assert paths == [sheet, model]
        calls.append("unload")
        resident.clear()
        if fault == "changed_after_unload":
            sheet.write_bytes(b"other")

    def memory_gate(amount):
        assert amount == 4096
        if fault == "memory" and "step" in calls:
            raise ValueError("low memory")

    ex.run, ex.export_copy = run, export
    adapter = Obj(_executor=lambda: ex, sw=sw, _open_documents=lambda: resident,
                  project_connection_identity=lambda: host, project_host_identity=lambda: host,
                  unload_generated=unload)
    monkeypatch.setattr(review_run, "SolidWorksAdapter", lambda version, recovery_host: adapter)
    monkeypatch.setattr(review_run, "require_headroom", memory_gate)
    monkeypatch.setattr(review_run, "_desktop_lock_state", lambda pid: "locked" if fault == "locked" else "unlocked")
    monkeypatch.setattr(review_run, "cad_processes", lambda: {17: "sldworks.exe",
                        19: "sldworks.exe" if fault == "another_sw" else "parametric.exe"})
    monkeypatch.setattr(arc_mate_readback, "reopen", reopen)
    monkeypatch.setattr(arc_mate_readback, "check_current", lambda a, e, p, pr:
                        arc_mate_readback.check_digest(p, pr["part_sha256"]))
    monkeypatch.setattr(arc_mate_drawing, "verify", verify)
    monkeypatch.setattr(pdf_delivery, "verify_title_metadata_print", title)
    if fault == "ok":
        review_run.execute_stages(arc.stages, names, host, root, result, arc=arc)
        assert calls == ["new_document", "reopen", "step", "new_drawing", "before", "save_as",
                         "export", "after", "unload"]
        assert result["step_readback"]["difference"]["same_solid"]
        assert result["drawing_sha256"] == _sha256(sheet) and result["pdf_sha256"] == _sha256(pdf)
        assert set(result["saved"]) == {"pdf", "part", "drawing", "step"}
        json.dumps(result, allow_nan=False)
    else:
        with pytest.raises(ValueError):
            review_run.execute_stages(arc.stages, names, host, root, result, arc=arc)
        assert ("unload" in calls) == (fault == "changed_after_unload")
        if fault in {"locked", "another_sw"}:
            assert not calls
        elif fault in {"memory", "wrong_source", "wrong_step", "stale_part"}:
            assert "new_drawing" not in calls
        elif fault == "sheet_dirty":
            assert "export" not in calls


def test_gateway_no_com_before_unlock_and_dry_run(source, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_svc", None)
    file = tmp_path/"test.step"
    file.write_bytes(source)
    q = request(source=dict(file=str(file.resolve()), sha256=hashlib.sha256(source).hexdigest()))
    req = tmp_path/"request.json"
    req.write_text(q.model_dump_json(), "utf8")
    monkeypatch.setattr(turned_review, "require", lambda: None)
    monkeypatch.setattr(memory, "cad_processes", lambda: {22: "sldworks.exe"})
    monkeypatch.setattr(parallel, "_desktop_lock_state", lambda pid: "locked")
    monkeypatch.setattr(parallel, "probe_existing", lambda version: pytest.fail("no COM on locked desktop"))
    calls = []
    monkeypatch.setattr(cad_owner, "held_here", lambda: False)
    monkeypatch.setattr(cad_owner, "acquire", lambda mode: calls.append("lock") is None)
    monkeypatch.setattr(cad_owner, "release", lambda: calls.append("release"))
    dry = turned_review.run_review(req, tmp_path, "arc-mate", False)
    assert dry["ok"] and dry["stage"] == "offline_planned" and not dry["executed"] and not calls
    r = server.cad_design_arc_mate(q, solidworks_plan=True)
    assert r["solidworks"]["spec_sha256"] == dry["plan"]["spec_sha256"]
    locked = turned_review.run_review(req, tmp_path, "arc-mate", True)
    assert not locked["ok"] and not locked["executed"] and locked["stage"] == "existing_desktop"
    assert calls == ["lock", "release"] and not list(tmp_path.glob("SWReview_*"))
    req.write_text(json.dumps(dict(q.model_dump(mode="json"), operations=[])), encoding="utf-8")
    assert not turned_review.run_review(req, tmp_path, "arc-mate", False)["ok"]
