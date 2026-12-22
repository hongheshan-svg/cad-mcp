from contextlib import closing, nullcontext
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from pydantic import ValidationError

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.snapshot_project import build, review
from cadmcp.ir.assembly_resolve import SourceInfo, identity, translate
from cadmcp.ir.resolve import Box, ResolvedRef
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.native_bom import DrawingBomRow
from cadmcp.snapshot_project import SnapshotProject
from test_adjuster_relief import invoke
from test_checked_build import begin
from test_guide_travel import box

pytest.importorskip("OCP")


@pytest.fixture
def project(tmp_path, svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)

    def ref(name, *shapes):
        path = tmp_path/(name+".step")
        path.write_bytes(_roundtrip(dict(enumerate(shapes)))[1])
        return dict(file=str(path), sha256=_sha256(path))

    plate, screw = box(0, 0, 0, 40, 30, 4), box(0, 0, 0, 6, 5, 8)
    base = dict(model="Plate", pose=identity())
    p = dict(step=ref("plate", plate), title="Base", material="Steel", part_no="No1",
             origin="native", basis="drawing", listed_quantity=1)
    sample = dict(step=ref("sample", screw), title="Side", material="Steel", part_no="No2",
                  origin="sample", basis="trial", listed_quantity=2, conflicts=["revision"])
    a = dict(name="First", title="Assembly", part_no="A1",
             snapshot=ref("installed", box(50, 0, 0, 6, 5, 8), plate),
             members=dict(base=base, side=dict(model="Side", pose=translate(50, 0, 0))))
    b = dict(name="Second", title="Removal", part_no="A2",
             snapshot=ref("raised", box(0, 0, 5, 40, 30, 4)),
             members=dict(base=dict(model="Plate", pose=translate(0, 0, 5))))
    return dict(project="Trial", parts=dict(Plate=p, Side=sample), states=[a, b])


def test_compare_snapshot_boms_not_sum_of_both_states(project, svc):
    r = invoke("cad_plan_snapshot_assembly", request=project)
    assert r.get("ok") and r["missing_native_versions"] == ["Plate"], str(r)[:300]
    assert not r["ready_for_checked_trial"] and not r["blocked_states"] and not svc.sessions
    assert r["installed_bom"][0]["installed_quantity"] == 1
    assert all(row["unit_mass_kg"] is None for s in r["states"] for row in s["bom"])
    assert r["installed_bom"][1]["issues"] == ["revision", "quantity_mismatch", "sample_only"]
    assert r["states"][1]["delta"]["removed"] == ["side"]
    assert r["states"][1]["delta"]["moved"]["base"][2][3] == 5
    assert all(s["drawing"]["title_block"]["designer"] == "AI" for s in r["states"])
    workflow = invoke("cad_plan_workflow", specs=[], activities=["snapshot-assembly"])
    assert "cad_build_snapshot_assembly" in workflow["activities"]["suggested_tools"]
    assert "cad_plan_snapshot_assembly" in str(invoke("cad_get_workflow", topics=workflow["topics"]))


@pytest.mark.parametrize("fault", ["same_name", "substitute", "reflection", "shift", "unknown_thread"])
def test_invalid_or_inconsistent_snapshot(project, svc, fault):
    a, b = project["states"]
    if fault == "same_name":
        b["name"] = "FIRST"
    elif fault == "substitute":
        b["members"]["base"]["model"] = "Side"
    elif fault == "reflection":
        b["members"]["base"]["pose"][0][0] = -1.
    elif fault == "unknown_thread":
        a["thread_pairs"] = [("missing", "side")]
    else:
        b["members"]["base"]["pose"][0][3] = .01
        with pytest.raises(CadError):
            review(svc, SnapshotProject.model_validate(project))
        return
    with pytest.raises(ValidationError):
        SnapshotProject.model_validate(project)


