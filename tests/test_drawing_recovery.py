import json
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from cadmcp.detailing import plan_part_drawing
from cadmcp.drawing_set import ReviewedSheet
from cadmcp.errors import CadError
from cadmcp.gateway import drawing_pool, drawing_recovery, server
from cadmcp.gateway.service import _write_spec
from cadmcp.general_tolerances import review
from cadmcp.ir import DrawingSpec
from test_part_recovery import sample


def sheet(drawing, part, pdf, **updates):
    hashes = {str(f): _sha256(f) for f in (drawing, part)}
    common = dict(status="verified", native_sha256=hashes, external_native_sha256={})
    fields = dict(PartNo="P1", Description="试件", Revision="T1", DrawnBy="AI", DesignedBy="AI")
    cells = [dict(sheet="A", page=1, name=k, property=k, link=k, bounds_mm=[0, 1, 2, 3],
                  native_value=v, text=v) for k, v in fields.items()]
    native = dict(**common, file=str(drawing), name=drawing.stem, ok=True, dangling=0, dangling_annotations=[],
                  title_metadata_cells=cells)
    native.update(updates)
    printed = dict(**common, drawing_file=str(drawing), file=pdf.name, sha256=_sha256(pdf), page_count=1,
                   loaded_native_references={str(drawing): [str(part)]},
                   title_metadata_print_checks=[dict(**c, printed=c["text"], status="verified") for c in cells])
    return dict(name=drawing.stem, file=str(drawing), basis="registered_plan", native=native, pdf=printed)


@pytest.fixture
def recovery(svc, monkeypatch):
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    svc.change_begin("A")
    session = svc._session()
    adapter = svc._target().adapter
    monkeypatch.setattr(adapter, "tracks_native_specs", True)
    monkeypatch.setitem(adapter.ext, "part", ".SLDPRT")
    svc.build(sample())
    part = svc._models()["Fixture"].file
    spec = DrawingSpec(name="Detail", model="Fixture", sheet="A3", title_block={"revision": "T1"}).for_ai()
    previous = "c-20260101-010101-abcd"
    work = session.root.parent / previous / "work"
    out = work.parent / "out" / "review-01"
    work.mkdir(parents=True)
    out.mkdir(parents=True)
    original = work / part.name
    original.write_bytes(part.read_bytes())
    _write_spec(original.with_suffix(".spec.json"), sample())
    old = work / "Detail.SLDDRW"
    old.write_bytes(b"previous")
    _write_spec(old.with_suffix(".spec.json"), spec)
    pdf = out / "001.pdf"
    pdf.write_bytes(b"printed")
    report = dict(change_id=previous, project=session.project, target=session.target_id,
                  pending_native_drawings=[], drawings=[sheet(old, original, pdf)])
    path = out / "review.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    record = ReviewedSheet(file=str(path), sha256=_sha256(path), drawing="Detail")
    drawing = session.work / old.name
    calls = []

    def retarget(dest, names, *, by_path):
        assert dest == drawing and dest.read_bytes() == b"previous"
        assert names == {} and by_path == {original: part}
        calls.append(dest)
        dest.write_bytes(b"rebound")
        return 1

    def reprint(*args, destination, review_content):
        assert review_content
        destination.write_bytes(b"printed")
        return str(destination), sheet(drawing, part, destination)["pdf"]

    monkeypatch.setattr(adapter, "retarget", retarget, raising=False)
    monkeypatch.setattr(svc, "_registered_drawing_inputs", lambda *a: None)
    monkeypatch.setattr(svc, "_verify_working_drawing_lengths", lambda *a, **kw: sheet(drawing, part, pdf)["native"])
    monkeypatch.setattr(svc, "_verify_project_drawing_pdf", reprint)
    monkeypatch.setattr(drawing_recovery, "compare_drawing_pdf", lambda a, b, **kw: dict(rendered_pages_match=True))
    monkeypatch.setattr(server, "_svc", svc)
    return SimpleNamespace(svc=svc, old=old, part=part, original=original, drawing=drawing, spec=spec, calls=calls,
                           path=path, pdf=pdf, report=report, record=record)


def test_registered_rebound_copy_closes_part_gap(recovery):
    r = recovery
    assert not r.svc.validate()["gates"]["every_part_has_drawing"]
    result = server.cad_restore_part_drawing(r.record, r.spec)
    assert result["ok"], result
    assert result["restored_from"]["references_replaced"] == 1
    assert r.calls == [r.drawing] and not r.old.samefile(r.drawing)
    assert r.old.read_bytes() == b"previous" and r.drawing.read_bytes() == b"rebound"
    assert r.svc.validate()["gates"]["every_part_has_drawing"]
    with pytest.raises(CadError, match="already in use"):
        drawing_recovery.restore_part_drawing(r.svc, r.record, r.spec)
    assert len(r.calls) == 1


