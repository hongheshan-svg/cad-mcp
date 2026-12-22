from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from cadmcp.configuration_fit import NativeFit, RecordedFit
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.configuration_fit import capture
from cadmcp.gateway.service import WorkingNativeInputs
from cadmcp.ir.assembly_resolve import identity, translate
from test_adjuster_relief import invoke
from test_checked_build import begin
from test_configuration_pairs import block


def member(name, model, x=0, suppressed=False):
    return dict(instance=name, model=model, pose=translate(x, 0., 0.), suppressed=suppressed)


@pytest.fixture
def examples(tmp_path, svc, monkeypatch, block):
    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)
    path = tmp_path/"Plate.step"
    path.write_bytes(block)
    step = dict(file=str(path), sha256=_sha256(path))
    states = []
    for i, (x, y) in enumerate([(0, 7), (12, 19), (0, 3)]):
        entries = [member("first", "P", x), member("second", "P", y), member("off", "Q", x, True)]
        if i == 1:
            entries.reverse()
        states.append(dict(name="S"+str(i), configuration="Main", basis="example", origin="inferred", members=entries))
    return dict(assembly_sha256="a"*64, states=states, parts={"P": step, "Q": step})


def test_local_frame_reuse_and_suppressed_transform(examples):
    r = invoke("cad_compare_configuration_fit", request=examples)
    assert r.get("ok") and not r["native_readback"] and r["reused_states"] == 1
    a, b, c = r["states"]
    assert a["geometry"] == b["geometry"] != c["geometry"]
    assert b["assembly_from_datum"] == translate(12, 0, 0)
    assert b["delta_from_first"]["moved"]["second"] == translate(12, 0, 0)
    assert c["active_counts"] == {"P": 2, "Q": 0} and c["overlap_count"] == 1
    assert r["checks"][a["geometry"]]["pairs"][0]["gap_mm"] == pytest.approx(3)
    assert r["checked_pairs"] == 2 and not r["clearance_verified"]
    plan = invoke("cad_plan_workflow", specs=[], activities=["configuration-fit"])
    assert "cad_capture_configuration_fit" in plan["activities"]["suggested_tools"]
    assert "cad_compare_configuration_fit" in str(invoke("cad_get_workflow", topics=plan["topics"]))


def test_revised_shape_at_same_location_has_a_new_geometry_key(examples):
    from cadmcp.learn.bench_export import _roundtrip
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    old = invoke("cad_compare_configuration_fit", request=examples)
    path = Path(examples["parts"]["P"]["file"])
    path.write_bytes(_roundtrip({"Revised": BRepPrimAPI_MakeBox(5., 2., 1.).Shape()})[1])
    for ref in examples["parts"].values():
        ref["sha256"] = _sha256(path)
    new = invoke("cad_compare_configuration_fit", request=examples)
    key = new["states"][0]["geometry"]
    assert key != old["states"][0]["geometry"]
    assert new["checks"][key]["pairs"][0]["gap_mm"] == pytest.approx(2)


def test_switched_reference_and_absent_are_not_zero(examples):
    current = examples["states"][2]["members"]
    current[:] = [member("first", "Q"), member("added", "Q", 7)]
    r = invoke("cad_compare_configuration_fit", request=examples)
    row = r["states"][2]
    assert row["active_counts"] == {"P": None, "Q": 2}
    assert row["delta_from_first"]["replaced"] == {"first": dict(before="P", after="Q")}
    assert row["delta_from_first"]["missing"] == ["off", "second"]


@pytest.mark.parametrize("fault", ["duplicate", "changed", "missing", "unregistered", "mirror", "bool"])
def test_reject_invalid_evidence(examples, fault):
    m = examples["states"][0]["members"][0]
    if fault == "duplicate":
        m["instance"] = "SECOND"
    elif fault == "changed":
        Path(examples["parts"]["P"]["file"]).write_bytes(b"another file")
    elif fault == "missing":
        del m["pose"]
    elif fault == "unregistered":
        m["model"] = "Other"
    elif fault == "mirror":
        m["pose"][0][0] = -1
    else:
        m["suppressed"] = 1
    with pytest.raises((ValueError, CadError)):
        from cadmcp.gateway.configuration_fit import replay
        replay(server.svc().policy, RecordedFit.model_validate(examples))


