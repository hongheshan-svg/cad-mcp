"""Preflight from STEP, then re-open and match every pinned source inside a checkpoint."""
from copy import deepcopy

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from cadmcp.learn.bench_export import _roundtrip
from test_checked_build import begin
from test_guide_travel import box

pytest.importorskip("OCP")


def setup_batch(svc, tmp_path, monkeypatch, failure=None):
    change = begin(svc)
    adapter = svc._target().adapter
    monkeypatch.setattr(adapter, "cad", "solidworks")
    monkeypatch.setattr(svc.drawing_pool, "require_document_headroom", lambda *a, **kw: None)
    svc.policy.read_allow.append(tmp_path)
    native = svc._session().work/"Block.mprt"
    native.write_bytes(b"native")
    step = tmp_path/"block.step"
    step.write_bytes(_roundtrip({"block": box(0, 0, 0, 10, 5, 4)})[1])
    version = dict(sha256=_sha256(native), configuration="Example")
    source = "file:"+native.name
    refs = {source: dict(file=str(step), sha256=_sha256(step))}
    calls = []

    def assembly(name):
        return dict(spec=dict(name=name, title=name, part_no=name, kind="assembly",
                              components=[dict(id=key, source=source, expected_native=version,
                                               place=dict(mode="fixed", offset=(20*i, 0, 0)))
                                          for i, key in enumerate("AB")]), workspace_steps=refs)

    def read(path, key):
        calls.append("read")
        info = svc._source_info("lib:SHCS-M6x16")
        info.source, info.native_configuration = key, "Example"
        return info

    def export(path, config, dest):
        assert path == native and config == version["configuration"]
        calls.append("export")
        if failure == "geometry":
            dest.write_bytes(_roundtrip({"other": box(2, 0, 0, 10, 5, 4)})[1])
        else:
            dest.write_bytes(step.read_bytes())
        if failure == "source":
            path.write_bytes(b"update")

    build = adapter.build_assembly
    unload = adapter.unload_generated

    def create(spec, resolved, out_dir, files):
        result = build(spec, resolved, out_dir, files)
        names = {"A": "Item1", "B": "Item1" if failure == "duplicate" else "Item2"}
        result.measured.update(source="cad", saved_workspace_occurrences=dict(
            occurrences=names, verified_versions={} if failure == "missing" else dict.fromkeys(names, version),
            placements=dict(fixed=["A"] if failure == "floating" else ["A", "B"])))
        return result

    def release(paths):
        unload(paths)
        if any(p.stem == "Second" for p in paths):
            if failure == "late":
                native.write_bytes(b"update")
            if failure == "replace_step":
                step.write_bytes(b"replaced after CAD export")

    monkeypatch.setattr(adapter, "unload_generated", release)
    monkeypatch.setattr(adapter, "saved_model_links", lambda path: [1] if failure == "external" else [], raising=False)
    monkeypatch.setattr(adapter, "export_contact_step", export, raising=False)
    monkeypatch.setattr(adapter, "read_component_source", read, raising=False)
    monkeypatch.setattr(adapter, "build_assembly", create)
    return CheckedBuild(change_id=change, steps=[assembly("First"), assembly("Second")]), calls, native


@pytest.mark.parametrize("mode", ["apply", "rehearse"])
def test_one_cold_comparison_for_two_assemblies(svc, tmp_path, monkeypatch, mode):
    req, calls, native = setup_batch(svc, tmp_path, monkeypatch)
    plan = build_checked(svc, req)
    assert not calls and not svc._models()
    assert plan["steps"][0]["estimate"]["bbox_mm"] == pytest.approx([30, 5, 4])
    req.dry_run, req.rehearse = False, mode == "rehearse"
    out = build_checked(svc, req)
    assert out["ok"] and calls == ["export", "read", "read"]
    for row in out["steps"]:
        proof = row["workspace_parts"]["file:Block.mprt"]
        assert proof["native_verified"] and proof["comparison"]["same_solid"]
        assert len(proof["occurrences"]) == 2
    assert bool(svc._models()) == (mode == "apply")
    assert native.read_bytes() == b"native"


@pytest.mark.parametrize("fault", ["late", "replace_step", "source", "geometry", "duplicate", "missing", "floating", "external"])
def test_rollback_on_unproven_workspace_parts(svc, tmp_path, monkeypatch, fault):
    req, calls, native = setup_batch(svc, tmp_path, monkeypatch, fault)
    req.dry_run = False
    with pytest.raises(CadError) as caught:
        build_checked(svc, req)
    assert caught.value.details["rolled_back"], str(caught.value)
    assert native.read_bytes() == b"native" and not svc._models()
    if fault == "geometry":
        delta = caught.value.details["cause"]["comparison"]
        assert delta["volume_delta_mm3"] == pytest.approx(0.) and not delta["same_solid"]
        assert "read" not in calls


@pytest.mark.parametrize("fault", ["absent", "unpinned", "conflict", "extra", "old", "changed"])
def test_preflight_never_falls_back_to_opening_a_part(svc, tmp_path, monkeypatch, fault):
    req, calls, native = setup_batch(svc, tmp_path, monkeypatch)
    entry = req.steps[0]
    if fault == "absent":
        entry.workspace_steps.clear()
    if fault == "unpinned":
        entry.spec.components[1].expected_native = None
    if fault == "conflict":
        entry.spec.components[1].expected_native.configuration = "wrong"
    if fault == "extra":
        entry.workspace_steps["file:other.mprt"] = deepcopy(next(iter(entry.workspace_steps.values())))
    if fault == "old":
        native.write_bytes(b"update")
    if fault == "changed":
        (tmp_path/"block.step").write_bytes(b"changed")
    with pytest.raises(CadError) as caught:
        build_checked(svc, req)
    assert caught.value.details["phase"] == "preflight" and not calls
