import hashlib

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from test_checked_build import begin

pytest.importorskip("OCP")
CODE = "SHCS-M6x16"


def assembly(name="Holder", code=CODE):
    parts = [dict(id=k, source="lib:"+code, place=dict(align="CS_Head", rotate=[i*90, 0, 0],
                                                       offset=[i*20, i*5, 4])) for k, i in (("A", 1), ("B", -1))]
    return dict(spec=dict(kind="assembly", components=parts, name=name, title=name, part_no=name),
                socket_trials={code: "45"})


def fake(svc, monkeypatch, failure=None):
    adapter = svc._target().adapter
    calls = []
    monkeypatch.setattr(svc.drawing_pool, "require_document_headroom", lambda *a, **kw: None)

    def load(step, dest, props):
        assert props["CADMCP_BOM_KIND"] == "standard" and props["DrawnBy"] == "AI"
        assert hashlib.sha256(step.read_bytes()).hexdigest() == props["CADMCP_SourceSHA256"]
        calls.append(props["PartNo"])
        dest.write_bytes(step.read_bytes())

    def read(path, source):
        code = path.stem.removeprefix("TRIAL_SC_")
        info = svc._source_info("lib:"+code)
        info.source, info.material, info.native_configuration = source, "45", "Default"
        if failure == "metadata":
            info.part_no = "Wrong"
        return info

    def back(path, configuration, dest):
        assert configuration == "Default"
        if failure == "altered":
            from cadmcp.beam_hook import socket_catalog
            from cadmcp.learn.socket_head import catalog_step
            item, socket = socket_catalog(svc.library, CODE)
            dest.write_bytes(catalog_step(item, dict(socket, key_depth=2.9)))
        else:
            dest.write_bytes(path.read_bytes())
        if failure == "during_read":
            path.write_bytes(b"changed")

    original = adapter.build_assembly

    def build(spec, resolved, out_dir, files):
        result = original(spec, resolved, out_dir, files)
        result.measured.update(source="cad", saved_workspace_occurrences=dict(
            occurrences={"A": "Screw-1", "B": "Screw-2"},
            placements={"fixed": ["A"] if failure == "unfixed" else ["A", "B"]}))
        return result

    monkeypatch.setattr(adapter, "build_assembly", build)
    monkeypatch.setattr(adapter, "read_component_source", read, raising=False)
    monkeypatch.setattr(adapter, "import_step_part", load, raising=False)
    monkeypatch.setattr(adapter, "export_contact_step", back, raising=False)
    return calls


def test_preflight_then_import_once_and_reuse(svc, monkeypatch):
    request = CheckedBuild(change_id=begin(svc), steps=[assembly(), assembly("Next")])
    calls = fake(svc, monkeypatch)
    unloaded = []
    monkeypatch.setattr(svc._target().adapter, "unload_generated", unloaded.append)
    result = build_checked(svc, request)
    assert not result["steps"][0]["socket_trials"][CODE]["native_verified"]
    assert not calls and not list(svc._session().work.iterdir())
    request.dry_run = False
    out = build_checked(svc, request)
    assert out["ok"] and calls == [CODE]
    assert [p.stem for p in unloaded[0]] == ["Holder", "TRIAL_SC_"+CODE]
    assert len(set(unloaded[1])) == 3
    assert request.steps[0].spec.components[0].source == "lib:"+CODE
    for row in out["steps"]:
        proof = row["socket_trials"][CODE]
        assert proof["native_verified"] and proof["comparison"]["same_solid"]
        assert not proof["thread_verified"] and not proof["purchase_authorized"]
        assert hashlib.sha256((svc._session().work/proof["file"]).read_bytes()).hexdigest() == proof["native_sha256"]
        model = svc._models()[row["name"]]
        assert model.spec.properties["CADMCP_REVIEW"] == "hold"
        assert all(c.source == "file:"+proof["file"] and c.place.mode == "fixed" for c in model.spec.components)
        assert model.resolved.bom()[0]["qty"] == 2
        assert model.resolved.bom()[0]["kind"] == "standard"
        assert [i.transform[0][3] for i in model.resolved.instances] == [20, -20]


@pytest.mark.parametrize("failure", ["metadata", "altered", "during_read", "after_build", "unfixed"])
def test_inconsistent_native_screw_rolls_back_entire_batch(svc, monkeypatch, failure):
    request = CheckedBuild(change_id=begin(svc), dry_run=False, steps=[assembly()])
    calls = fake(svc, monkeypatch, failure)
    if failure == "after_build":
        original = svc._build

        def mutate(*args, **kwargs):
            result = original(*args, **kwargs)
            next(svc._session().work.glob("TRIAL_SC_*")).write_bytes(b"wrong")
            return result

        monkeypatch.setattr(svc, "_build", mutate)
    with pytest.raises(CadError) as exc:
        build_checked(svc, request)
    assert calls == [CODE] and exc.value.details["rolled_back"]
    assert {"metadata": "BOM", "altered": "catalog solid", "during_read": "changed during readback",
            "after_build": "changed during checked build", "unfixed": "saved trial screw"}[failure] in exc.value.message
    assert not svc._models() and not list(svc._session().work.iterdir())