def setup_capture(svc, patch, block, fault):
    change = begin(svc)
    work = svc._session().work
    asm, part = work/"A.SLDASM", work/"P.SLDPRT"
    asm.write_bytes(b"assembly")
    part.write_bytes(b"part")
    adapter = svc._target().adapter
    history = []
    patch.setattr(adapter, "ext", dict(adapter.ext, assembly=".SLDASM"))
    patch.setattr(adapter, "cad", "solidworks")
    patch.setattr(svc.drawing_pool, "require_document_headroom", lambda *a, **kw: None)
    inputs = WorkingNativeInputs({asm: {part}}, {f.name: _sha256(f) for f in (asm, part)}, SimpleNamespace())
    patch.setattr(svc, "_prepare_native_readback", lambda *args: inputs)
    patch.setattr(svc, "_verify_external_snapshot", lambda ext: None)

    def read(file, allowed, *, configuration):
        assert file == asm and part in allowed
        history.append(configuration)
        cfg = "Short" if configuration == "First" or fault == "unseen" else "Long"
        first = dict(instance="insert", file=str(part), configuration=cfg, suppressed=False,
                     suppression=2, resolved=True, matrix_mm=identity())
        second = dict(instance="stub", file=None, configuration=None, suppressed=True,
                      suppression=0, resolved=False, matrix_mm=identity())
        if fault == "lightweight":
            first.update(resolved=False, suppression=1)
        if fault == "wrong_ref":
            first["configuration"] = "Changed"
        if fault == "wrong_pose":
            first["matrix_mm"] = None
        return dict(configuration="Missing" if fault == "wrong_cfg" else configuration,
                    configurations=["First", "Next"], occurrences=[first, second])

    def export(file, cfg, dest):
        assert file == part
        history.append(cfg)
        dest.write_bytes(block)
        if fault == "late":
            asm.write_bytes(b"changed")

    for k, v in dict(require_idle_readback=lambda operation: None, single_project=lambda: nullcontext(12),
                     project_memory=lambda pid: nullcontext(), export_contact_step=export,
                     saved_model_links=lambda f: [], read_saved_configuration=read).items():
        patch.setattr(adapter, k, v, raising=False)
    req = NativeFit(change_id=change, pid=13 if fault == "pid" else 12,
                    assembly=dict(file=asm.name, sha256=_sha256(asm)), configurations=["First", "Next"],
                    parts={cfg: dict(file=part.name, sha256=_sha256(part), configuration=cfg)
                           for cfg in ("Short", "Long")})
    if fault == "early":
        part.write_bytes(b"other")
    return req, history


def test_pinned_capture_exports_by_referenced_configuration(svc, monkeypatch, block):
    req, calls = setup_capture(svc, monkeypatch, block, None)
    r = capture(svc, req)
    assert calls == ["First", "Next", "Short", "Long"] and r["native_readback"]
    assert r["inventory"][0]["unidentified_suppressed"] == ["stub"]
    assert r["readings"][0]["active"] == {"Short": 1, "Long": 0}
    assert r["readings"][1]["active"] == {"Short": 0, "Long": 1}
    assert r["states"][1]["delta_from_first"]["replaced"]["insert"]["after"] == "Long"
    assert not r["production_release"] and not list(svc._session().root.glob(".configuration-*"))


@pytest.mark.parametrize("fault", ["early", "late", "pid", "wrong_cfg", "wrong_ref", "lightweight", "wrong_pose", "unseen"])
def test_refuse_uncertain_readbacks(svc, monkeypatch, block, fault):
    req, calls = setup_capture(svc, monkeypatch, block, fault)
    with pytest.raises(CadError):
        capture(svc, req)
    assert not list(svc._session().root.glob(".configuration-*"))
    if fault in ("early", "pid"):
        assert not calls
    if fault == "late":
        assert "Short" in calls
