"""Offline proof fixtures with actual compiled coupon operations, never a CAD session."""
from contextlib import nullcontext
from threading import RLock
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.changeset import _sha256
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.gateway import link_gauge as gate
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.gateway.service import CadService
from cadmcp.gateway.sw_preflight import preflight
from cadmcp.ir.resolve import resolve_part
from test_link_gauge import _job


@pytest.fixture
def trial(svc, tmp_path, monkeypatch):
    job = _job()
    item = DrawingJob(part=job["part"], drawing=job["drawing"])
    q = dict(steps=job["steps"], plan_sha256="d"*64, preflight=preflight(svc, [item], None, None, 25.))
    models = {}

    def record(spec, resolved, ext):
        path = tmp_path / (spec.name + ext)
        path.write_bytes(spec.name.encode())
        m = models[spec.name] = NS(file=path, resolved=resolved, spec=spec, spec_basis_sha256=_sha256(path),
                                  edited_outside_spec=False, needs_rebuild=False, extra={})
        return m

    part = record(item.part, resolve_part(item.part), ".SLDPRT")
    part.measured = dict(source="cad", bbox_bounds_mm=[-35, 35, -10, 10, 0, 14],
                         saved_part_sha256=part.spec_basis_sha256)
    # Exercise a real template reserve different from the 25 mm preflight.
    plan = plan_part_drawing(item.drawing, part.resolved, frame_left_mm=5.)
    plan.name = item.drawing.name
    drawing = record(item.drawing, plan, ".SLDDRW")
    ops = compile_model_drawing(plan, part.file, part.resolved, {}, "cut")
    top, = [op.args for op in ops if op.op == "model_view" and op.args["view"] == "top"]
    cut, = [op.args for op in ops if op.op == "section_cut"]
    export = ops[-1].args
    rows = [list(r) for r in export["expected_hole_table"]["rows"]]
    drawing.extra["rendered"] = dict(sections=["A"], hole_table_rows=rows)
    labels = ["A1", "A2", "X0 Y0"]
    tags = dict(verified=3, failures={}, bounds_mm={label: [1, 2, 3, 4] for label in labels},
                placement_review=dict(status="no_hit"))
    printed = dict(status="verified", verified=2, failed_tags=[], view_tags=tags)
    saved = dict(view="Top", rows=2, verified_labels=labels, saved_owners=dict(zip(labels, ["Top", "Top", "S"])))
    cells = [dict(property=k, native_value=v, link=f'$PRP:"{k}"', printed=v, text=v, status="verified", page=1)
             for k, v in (("PartNo", part.spec.part_no), ("DesignedBy", "AI"))]
    inspection = dict(saved_hole_table=saved, hole_table_print=printed, title_metadata_print_checks=cells,
                      planned_note_check=dict(status="verified", page=1, lines=len(export["expected_notes"])))
    source = NS(GetPathName=lambda: str(part.file), GetCustomInfoValue=lambda *_: part.spec.part_no,
                GetSaveFlag=lambda: False)
    parent = NS(Name="Top", Type=4, ReferencedDocument=source, ReferencedConfiguration="A", Angle=0.,
                GetOrientationName=lambda: top["sw_view"],
                ModelToViewTransform=(*(c/1000 for c in top["center"]), top["scale"]))
    iso = NS(Name="Iso", Type=4, ReferencedDocument=source, ReferencedConfiguration="A")
    raw = [v/1000 for p in cut["points"] for v in (*p, 0)]
    child = NS(Name="Section", Type=2, ReferencedDocument=None, ReferencedConfiguration="", GetBaseView=lambda: parent)
    section = NS(GetView=lambda: parent, GetSectionView=lambda: child, GetLabel=lambda: "A",
                 GetPartialSection=lambda: False, GetDisplayOnlySurfaceCut=lambda: False,
                 GetLineInfo=lambda: raw, GetReversedCutDirection=lambda: True)
    child.GetSection = lambda: section
    doc = NS(GetViews=lambda: [[NS(Name="S"), parent, iso, child]], GetCustomInfoValue=source.GetCustomInfoValue,
             IsOpenedReadOnly=lambda: True, GetSaveFlag=lambda: False)

    def point(p):
        return NS(MultiplyTransform=lambda t: NS(ArrayData=[t[0]+p[0]*t[2], t[1]+p[1]*t[2], 0]))

    ex = NS(model=doc, _qi=lambda value, _: value, math=NS(CreatePoint=point))
    adapter = NS(ext=dict(part=".SLDPRT", drawing=".SLDDRW"), saved_reference_paths=lambda *_: {part.file},
                 _drawing_ops=lambda p, path, model: compile_model_drawing(p, path, model, {}, "cut"),
                 project_part_review=lambda *_: nullcontext(NS(checked=lambda *_: ex)))
    session = NS(id="Trial", target_id="SW", committed=False, work=tmp_path)
    target = NS(adapter=adapter, lock=RLock())
    calls = []
    service = NS(_session=lambda: session, _target=lambda _: target, models={session.id: models},
                 _name_of=CadService._name_of,
                 drawing_pool=NS(require_document_headroom=lambda *a, **kw: calls.append("memory")))
    state = NS(host=1, changed=False)
    monkeypatch.setattr(gate.sw_trial_pair, "_host", lambda ad, pid: (pid, state.host))

    def prepare():
        calls.append("prepare")
        return q

    def verify():
        calls.append("verify")
        return not (state.changed and "drawing" in calls)

    def execute(s, request, *, expected_pid, verify_step, verify_sources):
        assert s is service and not request.dry_run and expected_pid == 731
        adapter._saved_part_guard()
        records = []
        for step, result in zip(request.steps, [dict(file=part.file, measured=part.measured),
                                               dict(drawing_pdf_inspection=inspection, drawing_pdf="test.pdf")],
                                strict=True):
            calls.append(step.spec.kind)
            records.append({})
            verify_step(step.spec, result, records[-1])
        verify_sources()
        return dict(ok=True, rehearse=request.rehearse, steps=records)

    monkeypatch.setattr(gate.sw_trial_pair, "build_checked", execute)
    return NS(run=lambda: gate.build(service, session.id, 731, True, prepare, verify), queue=q, part=part,
              drawing=drawing, adapter=adapter, state=state, raw=raw, calls=calls, rows=rows, saved=saved,
              printed=printed, signatures=cells, inspection=inspection, iso=iso, doc=doc)