def _host(svc, patch, data, fault):
    change = begin(svc)
    work = svc._session().work
    plate = work/"Plate.SLDPRT"
    plate.write_bytes(b"test native")
    data["parts"]["Plate"]["version"] = dict(sha256=_sha256(plate), configuration="Main")
    adapter = svc._target().adapter
    patch.setattr(adapter, "cad", "solidworks")
    patch.setattr(adapter, "ext", dict(adapter.ext, part=".SLDPRT"))
    patch.setattr(svc.drawing_pool, "require_document_headroom", lambda *a, **kw: None)
    calls = []

    def read(path, source):
        item = data["parts"][path.stem]
        return SourceInfo(source, "part" if path == plate else "standard",
            item["part_no"], "wrong" if fault == "bom" else item["title"], "Steel", 1.,
            Box(0, 40, 0, 30, 0, 4) if path == plate else Box(0, 6, 0, 5, 0, 8),
            {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0., 0., 0.))}, native_configuration="Main")

    def import_part(src, target, props):
        assert props["CADMCP_SourceSHA256"] == _sha256(src) and props["DrawnBy"] == "AI"
        calls.append(target.name)
        target.write_bytes(b"standalone")
        if fault == "import":
            raise ValueError("import failed")

    def export(path, config, dest):
        dest.write_bytes(Path(data["parts"][path.stem]["step"]["file"]).read_bytes())

    native_rows = {}

    def reopen(drawing, assembly, *, configuration):
        assert configuration == "Main" and drawing.is_file() and assembly.is_file()
        assert drawing.stem == assembly.stem+"_DRW"
        return list(reversed(native_rows[drawing.stem]))

    old = svc._build

    def create(spec, **kw):
        result = old(spec, **kw)
        if spec.kind == "assembly":
            names = {c.id: "Native"+c.id for c in spec.components}
            versions = {c.id: c.expected_native.model_dump() for c in spec.components}
            result["measured"].update(source="cad", saved_workspace_occurrences=dict(
                complete_fixed_count=len(names)+int(fault == "extra"), occurrences=names,
                verified_versions=versions, placements=dict(fixed=list(names))))
        else:
            pdf = work/(spec.name+".pdf")
            with closing(pdfium.PdfDocument.new()) as doc:
                doc.new_page(400, 200).close()
                doc.save(pdf)
            plan = svc._models()[spec.name].resolved
            cells, pins, actual = [], {}, []
            for line in plan.bom:
                item = line["item"]
                names = tuple("Native"+k for k in line["instances"])
                owner = next("Native"+b["instance"] for b in plan.balloons if b["item"] == item)
                pins[str(item)] = dict(instances=line["instances"], occurrences=names,
                                        balloon_owner=owner, printed_tip_error_mm=.01)
                actual.append(DrawingBomRow(item, line["part_no"], line["qty"],
                              work/line["source"][5:], "Main", names, line["title"], line["material"],
                              balloon_targets=(("Front", (owner,)),)))
                for key in ("item", "part_no", "title", "qty", "material"):
                    value = str(line[key])
                    cells.append(dict(header=False, item=str(item), field=key, printed=value,
                                      expected=value, status="verified"))
            native_rows[spec.name] = actual
            if spec.model == "Second":
                if fault == "native_missing":
                    actual.clear()
                elif fault == "printed":
                    cells[-1]["printed"] = "Wrong"
                elif fault == "duplicate":
                    cells.append(cells[0])
                elif fault == "missing":
                    cells.pop()
                elif fault == "target":
                    pins["1"]["balloon_owner"] = "NotOnSheet"
                elif fault == "tip":
                    pins["1"]["printed_tip_error_mm"] = float("nan")
            result.update(drawing_pdf=str(pdf), drawing_pdf_inspection=dict(
                file=str(pdf), sha256=_sha256(pdf), page_count=1, assembly_configuration="Main",
                pinned_bom_checks=pins, bom_print_checks=[dict(page=1, status="clear", content=dict(cells=cells))]))
            if fault == "late":
                Path(data["states"][0]["snapshot"]["file"]).write_bytes(b"replaced")
        return result

    pids = iter((77, 78 if fault == "pid" else 77))
    for key, value in dict(single_project=lambda: nullcontext(next(pids)), project_memory=lambda pid: nullcontext(),
                           read_component_source=read, saved_model_links=lambda f: [], import_step_part=import_part,
                           export_contact_step=export, read_snapshot_bom=reopen).items():
        patch.setattr(adapter, key, value, raising=False)
    patch.setattr(svc, "_build", create)
    return change, work, calls


