import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.gateway.checked_build import BuildExpectation, CheckedBuild, build_checked, evaluate
from cadmcp.gateway.server import init
from cadmcp.ir import PartSpec
from cylinder_station import BASE_PLATE


def steps():
    part = dict(BASE_PLATE, kind="part", name="Base")
    assembly = dict(kind="assembly", name="Stage", title="Stage", part_no="ST-01",
                    components=[dict(id="plate", source="part:Base", place=dict(offset=[0, 0, 0]))])
    return [dict(spec=s) for s in (part, assembly, dict(kind="drawing", model="Base"),
                                   dict(kind="drawing", model="Stage"))]


def begin(svc):
    return svc.change_begin("Checked")["change_id"]


def test_example_preflight_and_native_measurement_gate(svc, monkeypatch):
    raw = json.loads((Path(__file__).resolve().parents[1]/"examples"/"checked_build.json").read_bytes())
    raw["request"]["change_id"] = begin(svc)
    request = CheckedBuild(**raw["request"])
    assert build_checked(svc, request)["steps"][0]["estimate"]["bbox_mm"] == [80, 40, 8]
    adapter = svc._target().adapter
    original = adapter.build_part

    def measured(*args):
        result = original(*args)
        result.measured.update(source="cad", volume_mm3=25600)
        return result

    monkeypatch.setattr(adapter, "build_part", measured)
    request.dry_run = False
    with pytest.raises(CadError) as error:
        build_checked(svc, request)
    d = error.value.details
    assert d["completed"][0]["expectation"]["ok"] and d["rolled_back"]
    assert d["failed"]["expectation"]["mismatch"] == ["pdf_pages"]


def test_mcp_plans_before_writing_and_checks_names(svc):
    api = init(svc)
    session = begin(svc)
    request = dict(change_id=session, steps=steps())

    async def run():
        return (await api.call_tool("cad_build_checked", dict(request=request))).structured_content

    s = svc._session()
    checkpoints = s.checkpoints.copy()
    before = list(s.work.iterdir())
    planned = asyncio.run(run())
    assert planned["ok"] and planned["dry_run"]
    assert s.checkpoints == checkpoints and not svc._models() and before == list(s.work.iterdir())
    assert planned["steps"][-1]["depends_on"] == ["Stage"]
    assert planned["steps"][0]["estimate"]["bbox_mm"] == [300, 200, 15]
    request["dry_run"] = False
    result = asyncio.run(run())
    assert result["ok"] and not result["production_release"]
    assert result["steps"][0]["readback"]["source"] == "estimate"
    assert len(result["artifacts"]) == len(svc._models()) == 4
    assert all(hashlib.sha256(Path(v["file"]).read_bytes()).hexdigest() == v["sha256"]
               for v in result["artifacts"].values())
    assert svc._models()["Base_DRW"].spec.title_block["designer"] == "AI"
    assert not asyncio.run(run())["ok"]
    assert len(s.checkpoints) == len(checkpoints)+1


def test_batch_workflow_uses_spec_dependencies(svc):
    from cadmcp.design_workflow import parse_specs, plan_workflow

    specs = parse_specs([s["spec"] for s in reversed(steps())])
    plan = plan_workflow(specs, svc.library, activities=["batch"])
    assert "cad_build_checked" in plan["activities"]["suggested_tools"]
    names = [row["name"] for row in plan["objects"]]
    assert names.index("Base") < names.index("Stage") < names.index("Stage_DRW")


