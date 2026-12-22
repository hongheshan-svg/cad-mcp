from contextlib import nullcontext
from pathlib import Path
import base64
import hashlib
import math

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from cadmcp.gateway.step_change import compare_files
from cadmcp.learn.step_pair import _read, _volume
from cadmcp.ring_plate import RingFile
from cadmcp.step_change import StepChange
from test_assembly_step import blank
from test_checked_build import steps
from test_module_board import _write


def edit(name, x, operation):
    return dict(name=name, operation=operation, tool=dict(shape="cylinder", axis="Z",
                center_mm=[x, 3], diameter_mm=2, span_mm=[0, 3]))


def setup_pair(svc):
    svc.change_begin("Change")
    work = svc._session().work
    a = _write(work/"original.step", blank(2))
    b = _write(work/"revised.step", blank(8))
    plan = StepChange(original=a, basis="same frame", edits=[edit("fill", 2, "add"), edit("cut", 8, "remove")])
    return plan, RingFile(**b)


def test_equal_volume_and_bounds_cannot_hide_hole_move(svc):
    plan, revised = setup_pair(svc)
    r = compare_files(svc.policy, plan.model_copy(update={"edits": []}), revised, False)
    assert r["ok"] and not r["matched"]
    assert r["issues"] == ["unexpected_material", "missing_material"]
    assert r["change"]["volume_delta_mm3"] == pytest.approx(0, abs=1e-6)
    for key, x in (("added", 2), ("removed", 8)):
        region, = r["residual"][key]["regions"]
        assert region["volume_mm3"] == pytest.approx(3*math.pi)
        assert region["centroid_mm"] == pytest.approx([x, 3, 1.5])
    assert r["bore_walls"]["before_only"]["walls"][0]["axis"] == "Z"
    assert r["bore_walls"]["after_only"]["walls"][0]["center_mm"] == (8, 3)
    r = compare_files(svc.policy, plan, revised, True)
    assert r["matched"] and not r["production_release"] and r["added_stock_required"]
    assert r["residual"]["same_solid"] and not r["change"]["same_solid"]
    raw = base64.b64decode(r["trial"]["step_base64"])
    assert hashlib.sha256(raw).hexdigest() == r["trial"]["sha256"]
    assert _volume(_read(raw)) == pytest.approx(_volume(blank(8)))


def test_reject_empty_operation_invalid_box_and_stale_digest(svc):
    plan, revised = setup_pair(svc)
    with pytest.raises(CadError, match="digest"):
        compare_files(svc.policy, plan, revised.model_copy(update={"sha256": "0"*64}), False)
    with pytest.raises(ValidationError, match="duplicate"):
        StepChange(original=plan.original, basis="x", edits=[edit("A", 2, "add"), edit("a", 2, "remove")])
    tool = dict(shape="box", lower_mm=[-1, 1, 1], upper_mm=[0, 3, 2])
    data = dict(original=plan.original, basis="x", edits=[dict(name="trim", operation="remove", tool=tool)])
    with pytest.raises(CadError, match="empty or inconsistent"):
        compare_files(svc.policy, StepChange(**data), revised, False)
    tool["upper_mm"][0] = 1
    assert compare_files(svc.policy, StepChange(**data), revised, False)["replay"][0]["volume_delta_mm3"] == pytest.approx(-2)
    tool["upper_mm"][0] = -1
    with pytest.raises(ValidationError, match="increasing"):
        StepChange(**data)


@pytest.mark.parametrize("offset,mutate", [(8, False), (2, False), (8, "file"), (8, "readback")])
def test_checked_build_verifies_fresh_export_before_drawing(svc, monkeypatch, offset, mutate):
    # The fake export has a fixed memory budget, independent of the host running the suite.
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available",
                        lambda: dict(available_ram_mb=32768, available_commit_mb=32768))
    plan, _ = setup_pair(svc)
    session = svc._session()
    adapter = svc._target().adapter
    calls = []

    def export(path, config, dest):
        assert path.is_file() and config == "active"
        calls.append("export")
        _write(dest, blank(offset))
        if mutate == "file":
            path.write_bytes(b"intervening edit")

    build = adapter.build_part

    def measured(*args):
        result = build(*args)
        result.measured.update(source="cad", volume_mm3=_volume(blank(offset)), bbox_mm=[10, 6, 3])
        if mutate == "readback":
            result.measured.update(volume_mm3=100, bbox_mm=[10, 6, 4])
        return result

    monkeypatch.setattr(adapter, "build_part", measured)

    for key, value in dict(export_contact_step=export, single_project=lambda: nullcontext(8),
                           project_memory=lambda pid: nullcontext(), require_idle_readback=lambda: None,
                           release_project_references=lambda pid: calls.append(pid)).items():
        monkeypatch.setattr(adapter, key, value, raising=False)
    original = adapter.build_drawing

    def drawing(*args):
        calls.append("draw")
        return original(*args)

    monkeypatch.setattr(adapter, "build_drawing", drawing)
    step = dict(steps()[0], step_change=dict(plan.model_dump(), configuration="active"))
    req = CheckedBuild(change_id=session.id, steps=[step, steps()[2]])
    assert build_checked(svc, req)["steps"][0]["step_change"]["status"] == "pending_native_export"
    assert not calls
    req.dry_run = False
    if offset == 8 and not mutate:
        report = build_checked(svc, req)
        assert report["steps"][0]["step_change"]["status"] == "matched" and calls == ["export", 8, "draw"]
    else:
        with pytest.raises(CadError) as err:
            build_checked(svc, req)
        assert err.value.details["rolled_back"] and not svc._models() and calls == ["export", 8]
        assert Path(plan.original.file).is_file()
        if mutate == "readback":
            assert err.value.details["failed"]["step_change"]["issues"] == [
                "native_volume_mismatch", "native_bbox_mismatch"]
        if not mutate:
            mismatch = err.value.details["failed"]["step_change"]
            assert mismatch["status"] == "mismatch" and mismatch["residual"]["added"]["count"] == 1
    assert not list(session.root.glob(".step-revision-*"))