@pytest.mark.parametrize("mode", ["rehearse", "apply", "extra", "late", "import", "pid", "bom", "stale"])
def test_change_scope_and_two_documents_per_state(project, svc, monkeypatch, mode):
    change, work, calls = _host(svc, monkeypatch, project, mode)
    q = SnapshotProject.model_validate(project)
    plan = review(svc, q)
    assert plan["ready_for_checked_trial"]
    digest = plan["input_sha256"] if mode != "stale" else "0"*64
    if mode in ("rehearse", "apply"):
        result = build(svc, q, change, digest, 77, mode == "rehearse")
        assert result["ok"] and not result["purchase_authorized"] and not result["production_release"]
        assert len(result["steps"]) == 4 and calls == ["Side.SLDPRT"]
        assert [s["pdf_pages"] for s in result["steps"] if s["kind"] == "drawing"] == [1, 1]
        checks = [s["snapshot_bom"] for s in result["steps"] if s["kind"] == "drawing"]
        assert [p["instance_count"] for p in checks] == [2, 1]
        assert [p["print"]["verified_cells"] for p in checks] == [10, 5]
        assert all(p["configurations_checked"] and p["planned_targets_checked"] for p in checks)
    else:
        with pytest.raises(CadError) as exc:
            build(svc, q, change, digest, 77, False)
        if mode == "stale":
            assert not calls
        else:
            assert exc.value.details["rolled_back"]
            assert {"extra": "membership", "late": "digest", "pid": "host changed", "bom": "BOM",
                    "import": "import failed"}[mode] in str(exc.value)
    assert bool(svc._models()) == (mode == "apply")
    assert (work/"Side.SLDPRT").exists() == (mode == "apply")
    assert (work/"Plate.SLDPRT").read_bytes() == b"test native"


@pytest.mark.parametrize("fault", ["native_missing", "printed", "duplicate", "missing", "target", "tip"])
def test_second_drawing_failure_restores_the_entire_trial(project, svc, monkeypatch, fault):
    change, work, calls = _host(svc, monkeypatch, project, fault)
    q = SnapshotProject.model_validate(project)
    with pytest.raises(CadError, match="Second_DRW: saved drawing BOM check failed") as exc:
        build(svc, q, change, review(svc, q)["input_sha256"], 77, False)
    assert exc.value.details["rolled_back"] and calls == ["Side.SLDPRT"]
    assert exc.value.details["cause"]["failed"]["name"] == "Second_DRW"
    assert not svc._models() and {p.name for p in work.iterdir()} == {"Plate.SLDPRT"}


@pytest.mark.parametrize("fault", ["error", "residue"])
def test_rehearsal_requires_restoration_before_sample_import(project, svc, monkeypatch, fault):
    change, work, calls = _host(svc, monkeypatch, project, None)
    q = SnapshotProject.model_validate(project)
    restore = svc._restore_checkpoint

    def partial(session, target, checkpoint, paths):
        if work/"Side.SLDPRT" in paths:
            if fault == "error":
                raise OSError("file busy")
            return
        restore(session, target, checkpoint, paths)

    monkeypatch.setattr(svc, "_restore_checkpoint", partial)
    with pytest.raises(CadError, match="snapshot rehearsal restore unconfirmed") as exc:
        build(svc, q, change, review(svc, q)["input_sha256"], 77, True)
    assert exc.value.details["rolled_back"] is False
    assert exc.value.details["checkpoint"] is not None
    assert (work/"Side.SLDPRT").exists() and calls == ["Side.SLDPRT"]
