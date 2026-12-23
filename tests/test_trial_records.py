import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks import structure
from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.ir.assembly_resolve import identity


def _snapshot(root, part):
    row = dict(path=["P"], definition=f"{part}|A")
    return dict(configuration="B", suppressed=[], locations=[dict(row, matrix_mm=identity())],
                native=[dict(path=[], definition=f"{root}|B"), row],
                part_bounds_mm={"P": [[0., 0., 0., 1., 2., 3.]]})


def test_scan_once_rechecks_pose_and_dirty_children(monkeypatch, tmp_path):
    path = tmp_path/"Top.SLDASM"
    part = tmp_path/"Part.SLDPRT"
    a = _snapshot(path, part)
    b = deepcopy(a)
    calls = []
    ex = SimpleNamespace(model=SimpleNamespace(GetSaveFlag=lambda: True),
                         native_references=lambda **kw: ([part], []),
                         measure_interferences=lambda **kw: calls.append(kw) or {})
    monkeypatch.setattr(structure, "read_loaded_structure",
                        lambda *args, referenced=None, **kw: a if referenced is None else b)
    b["part_bounds_mm"]["P"][0][0] = 1e-12
    first, measured = structure.capture_loaded_trial(ex, path, {part}, solid_bounds=True)
    assert first is a and measured["root_flag_after_measurement"] and calls == [dict(locate=True)]
    b["part_bounds_mm"]["P"][0][0] = 1e-6
    with pytest.raises(ValueError, match="pose"):
        structure.capture_loaded_trial(ex, path, {part})
    b = deepcopy(a)
    b["locations"][0]["matrix_mm"][0][3] = 1e-12
    with pytest.raises(ValueError, match="pose"):
        structure.capture_loaded_trial(ex, path, {part})
    b = dict(a, subassembly_save_flags=[["Other"]])
    with pytest.raises(ValueError, match="pose"):
        structure.capture_loaded_trial(ex, path, {part})
    with pytest.raises(ValueError, match="references"):
        structure.capture_loaded_trial(ex, path, set())
    a["suppressed"].append(["X"])
    with pytest.raises(ValueError, match="resolved"):
        structure.capture_loaded_trial(ex, path, {part})
    assert len(calls) == 4


def test_paired_readback_is_pinned_under_the_session(svc, monkeypatch):
    from test_assembly_tree_findings import group, part

    svc.change_begin("Trial")
    svc.build(part("Block", "X001"))
    svc.build(group("Top", "part:Block"))
    adapter = svc._target(svc._session().target_id).adapter
    root = svc._get("Top").file
    with pytest.raises(CadError):
        svc.capture_assembly_trial(str(root))
    monkeypatch.setattr(adapter, "verifies_native_edit_interference", True)
    caps = adapter.capabilities()
    monkeypatch.setattr(adapter, "capabilities", lambda: {**caps, "interference.exact": "native"})
    mode = "ok"

    def capture(path, allowed, *, solid_bounds):
        assert path == root and solid_bounds
        child, = allowed
        m = dict(file=str(path), references=[str(child)], interferences=[],
                 unconfirmed_interferences=[{}], root_flag_after_measurement=True)
        if mode == "changed":
            child.write_bytes(b"changed")
        if mode == "missing":
            m["references"] = []
        if mode == "placeholder":
            m["placeholder_instances"] = ["P"]
        return _snapshot(path, child), m

    monkeypatch.setattr(adapter, "capture_assembly_trial", capture, raising=False)
    admissions = []
    monkeypatch.setattr(svc.drawing_pool, "require_document_headroom",
                        lambda target, **kw: admissions.append((target, kw)))

    def run(inline=False):
        return svc.capture_assembly_trial(str(root), solid_bounds=True, include_records=inline)

    r = run()
    assert admissions == [(adapter, {"assembly": True})]
    assert r["confirmed"] == 0 and r["unconfirmed"] == 1 and not r["production_release"]
    assert "structure" not in r and r["root_flag_after_measurement"]
    s = run(True)
    assert s["readback"]["structure"] != r["readback"]["structure"]
    for key in ("structure", "interference"):
        file = Path(r["readback"][key])
        assert file.is_relative_to(svc._session().out)
        assert _sha256(file) == r["readback"][key+"_sha256"]
        assert json.loads(file.read_bytes()) == s[key]
    for mode in ("missing", "placeholder", "changed"):
        with pytest.raises(CadError):
            run()
    assert len(list(svc._session().out.glob("trial-*"))) == 2
