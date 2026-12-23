"""Exercise the local STEP handoff, checked plan and native execution boundary."""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from threading import RLock

import pytest

pytest.importorskip("OCP")
from cadmcp.drive_project import DriveProject
from cadmcp.errors import CadError
from cadmcp.gateway import drive_project as gateway, server
from cadmcp.gateway.service import CadService
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.port_body import _cut
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _read, _write_step
from cadmcp.policy import Policy
from test_register_drive import assembly  # noqa: F401
import retired_entries as retired


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def project(assembly, tmp_path):
    blobs, drive = deepcopy(assembly)
    blobs["nut"] = _write_step(_cut(_read(blobs["nut"]), _box(44, 48, -3, 15, -11.4, -8.6)))
    drive["retention"].update(span_mm=(38.3, 44), minimum_mm=5., lost_mm=.5)

    def put(key, blob):
        path = tmp_path/(key+".step")
        path.write_bytes(blob)
        return dict(file=str(path), sha256=digest(blob))

    for key, blob in blobs.items():
        (drive if key in ("rod", "nut") else drive["mechanism"])[key]["part"] = put(key, blob)
    bar = put("bar", _write_step(_box(0, 2, 0, 2, 0, 2)))
    tool = dict(basis="test", thickness_mm=2., width_mm=10., length_mm=24., nose_mm=1.5, throat_mm=1.,
                openings_mm=[5.6, 6.], trial_mm=6., required_land_mm=1.8, required_gap_mm=.1,
                phase_error_deg=.5, pull_mm=35., holder_diameter_mm=16., holder_length_mm=20.,
                part_no="tool", material="SUS304")
    adjacent = dict(bar=dict(part=bar, pose=translate(10., 10., 80.), motion="pivot", basis="test"))
    q = dict(drive=drive, tool=tool, surrounding=adjacent)
    path = tmp_path/"drive.json"
    path.write_text(json.dumps(q), encoding="utf8")
    service = CadService(Policy(tmp_path/"work", tmp_path/"hold", read_allow=[tmp_path]), [])
    return service, path, q


def test_four_states_share_one_verified_queue(project, monkeypatch):
    service, file, _ = project
    monkeypatch.setattr(server, "_svc", service)
    args = dict(file=str(file), sha256=digest(file.read_bytes()))
    result = asyncio.run(retired.mcp.call_tool("cad_plan_drive_project", args)).structured_content
    assert result["ok"] and not result["issues"], result
    assert not result["native_executed"] and not result["production_release"]
    assert len(result["states"]) == 4 and all(x["preserved"] == 8 and x["added"] == 2
                                              for x in result["states"].values())
    assert "step_base64" not in json.dumps(result)
    root = Path(result["folder"])
    hashes = json.loads((root/"manifest.json").read_bytes())["files"]
    assert len(hashes) == 15 and all(digest((root/name).read_bytes()) == v for name, v in hashes.items())
    assert result["plan_sha256"] == hashes["queue.json"]
    queue = json.loads((root/"queue.json").read_bytes())
    assert [s["spec"]["kind"] for s in queue["steps"]] == ["part", "drawing"]*2
    assert all(s["spec"]["title_block"]["designer"] == "AI" and s["expect"] == {"pdf_pages": 1}
               for s in queue["steps"][1::2])


def test_neighbour_moves_about_actual_pivot(project):
    _, _, raw = project
    q = DriveProject.model_validate(raw)
    assert q.mounted("opposite_stop") == q.mounted("zero")
    assert q.mounted("positive")["bar"].pose[0][3] != q.mounted("negative")["bar"].pose[0][3]
    raw["surrounding"]["bar"]["motion"] = "fixed"
    q = DriveProject.model_validate(raw)
    assert q.mounted("negative") == q.mounted("positive")
    raw["surrounding"]["pin"] = raw["surrounding"].pop("bar")
    with pytest.raises(ValueError):
        DriveProject.model_validate(raw)


def test_source_mismatch_and_no_partial_publication(project, monkeypatch):
    service, file, raw = project
    with pytest.raises(CadError):
        gateway.plan(service, str(file), "a"*64)
    raw["drive"]["shim_stock_mm"] = [.35]
    file.write_text(json.dumps(raw), encoding="utf8")
    result = gateway.plan(service, str(file), digest(file.read_bytes()))
    assert "no_shim_for_registered_gap" in result["issues"] and "folder" not in result
    assert not list(service.policy.workspace_root.iterdir())
    file.write_text('{"drive":1,"drive":2}', encoding="utf8")
    with pytest.raises(CadError, match="duplicate JSON"):
        gateway.plan(service, str(file), digest(file.read_bytes()))