@pytest.mark.parametrize("explicit_source", [False, True])
def test_recovery_distinguishes_explicit_default_views_before_rebinding(recovery, explicit_source):
    r = recovery
    auto = r.spec
    explicit = auto.model_copy(update={"views": auto.views})
    model = r.svc._models()[auto.model].resolved
    assert auto == explicit
    assert "left" not in [view.type for view in plan_part_drawing(auto, model).views]
    assert "left" in [view.type for view in plan_part_drawing(explicit, model).views]
    previous, requested = (explicit, auto) if explicit_source else (auto, explicit)
    _write_spec(r.old.with_suffix(".spec.json"), previous)
    result = server.cad_restore_part_drawing(r.record, requested)
    assert not result["ok"] and "spec changed" in result["error"]["message"]
    assert not r.calls and not r.drawing.exists() and "Detail" not in r.svc._models()
    restored = server.cad_restore_part_drawing(r.record, previous)
    assert restored["ok"] and ("left" in restored["views"]) == explicit_source


@pytest.mark.parametrize("field", ["general_tolerance", "general_geometric_tolerance"])
def test_recovery_cannot_override_tolerance_reference_with_defaults(recovery, field):
    r = recovery
    source = DrawingSpec.model_validate({
        **r.spec.model_dump(exclude_unset=True),
        "tolerance_reference": {"file": "reference.pdf", "notes": ["GB/T 1804-f", "GB/T 1184-H"]},
    })
    requested = source.model_copy(update={field: getattr(source, field)})
    assert source == requested
    assert [row["selected"] for row in review(source)] != [row["selected"] for row in review(requested)]
    _write_spec(r.old.with_suffix(".spec.json"), source)
    result = server.cad_restore_part_drawing(r.record, requested)
    assert not result["ok"] and "spec changed" in result["error"]["message"]
    assert not r.calls and not r.drawing.exists()


@pytest.mark.parametrize("change_source", [False, True])
def test_view_choice_change_during_reprint_discards_rebound_copy(recovery, monkeypatch, change_source):
    r = recovery

    def replay(*args, **kwargs):
        path = (r.old if change_source else r.drawing).with_suffix(".spec.json")
        _write_spec(path, r.spec.model_copy(update={"views": r.spec.views}))
        return dict(rendered_pages_match=True)

    monkeypatch.setattr(drawing_recovery, "compare_drawing_pdf", replay)
    with pytest.raises(CadError, match="drawing spec changed"):
        drawing_recovery.restore_part_drawing(r.svc, r.record, r.spec)
    assert r.calls == [r.drawing] and "Detail" not in r.svc._models()
    assert not r.drawing.exists() and not r.drawing.with_suffix(".spec.json").exists()
    assert r.old.read_bytes() == b"previous" and r.part.read_bytes() == r.original.read_bytes()


@pytest.mark.parametrize("fault", ["drawing", "pdf", "spec", "part", "title", "project", "pending", "sha",
                                   "frame", "quantity", "pressure", "collision", "dangling", "replay", "late_edit",
                                   "late_report", "note_issue", "current_spec", "late_source_spec"])
def test_reject_stale_and_rollback(recovery, fault, monkeypatch):
    r = recovery
    spec = r.spec
    if fault in ("drawing", "pdf", "spec", "part"):
        {"drawing": r.old, "pdf": r.pdf, "spec": r.original.with_suffix(".spec.json"),
         "part": r.original}[fault].write_bytes(b"changed")
    elif fault == "sha":
        r.record.sha256 = "a"*64
    elif fault == "current_spec":
        r.part.with_suffix(".spec.json").write_bytes(b"changed")
    elif fault == "frame":
        spec = spec.model_copy(update={"part_left_reserve_mm": 32})
    elif fault == "quantity":
        spec = spec.model_copy(update={"title_block": dict(spec.title_block, Quantity="2")})
    elif fault == "pressure":
        monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=1000))
        r.svc.drawing_pool.config.memory_wait_s = 0
    elif fault == "collision":
        r.drawing.write_bytes(b"user")
    elif fault == "dangling":
        monkeypatch.setattr(r.svc, "_verify_working_drawing_lengths",
                            lambda *a, **kw: sheet(r.drawing, r.part, r.pdf, dangling=1)["native"])
    elif fault in ("replay", "late_edit", "late_report", "late_source_spec"):
        def replay(*args, **kwargs):
            if fault == "late_source_spec":
                r.old.with_suffix(".spec.json").write_bytes(b"changed")
                return {}
            if fault == "late_report":
                r.path.write_bytes(b"changed")
                return {}
            if fault == "late_edit":
                r.part.write_bytes(b"changed")
                return {}
            raise ValueError("different print")
        monkeypatch.setattr(drawing_recovery, "compare_drawing_pdf", replay)
    else:
        if fault == "project":
            r.report["project"] = "B"
        elif fault == "pending":
            r.report["pending_native_drawings"].append(str(r.old))
        elif fault == "title":
            r.report["drawings"][0]["pdf"]["title_metadata_print_checks"][0]["printed"] = "P2"
        elif fault == "note_issue":
            r.report["drawings"][0]["pdf"]["technical_note_print_checks"] = [dict(status="failed")]
        r.path.write_text(json.dumps(r.report), encoding="utf-8")
        r.record.sha256 = _sha256(r.path)
    with pytest.raises(CadError):
        drawing_recovery.restore_part_drawing(r.svc, r.record, spec)
    assert bool(r.calls) == (fault in ("dangling", "replay", "late_edit", "late_report", "late_source_spec"))
    assert "Detail" not in r.svc._models() and not r.drawing.with_suffix(".spec.json").exists()
    if fault == "collision":
        assert r.drawing.read_bytes() == b"user"
    else:
        assert not r.drawing.exists()
