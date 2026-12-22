import asyncio
import base64
import hashlib
import math
from contextlib import nullcontext

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from cadmcp.gateway.step_change import compare_files
from cadmcp.learn.step_change import _replay
from cadmcp.learn.step_pair import _bounds, _read, _volume
from cadmcp.ring_plate import RingFile
from cadmcp.step_change import MaterialEdit, SpanResize, StepChange
from test_assembly_step import blank
from test_checked_build import steps
from test_guide_travel import box
from test_module_board import _write
from test_step_change import edit


def span(**kw):
    return SpanResize(**{**dict(name="Width", axis="X", station_mm=5., low_shift_mm=0.,
                                high_shift_mm=2., guard_mm=.5), **kw})


def setup(svc, body=None):
    svc.change_begin("Resize")
    work = svc._session().work
    before = _write(work/"source.step", blank() if body is None else body)
    return StepChange(basis="fixture", original=before, resizes=[span()], edits=[]), work


def test_generation_without_revision_is_not_a_match(svc, monkeypatch):
    from cadmcp.gateway import server

    plan, _ = setup(svc)
    monkeypatch.setattr(server, "_svc", svc)
    result = asyncio.run(server.mcp.call_tool("cad_compare_step_change", dict(
        request=plan.model_dump(mode="json"), export_expected=True))).structured_content
    assert result["ok"] and not result["matched"] and result["scope"] == "trial_only"
    assert not result["production_release"] and result["issues"] == ["missing_independent_revision"]
    data = base64.b64decode(result["trial"]["step_base64"])
    assert hashlib.sha256(data).hexdigest() == result["trial"]["sha256"]
    assert _bounds(_read(data))[1][0] == pytest.approx(12)
    assert result["replay"][0]["section_mm2"] == pytest.approx(18)
    assert result["bore_walls"]["unchanged"]["count"] == 1
    with pytest.raises(CadError, match="revised"):
        compare_files(svc.policy, plan, None, False)
    with pytest.raises(CadError, match="revised"):
        compare_files(svc.policy, plan.model_copy(update={"resizes": []}), None, True)


@pytest.mark.parametrize("axis", "XYZ")
def test_move_low_end_and_restore(axis):
    source = box(0, 0, 0, 10, 10, 10)
    resized, log = _replay(source, [], [span(axis=axis, low_shift_mm=2, high_shift_mm=-1)])
    j = "XYZ".index(axis)
    assert [b[j] for b in _bounds(resized)] == pytest.approx([2, 9])
    assert log[0]["volume_delta_mm3"] == pytest.approx(-300)
    restored, _ = _replay(resized, [], [span(axis=axis, low_shift_mm=-2, high_shift_mm=1)])
    assert _volume(restored) == pytest.approx(1000)


def test_hole_between_equal_sections_and_taper_are_rejected():
    source = blank(5)
    with pytest.raises(ValueError, match="Width"):
        _replay(source, [], [span(low_shift_mm=1.5, high_shift_mm=-1.5)])
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    with pytest.raises(ValueError, match="Width"):
        _replay(BRepPrimAPI_MakeCone(4, 2, 10).Shape(), [], [span(axis="Z")])


def test_hollow_profile_and_interior_wall_preserved():
    b = blank(5)
    body, log = _replay(b, [], [span(axis="Z", station_mm=1.5)])
    assert log[0]["section_mm2"] == pytest.approx(60-math.pi)
    assert _volume(body) == pytest.approx(5*(60-math.pi))


def test_bad_guards_and_duplicate_names(svc):
    plan, _ = setup(svc)
    with pytest.raises(ValidationError):
        span(high_shift_mm=0)
    with pytest.raises(ValidationError, match="duplicate"):
        StepChange(original=plan.original, basis="trial", resizes=[span()], edits=[edit("width", 2, "add")])
    with pytest.raises(ValueError, match="inside"):
        _replay(blank(), [], [span(guard_mm=5)])


def test_independent_target_and_unplanned_hole(svc):
    plan, work = setup(svc, box(0, 0, 0, 8, 6, 3))
    plan.edits = [MaterialEdit(**edit("drill", 8, "remove"))]
    after = RingFile(**_write(work/"after.step", blank(8)))
    result = compare_files(svc.policy, plan, after, True)
    assert result["matched"] and result["change_reference"] == "resized_blank"
    assert result["total_volume_delta_mm3"] == pytest.approx(36-3*math.pi)
    assert result["change"]["removed"]["volume_mm3"] == pytest.approx(3*math.pi)
    wrong = RingFile(**_write(work/"wrong.step", blank(2)))
    result = compare_files(svc.policy, plan, wrong, False)
    assert result["issues"] == ["unexpected_material", "missing_material"]
    assert result["total_volume_delta_mm3"] == pytest.approx(36-3*math.pi)


def test_checked_build_replays_resize_on_native_export(svc, monkeypatch):
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available",
                        lambda: dict(available_ram_mb=32768, available_commit_mb=32768))
    plan, _ = setup(svc, box(0, 0, 0, 8, 6, 3))
    plan.edits = [MaterialEdit(**edit("drill", 2, "remove"))]
    adapter = svc._target().adapter
    original = adapter.build_part

    def measure(*args):
        value = original(*args)
        value.measured.update(source="cad", volume_mm3=_volume(blank()), bbox_mm=[10, 6, 3])
        return value

    monkeypatch.setattr(adapter, "build_part", measure)
    for key, value in dict(export_contact_step=lambda path, cfg, dest: _write(dest, blank()),
                           single_project=lambda: nullcontext(8), project_memory=lambda pid: nullcontext(),
                           require_idle_readback=lambda: None, release_project_references=lambda pid: None).items():
        monkeypatch.setattr(adapter, key, value, raising=False)
    step = dict(steps()[0], step_change=dict(plan.model_dump(), configuration="active"))
    req = CheckedBuild(change_id=svc._session().id, steps=[step])
    assert build_checked(svc, req)["steps"][0]["step_change"]["replay"][0]["operation"] == "resize"
    req.dry_run = False
    record = build_checked(svc, req)["steps"][0]["step_change"]
    assert record["status"] == "matched" and record["resize_delta_mm3"] == pytest.approx(36)