def test_estimate_is_not_a_measurement_and_failure_reverts_only_batch(svc, monkeypatch):
    session = begin(svc)
    old = svc.build(PartSpec(**BASE_PLATE))
    saved = Path(old["file"]).read_bytes()
    adapter = svc._target().adapter
    monkeypatch.setattr(adapter, "close_all", lambda: pytest.fail("unrelated documents must stay open"))
    req = steps()
    req[1]["expect"] = dict(bbox_mm=[300, 200, 15], bbox_tol_mm=1)
    with pytest.raises(CadError) as error:
        build_checked(svc, CheckedBuild(change_id=session, steps=req, dry_run=False))
    d = error.value.details
    assert d["rolled_back"] and d["failed"]["step"] == 2 and len(d["completed"]) == 1
    assert d["failed"]["expectation"]["source"] == "estimate"
    assert d["failed"]["expectation"]["mismatch"] == ["bbox_mm"]
    assert list(svc._models()) == [old["name"]] and saved == Path(old["file"]).read_bytes()
    assert not (svc._session().work / "Base.mprt").exists()


def test_partial_native_exception_and_restore_failure_are_distinct(svc, monkeypatch):
    change = begin(svc)
    adapter = svc._target().adapter
    original = adapter.build_part

    def fail(*args):
        original(*args)
        raise RuntimeError("interrupted after writing")

    monkeypatch.setattr(adapter, "build_part", fail)
    req = CheckedBuild(change_id=change, steps=steps(), dry_run=False)
    with pytest.raises(CadError, match="interrupted") as err:
        build_checked(svc, req)
    assert err.value.details["rolled_back"] and not list(svc._session().work.iterdir())

    def locked(*args):
        raise OSError("file busy")

    monkeypatch.setattr(adapter, "unload_for_rollback", locked)
    with pytest.raises(CadError, match="restoration failed") as err:
        build_checked(svc, req)
    assert not err.value.details["rolled_back"] and err.value.details["rollback_error"] == "file busy"


def test_bad_order_late_error_stale_change_and_alias_prevent_any_write(svc):
    change = begin(svc)
    s = svc._session()
    initial = len(s.checkpoints)
    for key, seq in [(change, steps()[::-1]), ("old", steps()),
                     (change, steps()+[dict(spec=dict(BASE_PLATE, kind="part", name="base"))])]:
        with pytest.raises(CadError):
            build_checked(svc, CheckedBuild(change_id=key, steps=seq, dry_run=False))
    assert initial == len(s.checkpoints) and not svc._models()
    with pytest.raises(ValidationError):
        CheckedBuild(change_id=change, steps=[dict(spec=dict(kind="part", name="missing"))])
    with pytest.raises(ValidationError):
        CheckedBuild(change_id=change, steps=[dict(steps()[0], expect=dict(pdf_pages=1))])


def test_measurement_tolerances_and_missing_or_invalid_readbacks():
    expected = BuildExpectation(volume_mm3=10, volume_tol_mm3=.5, bbox_mm=(1, 2, 3), mass_kg=1)
    raw = dict(source="cad", volume_mm3=10.5, mass_kg=1, bbox_mm=[1, 2, 3])
    assert evaluate(expected, dict(measured=raw))["ok"]
    raw.update(volume_mm3=10.51, mass_kg=float("nan"), bbox_mm=[1, 3, 2])
    result = evaluate(expected, dict(measured=raw))
    assert result["mismatch"] == ["volume_mm3", "mass_kg", "bbox_mm"]
    assert result["delta"]["bbox_mm"] == [0, 1, -1]
    json.dumps(result, allow_nan=False)


def test_pdf_expectation_checks_snapshot_and_all_digests(tmp_path):
    native, pdf, png = [tmp_path / n for n in ("test.slddrw", "test.pdf", "test.png")]
    for path in (native, pdf, png):
        path.write_bytes(path.name.encode())

    def digest(p):
        return hashlib.sha256(p.read_bytes()).hexdigest()

    page = dict(name="Test", page=1, pdf=pdf, pdf_sha256=digest(pdf), file=png, sha256=digest(png))
    result = dict(name="Test", file=native, measured={},
                  build_preview=dict(status="build_snapshot", native_sha256=digest(native), pages=[page]))
    expect = BuildExpectation(pdf_pages=1)
    assert evaluate(expect, result)["ok"]
    png.write_bytes(b"other")
    assert not evaluate(expect, result)["ok"]