def test_rehearsal_leaves_no_imported_native(svc, monkeypatch):
    request = CheckedBuild(change_id=begin(svc), dry_run=False, rehearse=True,
                           steps=[assembly(code="SHCS-M8x20")])
    calls = fake(svc, monkeypatch)
    out = build_checked(svc, request)
    assert calls == ["SHCS-M8x20"] and out["rolled_back"] and not list(svc._session().work.iterdir())


@pytest.mark.parametrize("reason", ["missing", "catalog", "alignment", "name", "material", "direct"])
def test_refuse_before_cad(svc, monkeypatch, reason):
    step = assembly()
    rows = [step]
    session = begin(svc)
    calls = fake(svc, monkeypatch)
    if reason == "missing":
        step["socket_trials"] = {"SHCS-M8x20": "45"}
    if reason == "catalog":
        rows = [assembly(code="SHCS-M6x20")]
    if reason == "alignment":
        step["spec"]["components"][0]["place"]["align"] = "AX_X"
    if reason == "name":
        (svc._session().work/"trial_sc_shcs-m6x16.mprt").write_bytes(b"keep")
    if reason == "material":
        other = assembly("Other")
        other["socket_trials"][CODE] = "Q235"
        rows.append(other)
    if reason == "direct":
        step["spec"]["components"][0]["source"] = "file:Other.SLDPRT"
    with pytest.raises(CadError) as exc:
        build_checked(svc, CheckedBuild(change_id=session, steps=rows, dry_run=False))
    assert exc.value.details["phase"] == "preflight" and not calls


def test_memory_refusal_precedes_any_solidworks_import(svc, monkeypatch):
    request = CheckedBuild(change_id=begin(svc), dry_run=False, steps=[assembly()])
    calls = fake(svc, monkeypatch)

    def stop(adapter, *, operation):
        assert operation == "build"
        raise CadError("TARGET_BUSY", "memory low")

    monkeypatch.setattr(svc.drawing_pool, "require_document_headroom", stop)
    with pytest.raises(CadError, match="memory low") as exc:
        build_checked(svc, request)
    assert not calls and exc.value.details["rolled_back"] and not list(svc._session().work.iterdir())


@pytest.mark.parametrize("floating", [True, False])
def test_sw_fixed_trial_reopens_before_measuring(svc, floating):
    from pathlib import Path
    from types import SimpleNamespace as NS

    from cadmcp.adapters.solidworks.compile import compile_assembly
    from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
    from cadmcp.ir import AssemblySpec
    from cadmcp.ir.assembly_resolve import resolve_assembly

    begin(svc)
    spec = AssemblySpec.model_validate(assembly()["spec"])
    spec.properties["CADMCP_SocketTrial"] = "1"
    filename = "TRIAL_SC_"+CODE+".SLDPRT"
    for c in spec.components:
        c.source, c.place.align, c.place.mode = "file:"+filename, "CS_Origin", "fixed"

    def source(key):
        info = svc._source_info("lib:"+CODE)
        info.source, info.native_configuration = key, "Default"
        return info

    ops = compile_assembly(spec, resolve_assembly(spec, source), {"A": filename, "B": filename})
    assert [op.op for op in ops[-3:]] == ["save_as", "reopen_verify_workspace_components",
                                        "measure_workspace_assembly_bounds"]
    args = ops[-2].args
    assert args["fixed"] == ["A", "B"] and not args["offsets"]
    assert args["components"]["B"]["configuration"] == "Default"
    ex = object.__new__(SwExecutor)
    ex.saved_path = Path("Holder.SLDASM")
    ex.features = {k: NS(Name2=k) for k in "AB"}
    members = [NS(Name2="A", GetID=lambda: 1, IsFixed=lambda: True, IsSuppressed=lambda: False),
               NS(Name2="B", GetID=lambda: 2, IsFixed=lambda: not floating, IsSuppressed=lambda: False)]
    ex.readback = {}
    ex.model = NS(GetComponents=lambda top: members)
    ex.sw = NS(GetOpenDocumentByName=lambda file: None)
    ex._qi = lambda obj, interface: obj
    ex.op_close_document = lambda: None
    ex.op_open_document = lambda *a, **kw: None
    ex.op_verify_workspace_components = lambda components: None
    if floating:
        with pytest.raises(OpFailed, match="no longer fixed"):
            ex.op_reopen_verify_workspace_components(**args)
    else:
        saved = ex.op_reopen_verify_workspace_components(**args)
        assert saved["placements"] == {"fixed": ["A", "B"], "editable": {}}
