import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks import structure
from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.installed_tools import InstalledAxis, _guide_request
from cadmcp.ir.assembly_resolve import identity
from test_rest_slide import source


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


def test_same_drive_shifted_carriage_rechecks_stroke():
    axis = dict(basis="test", rail_axis="X", carriage_axis="X", required_offsets_mm=[0., 6.5])
    q = SimpleNamespace(reference=SimpleNamespace(source=source("Rod", "a"), body_count=6,
                                                 projection_mm=11., stroke_mm=44.),
                        rail_path="rail", carriage_path="block", axis_study=InstalledAxis(**axis))
    parts = {k: (None, None, identity()) for k in ("rail", "block")}
    boxes = {"rail": [[-25., 0., 0., 140., 1., 1.]], "block": [[46., 0., 0., 97.3, 1., 1.]]}
    def study(seat, frame=None):
        return _guide_request(q, frame or identity(), parts, boxes, seat)
    r = study(24.35)
    assert r["pose_request"] and not r["motion_authorized"] and not r["stops_verified"]
    assert r["offset_margins_mm"][1] == 2.15
    boxes["block"] = [[48.4, 0., 0., 99.7, 1., 1.]]
    r = study(26.75)
    assert not r["pose_request"] and r["issues"] == ["requested_beyond_stroke"]
    assert r["guide_offsets_mm"][1] == 40.3 and r["offset_margins_mm"][1] == -.25
    budget = dict(basis="test", guide_error_mm=.2, guide_reserve_mm=1., drive_error_mm=.2,
                  extend_reserve_mm=1., retract_reserve_mm=1., stop_errors_mm={})
    q.axis_study = InstalledAxis(**dict(axis, required_offsets_mm=[0., 5.5]), budget=budget)
    assert study(26.75)["issues"] == ["axis_budget_insufficient"]
    with pytest.raises(ValueError, match="stops"):
        InstalledAxis(**axis, budget=dict(budget, stop_errors_mm={"unknown": .1}))
    for pair in ([0., 0.], [1., 2.], [-5., -2.]):
        with pytest.raises(ValueError, match="interval"):
            InstalledAxis(**dict(axis, required_offsets_mm=pair))
    with pytest.raises(ValueError, match="axis-aligned"):
        study(26.75, [[.8, .6, 0., 0.], [-.6, .8, 0., 0.], *identity()[2:]])
    q.axis_study = InstalledAxis(**dict(axis, rail_axis="Y"))
    with pytest.raises(ValueError, match="directions"):
        study(26.75)