@pytest.mark.parametrize("expected,rehearse", [(1, False), (2, False), (1, True), (2, True)])
def test_batch_preview_only_published_after_final_check(svc, monkeypatch, expected, rehearse):
    from contextlib import closing
    import pypdfium2 as pdfium

    change = begin(svc)
    work, out = svc._session().work, svc._session().out
    build = svc._build

    def printed(spec, **kw):
        r = build(spec, **kw)
        if spec.kind == "drawing":
            pdf = work / "Base_DRW.pdf"
            with closing(pdfium.PdfDocument.new()) as doc:
                doc.new_page(400, 200).close()
                doc.save(pdf)
            r.update(drawing_pdf=str(pdf), drawing_pdf_inspection=dict(
                file=str(pdf), sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(), page_count=1))
        return r

    monkeypatch.setattr(svc, "_build", printed)
    sequence = [steps()[0], dict(steps()[2], expect=dict(pdf_pages=expected))]
    request = CheckedBuild(change_id=change, steps=sequence, dry_run=False, rehearse=rehearse)
    if expected == 2:
        with pytest.raises(CadError) as exc:
            build_checked(svc, request)
        assert exc.value.details["rolled_back"] and not list(out.rglob("*.pdf"))
        assert not list(work.iterdir())
    elif rehearse:
        result = build_checked(svc, request)
        assert result["rolled_back"] and not result["applied"] and not result["artifacts"]
        assert result["steps"][-1]["expectation"]["ok"]
        assert not list(out.rglob("*.pdf")) and not list(out.rglob("*.png"))
        assert not list(work.iterdir()) and not svc._models()
    else:
        result = build_checked(svc, request)
        page, = result["artifacts"]["Base_DRW"]["build_preview"]["pages"]
        assert Path(page["file"]).is_file() and Path(page["pdf"]).is_file()
        assert Path(page["file"]).is_relative_to(out)


def test_rehearsal_is_opt_in_and_restores_models(svc):
    change = begin(svc)
    api = init(svc)
    work = svc._session().work
    original = work/"saved.txt"
    original.write_text("old", encoding="utf-8")
    base = build_checked(svc, CheckedBuild(change_id=change, steps=steps()[:1], dry_run=False))
    saved = base["artifacts"]["Base"]
    with pytest.raises(ValueError, match="requires dry_run=false"):
        CheckedBuild(change_id=change, steps=steps()[1:], rehearse=True)
    payload = dict(change_id=change, steps=steps()[1:], dry_run=False, rehearse=True)

    async def run():
        return (await api.call_tool("cad_build_checked", dict(request=payload))).structured_content

    trial = asyncio.run(run())
    assert trial["ok"] and trial["rolled_back"] and trial["check_level"] == "executed_and_restored"
    assert set(trial["trial_sha256"]) == {"Stage", "Base_DRW", "Stage_DRW"}
    assert set(svc._models()) == {"Base"} and original.read_text(encoding="utf-8") == "old"
    assert hashlib.sha256(Path(saved["file"]).read_bytes()).hexdigest() == saved["sha256"]
    payload["rehearse"] = False
    assert set(asyncio.run(run())["artifacts"]) == set(trial["trial_sha256"])


def test_rehearsal_never_retries_an_uncertain_restore(svc, monkeypatch):
    change = begin(svc)
    attempts = []

    def fail(*args):
        attempts.append(True)
        raise OSError("file in use")

    monkeypatch.setattr(svc, "_restore_checkpoint", fail)
    with pytest.raises(CadError) as exc:
        build_checked(svc, CheckedBuild(change_id=change, steps=steps()[:1], dry_run=False, rehearse=True))
    assert attempts == [True] and not exc.value.details["rolled_back"]
    assert exc.value.details["phase"] == "rehearsal_restore"