def test_reopened_coupon_and_its_limits(trial):
    result = trial.run()
    proof = result["gauge_review"]
    assert result["ok"] and result["rehearse"] and result["gauge_only"] and not result["production_release"]
    assert proof["saved_section_line"]["label"] == "A" and proof["hole_table_rows"][1][1:3] == ["60", "10"]
    assert proof["pending"] == ["individual_bore_faces", "section_pdf_contours_and_hatching"]
    assert trial.calls == ["prepare", "verify", "memory", "part", "drawing", "verify"]
    assert not hasattr(trial.adapter, "_saved_part_guard")


@pytest.mark.parametrize("fault", ["third", "no_expect", "section", "host"])
def test_wrong_coupon_or_host_rejected_before_build(trial, monkeypatch, fault):
    if fault == "third":
        trial.queue["steps"].append(trial.queue["steps"][0])
    elif fault == "no_expect":
        trial.queue["steps"][0].pop("expect")
    elif fault == "section":
        trial.queue["preflight"]["documents"][1]["section_scope"]["cuts"].clear()
    else:
        hosts = iter([1, 2])
        monkeypatch.setattr(gate.sw_trial_pair, "_host", lambda *_: next(hosts))
    with pytest.raises(CadError):
        trial.run()
    assert "part" not in trial.calls


@pytest.mark.parametrize("fault", ["source", "file", "shift", "row", "tag", "owner", "pdf", "notes", "view",
                                   "axis", "signature", "pair", "writable", "dirty"])
def test_unconfirmed_saved_or_printed_evidence_blocks_coupon(trial, fault):
    if fault == "source":
        trial.state.changed = True
    elif fault == "file":
        trial.part.file.write_bytes(b"other")
    elif fault == "shift":
        trial.part.measured["bbox_bounds_mm"][:2] = [-34, 36]
    elif fault == "row":
        trial.rows[1][1] = "61"
    elif fault == "tag":
        trial.printed["view_tags"]["bounds_mm"].pop("X0 Y0")
    elif fault == "owner":
        trial.saved["saved_owners"]["A2"] = "Iso"
    elif fault == "pdf":
        trial.printed["status"] = "unmeasured"
    elif fault == "notes":
        trial.inspection.pop("planned_note_check")
    elif fault == "view":
        trial.iso.ReferencedDocument = None
    elif fault == "axis":
        trial.raw[1] += .0002
        trial.raw[4] += .0002
    elif fault == "signature":
        trial.signatures[1]["printed"] = "?"
    elif fault == "writable":
        trial.doc.IsOpenedReadOnly = lambda: False
    elif fault == "dirty":
        trial.iso.ReferencedDocument.GetSaveFlag = lambda: True
    else:
        trial.adapter.saved_reference_paths = lambda *_: set()
    with pytest.raises((CadError, OpFailed)):
        trial.run()
    assert not hasattr(trial.adapter, "_saved_part_guard")


def test_legacy_drawn_by_and_tag_overlap_remain_pending(trial, monkeypatch):
    trial.signatures[1].update(property="DrawnBy", link='$PRP:"DrawnBy"')
    monkeypatch.setattr(gate, "printed_design_label", lambda *_: None)
    trial.printed["view_tags"]["placement_review"]["status"] = "review"
    assert {"design_box_caption", "hole_tag_clearance"} <= set(trial.run()["gauge_review"]["pending"])