def test_no_execution_if_target_or_recalculated_plan_changes(project, monkeypatch):
    service, file, _ = project
    session = SimpleNamespace(id="one", target_id="sw", committed=False)
    adapter = SimpleNamespace(cad="solidworks", version="2024", sw=None)
    target = SimpleNamespace(adapter=adapter, lock=RLock())
    monkeypatch.setattr(service, "_session", lambda: session)
    monkeypatch.setattr(service, "_target", lambda key: target)
    monkeypatch.setattr(gateway, "build_checked", lambda *a, **kw: pytest.fail("unexpected native call"))
    args = service, str(file), digest(file.read_bytes()), "b"*64, "one", 7, True
    with pytest.raises(CadError, match="unlocked"):
        gateway.build(*args)
    monkeypatch.setattr(gateway, "_host", lambda *args: dict(pid=7))
    monkeypatch.setattr(gateway, "_run", lambda *args: (dict(plan_sha256="a"*64), {}))
    with pytest.raises(CadError, match="plan changed"):
        gateway.build(*args)


@pytest.mark.parametrize("model", ["FaceSlotGauge", "TrialThrustShim"])
def test_missing_printed_dimensions(model):
    spec = SimpleNamespace(kind="drawing", model=model)
    with pytest.raises(CadError):
        gateway._printed(spec, {"drawing_pdf_inspection": {"saved_hole_dimensions": {}}}, {})


def test_print_labels_require_native_id_position_and_text():
    native = [dict(ref=str(i), view="top", page=1, name="D"+str(i), anchor_mm=[12, i], text="4")
              for i in (1, 2)]
    printed = [dict(row, status="verified", printed="4") for row in reversed(native)]
    assert gateway._matched_labels(native, printed, 2)
    for change in (dict(ref="1"), dict(printed="4.1"), dict(name="D1"), dict(anchor_mm=[12, 1]),
                   dict(view="front"), dict(status="skipped")):
        assert not gateway._matched_labels(native, [printed[0] | change, printed[1]], 2)


@pytest.mark.parametrize("model,n", [("TrialThrustShim", 3), ("FaceSlotGauge", 5)])
def test_mixed_print_binding(model, n):
    spec = SimpleNamespace(kind="drawing", model=model)
    labels = [dict(ref=f"ref{i}", view="top", name=f"D{i}", text="2", page=1, anchor_mm=[i, 2])
              for i in range(n)]
    proof = [dict(x, printed=x["text"], status="verified") for x in labels]
    if n == 3:
        inspection = dict(saved_hole_dimensions=dict(pitch_labels=labels),
                          row_diameter_print_checks=proof[:2], pitch_print_checks=proof[2:])
    else:
        inspection = dict(saved_hole_dimensions=dict(ordinate_labels=labels, notch={"width_mm": 9}),
                          ordinate_print_checks=proof)
    data = dict(drawing_pdf_inspection=inspection)
    row = {}
    gateway._printed(spec, data, row)
    assert row
    proof[0]["anchor_mm"] = proof[1]["anchor_mm"]
    with pytest.raises(CadError):
        gateway._printed(spec, data, {})


def test_rehearsal_binding_and_late_source_change(project, monkeypatch):
    service, file, q = project
    session = SimpleNamespace(id="c", target_id="sw", committed=False)
    target = SimpleNamespace(adapter=SimpleNamespace(), lock=RLock())
    monkeypatch.setattr(service, "_session", lambda: session)
    monkeypatch.setattr(service, "_target", lambda key: target)
    monkeypatch.setattr(gateway, "_host", lambda *args: dict(pid=27, started=19))
    monkeypatch.setattr(service.drawing_pool, "require_document_headroom", lambda *a, **kw: None)
    steps = [dict(spec=dict(kind="drawing", model="FaceSlotGauge"), expect=dict(pdf_pages=1))]
    monkeypatch.setattr(gateway, "_run", lambda *args: (dict(plan_sha256="b"*64), dict(steps=steps)))

    def checked(svc, request, *, expected_pid, verify_step, verify_sources):
        assert expected_pid == 27 and request.rehearse and not request.dry_run
        assert verify_step is gateway._printed
        verify_sources()
        Path(q["drive"]["nut"]["part"]["file"]).write_bytes(b"changed")
        verify_sources()
        pytest.fail("changed input was accepted")

    monkeypatch.setattr(gateway, "build_checked", checked)
    with pytest.raises(CadError, match="digest changed"):
        gateway.build(service, str(file), digest(file.read_bytes()), "b"*64, "c", 27, True)
