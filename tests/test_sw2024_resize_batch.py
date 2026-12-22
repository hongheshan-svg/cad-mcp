import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from scripts.win import sw2024_resize as single
from scripts.win import sw2024_resize_batch as batch
from test_guide_travel import box
from test_module_board import _write
from test_sw2024_resize import desktop, environment, inputs, resize  # noqa: F401


@pytest.fixture
def variants(tmp_path, resize, inputs, monkeypatch, desktop, capsys):
    second = tmp_path / "right.json"
    right = resize.req.model_copy(deep=True)
    right.save_as = "Right.SLDPRT"
    right.resizes[0].high_shift_mm = 4
    second.write_text(right.model_dump_json(), encoding="utf-8")
    state = SimpleNamespace(args=[*inputs, "--request", str(second)], writes=[], reads=[], fail=None)

    def capture(path, cfg, dest):
        state.reads.append(path.name)
        info = desktop.inspect(path)
        width = {b"original": 8, b"10": 10, b"12": 12}[path.read_bytes()]
        info.update(bbox_mm=[width, 6, 3], volume_mm3=width*18)
        info["dimensions"][0]["value"] = width
        _write(dest, box(0, 0, 0, width, 6, 3))
        return info

    def edit(self, path, edits):
        assert path.read_bytes() == b"original"
        assert state.reads[:2] == [resize.native.name]*2
        state.writes.append((path.name, edits[0].value))
        path.write_bytes(str(int(edits[0].value)).encode())
        if path.name == state.fail:
            raise RuntimeError("connection lost")
        proof = dict(configuration="A", sha256=_sha256(path), commands=[
            dict(op=e.op, name=e.name, expected=e.value, actual=e.value) for e in edits])
        return dict(after=desktop.inspect(path), regen=dict(status="ok"), saved_edit_verification=proof)

    def invoke(*flags, ok=True):
        code = batch.main([*state.args, *flags])
        report = json.loads(capsys.readouterr().out)
        assert code == int(not ok) and report["ok"] is ok, report
        return report

    monkeypatch.setattr(desktop, "capture_resize_part", capture)
    monkeypatch.setattr(single.SolidWorksAdapter, "apply_edits", edit)
    state.invoke = invoke
    return state


def test_offline_preflight_and_no_duplicate_names(variants, environment):
    result = variants.invoke("--offline")
    assert [item["drives"][0]["to_mm"] for item in result["plans"]] == [10, 12]
    assert not environment.events and not single.WORKSPACE.exists()
    with pytest.raises(SystemExit):
        variants.invoke("--offline", "--apply")
    result = variants.invoke("--pid", "9")
    assert len(result["preflight"]) == 2 and not variants.writes
    second = Path(variants.args[-1])
    request = json.loads(second.read_text(encoding="utf-8"))
    request["save_as"] = "VARIANT.sldprt"
    second.write_text(json.dumps(request), encoding="utf-8")
    result = variants.invoke("--pid", "9", "--apply", ok=False)
    assert "duplicate" in result["error"]["message"] and not variants.writes
    assert environment.events == ["acquire", "release"]


def test_bad_second_driver_prevents_first_write(variants, environment):
    second = Path(variants.args[-1])
    request = json.loads(second.read_text(encoding="utf-8"))
    request["drives"][0]["name"] = "unknown"
    second.write_text(json.dumps(request), encoding="utf-8")
    result = variants.invoke("--pid", "9", "--apply", ok=False)
    assert result["current"] == "Right.SLDPRT" and len(result["preflight"]) == 1
    assert not variants.writes and not Path(result["batch"]).exists()
    assert environment.events == ["acquire", "release"]


def test_two_independent_variants_one_owner_and_review(variants, environment, resize):
    result = variants.invoke("--pid", "9", "--apply")
    assert result["complete"] and not result["production_release"]
    assert variants.writes == [("Variant.SLDPRT", 10), ("Right.SLDPRT", 12)]
    first, second = result["completed"]
    assert first["workspace"] != second["workspace"]
    for index, item in enumerate(result["completed"]):
        assert item["geometry_verified"] and item["files"]["before"]["native_sha256"] == resize.req.source.sha256
        assert (Path(result["batch"]) / f"{index}.verified.json").exists()
    assert variants.invoke("--offline", "--resume")["completed"] == result["completed"]
    variants.invoke("--pid", "9", "--apply", ok=False)
    assert variants.invoke("--pid", "9", "--apply", "--resume")["complete"]
    assert len(variants.writes) == 2 and environment.events == ["acquire", "release"]
    assert _sha256(resize.native) == resize.req.source.sha256


def test_completed_resume_does_not_accept_a_reused_pid(variants, environment):
    assert variants.invoke("--pid", "9", "--apply")["complete"]
    environment.stamp = environment.probe["started"] = "replacement"
    result = variants.invoke("--pid", "9", "--apply", "--resume", ok=False)
    assert not result["complete"] and "process changed" in result["error"]["message"]
    assert variants.invoke("--offline", "--resume")["records_complete"]
    assert environment.events == ["acquire", "release"] and len(variants.writes) == 2


def test_resume_checks_first_copy_and_host_then_only_writes_pending(variants, environment):
    result = variants.invoke("--pid", "9", "--apply", "--max-items", "1")
    assert not result["complete"] and len(result["preflight"]) == 2
    first, = result["completed"]
    saved = Path(first["workspace"]) / first["files"]["after"]["native"]
    saved.write_bytes(b"tampered")
    resume = ("--pid", "9", "--apply", "--resume")
    variants.invoke(*resume, ok=False)
    assert environment.events == ["acquire", "release"]
    saved.write_bytes(b"10")
    environment.stamp = environment.probe["started"] = "new"
    variants.invoke(*resume, ok=False)
    assert len(variants.writes) == 1
    environment.stamp = environment.probe["started"] = "t0"
    resumed = variants.invoke(*resume)
    assert resumed["complete"] and resumed["completed"][0] == first
    assert len(resumed["preflight"]) == 1 and len(variants.writes) == 2


def test_uncertain_write_rejects_resume_without_cad(variants, environment):
    variants.fail = "Right.SLDPRT"
    result = variants.invoke("--pid", "9", "--apply", ok=False)
    assert len(result["completed"]) == 1
    for args in (("--offline",), ("--pid", "9", "--apply")):
        resumed = variants.invoke(*args, "--resume", ok=False)
        assert "unresolved" in resumed["error"]["message"]
        assert resumed["completed"] == result["completed"]
    assert len(variants.writes) == 2 and environment.events == ["acquire", "release"]


def test_interrupted_review_rechecks_saved_receipt_without_reapplying(variants, monkeypatch):
    write = batch._write

    def interrupted(path, record):
        if path.name == "0.verified.json":
            raise OSError("marker write interrupted")
        write(path, record)

    monkeypatch.setattr(batch, "_write", interrupted)
    result = variants.invoke("--pid", "9", "--apply", ok=False)
    marker = Path(result["batch"]) / "0.verified.json"
    assert len(variants.writes) == 1 and not marker.exists()
    assert len(variants.invoke("--offline", "--resume")["completed"]) == 1
    assert not marker.exists()
    monkeypatch.setattr(batch, "_write", write)
    assert variants.invoke("--pid", "9", "--apply", "--resume")["complete"]
    assert marker.exists() and [width for _, width in variants.writes] == [10, 12]


def test_summary_never_creates_batch_or_connects_to_cad(variants, environment):
    summary = variants.invoke("--summary")
    assert not summary["complete"] and not summary["records_complete"]
    assert summary["next_unstarted"] == "Variant.SLDPRT" and summary["completed_count"] == 0
    assert [item["drives"][0]["to_mm"] for item in summary["items"]] == [10, 12]
    assert not single.WORKSPACE.exists() and not environment.events
    for flags in (("--pid", "9"), ("--resume",), ("--apply",), ("--max-items", "1")):
        with pytest.raises(SystemExit):
            variants.invoke("--summary", *flags)


def test_summary_reports_verified_prefix_and_remaining_work(variants, environment):
    applied = variants.invoke("--pid", "9", "--apply", "--max-items", "1")
    original = {f: _sha256(f) for f in single.WORKSPACE.rglob("*") if f.is_file()}
    result = variants.invoke("--summary")
    assert {f: _sha256(f) for f in single.WORKSPACE.rglob("*") if f.is_file()} == original
    assert environment.events == ["acquire", "release"] and len(variants.writes) == 1
    assert result["completed_count"] == result["verified_count"] == 1
    assert result["interrupted_count"] == 0 and result["next_unstarted"] == "Right.SLDPRT"
    assert not result["records_complete"] and "remaining_variants" in result["pending"]
    assert "workspace" not in json.dumps(result) and "batch" not in result
    saved, todo = result["items"]
    assert saved["status"] == "verified" and saved["geometry_verified"]
    for key in ("native_sha256", "step_sha256"):
        assert saved[key] == applied["completed"][0]["files"]["after"][key]
        assert key not in todo
    assert todo["status"] == "not_started"


def test_last_marker_required_for_complete_records_and_offline_never_applies(variants, environment):
    applied = variants.invoke("--pid", "9", "--apply")
    for flags in (("--summary",), ("--offline", "--resume")):
        result = variants.invoke(*flags)
        assert result["records_complete"] and not result["complete"] and not result["production_release"]
    assert not result["assembly_verified"]
    marker = Path(applied["batch"]) / "1.verified.json"
    marker.unlink()
    summary = variants.invoke("--summary", ok=False)
    assert summary["items"][1]["status"] == "missing_verification_marker"
    assert summary["completed_count"] == 2 and summary["verified_count"] == 1
    assert summary["interrupted_count"] == 1 and summary["next_unstarted"] is None
    assert not summary["records_complete"] and "inspect_interruption" in summary["pending"]
    reviewed = variants.invoke("--offline", "--resume")
    assert not reviewed["complete"] and not reviewed["records_complete"]
    assert not marker.exists() and len(variants.writes) == 2 and environment.events == ["acquire", "release"]
    assert variants.invoke("--pid", "9", "--apply", "--resume")["complete"]
    assert marker.exists() and len(variants.writes) == 2


def test_summary_does_not_replay_interrupted_native_write(variants, environment):
    variants.fail = "Variant.SLDPRT"
    variants.invoke("--pid", "9", "--apply", ok=False)
    result = variants.invoke("--summary", ok=False)
    assert result["items"][0]["status"] == "interrupted" and result["interrupted_count"] == 1
    assert result["completed_count"] == 0 and result["next_unstarted"] == "Right.SLDPRT"
    assert not result["complete"] and not result["records_complete"]
    assert len(variants.writes) == 1 and environment.events == ["acquire", "release"]


def test_summary_revalidates_saved_copy_and_header(variants, environment):
    applied = variants.invoke("--pid", "9", "--apply")
    first = applied["completed"][0]
    (Path(first["workspace"]) / "review" / "after.step").write_bytes(b"bad")
    summary = variants.invoke("--summary", ok=False)
    assert summary["verified_count"] == 1 and summary["items"][0]["status"] == "interrupted"
    assert "step_sha256" not in summary["items"][0] and not summary["records_complete"]
    header = Path(applied["batch"]) / "batch.json"
    data = json.loads(header.read_text(encoding="utf-8"))
    data["host"] = None
    header.write_text(json.dumps(data), encoding="utf-8")
    invalid = variants.invoke("--summary", ok=False)
    assert not invalid["records_complete"] and "batch" not in invalid
    assert len(variants.writes) == 2 and environment.events == ["acquire", "release"]


def test_legacy_span_only_requests_and_receipts(variants, environment):
    def remove_optional(payload):
        for key in ("feature_drives", "material_edits"):
            payload.pop(key, None)

    for index, flag in enumerate(variants.args):
        if flag != "--request":
            continue
        path = Path(variants.args[index+1])
        data = json.loads(path.read_text(encoding="utf-8"))
        remove_optional(data.get("request", data))
        path.write_text(json.dumps(data), encoding="utf-8")
    applied = variants.invoke("--pid", "9", "--apply")
    root = Path(applied["batch"])
    header = json.loads((root / "batch.json").read_text(encoding="utf-8"))
    for index, saved in enumerate(applied["completed"]):
        remove_optional(header["plan"]["requests"][index])
        path = Path(saved["workspace"]) / "resize-result.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        remove_optional(data["request"])
        path.write_text(json.dumps(data), encoding="utf-8")
        saved["receipt_sha256"] = _sha256(path)
        (root / f"{index}.verified.json").write_text(json.dumps(saved), encoding="utf-8")
    (root / "batch.json").write_text(json.dumps(header), encoding="utf-8")
    assert variants.invoke("--summary")["records_complete"]
    assert variants.invoke("--offline", "--resume")["completed"] == applied["completed"]
    assert environment.events == ["acquire", "release"] and len(variants.writes) == 2


def _pocket(width, depth, offset=1):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    body = box(0, 0, 0, width, 6, 3)
    return BRepAlgoAPI_Cut(body, box(offset, 2, 3-depth, 2, 2, depth+1)).Shape()


@pytest.fixture
def pocket_trial(inputs, desktop, resize, monkeypatch, capsys):
    state = SimpleNamespace(width=10, depth=2)
    original = _write(Path(resize.req.original.file), _pocket(8, 1))
    data = resize.req.model_dump(mode="json")
    data.update(original=original, feature_drives=[dict(name="D1@Pocket", from_mm=1, to_mm=2)],
                material_edits=[dict(name="deepen", operation="remove",
                                     tool=dict(shape="box", lower_mm=[1, 2, 1], upper_mm=[3, 4, 2]))])
    inspect = desktop.inspect

    def measured(path):
        info = inspect(path)
        width, depth = (8, 1) if path.read_bytes() == b"original" else (state.width, state.depth)
        info.update(bbox_mm=[width, 6, 3], volume_mm3=width*18-depth*4)
        info["dimensions"][0]["value"] = width
        info["dimensions"].append(dict(name="D1@Pocket", unit="mm", value=depth, driven=False))
        return info

    def capture(path, cfg, dest):
        info = measured(path)
        _write(dest, _pocket(info["bbox_mm"][0], info["dimensions"][-1]["value"]))
        return info

    def call(*flags, review=False, ok=True):
        Path(inputs[1]).write_text(json.dumps(data), encoding="utf-8")
        code = (single if review else batch).main([*inputs, *flags])
        result = json.loads(capsys.readouterr().out)
        assert result["ok"] is ok and code == int(not ok), result
        return result

    monkeypatch.setattr(desktop, "inspect", measured)
    monkeypatch.setattr(desktop, "capture_resize_part", capture)
    state.call, state.data = call, data
    return state


@pytest.mark.parametrize("local_only", [False, True])
def test_pocket_and_span_commands_reviewed_together(pocket_trial, local_only, environment):
    trial = pocket_trial
    if local_only:
        trial.width = 8
        trial.data.update(drives=[], resizes=[])
    plan, = trial.call("--offline")["plans"]
    assert [d["axis"] for d in plan["drives"]] == ([None] if local_only else ["X", None])
    applied = trial.call("--pid", "9", "--apply")
    workspace = applied["completed"][0]["workspace"]
    review = trial.call("--review", workspace, review=True)
    item, = trial.call("--summary")["items"]
    assert item["drives"] == review["drives"]
    assert item["drives"][-1] == dict(axis=None, name="D1@Pocket", from_mm=1, to_mm=2, saved_mm=2)
    assert item["material_edits"] == review["material_edits"] == ["deepen"]
    assert item["removed_mm3"] == pytest.approx(4) and not review["native_verified"]
    assert environment.events == ["acquire", "release"]


def test_feature_receipt_rejects_missing_commands_and_equal_volume_misplacement(pocket_trial, environment):
    trial = pocket_trial
    applied = trial.call("--pid", "9", "--apply")
    root = Path(applied["completed"][0]["workspace"])
    receipt = root / "resize-result.json"
    saved = receipt.read_bytes()
    for error in ("missing", "wrong", "old_request", "wrong_axis", "volume", "shifted"):
        data = json.loads(saved)
        commands = data["saved_edit_verification"]["commands"]
        if error == "missing":
            commands.pop()
        elif error == "wrong":
            commands[-1]["actual"] = 1
        elif error == "old_request":
            del data["request"]["feature_drives"]
        elif error == "wrong_axis":
            data["drives"][-1]["axis"] = "Z"
        elif error == "volume":
            data["after"]["removed_mm3"] = 0
        else:
            step = root / "review" / "after.step"
            _write(step, _pocket(10, 2, offset=2))
            data["files"]["after"]["step_sha256"] = data["after"]["revised_sha256"] = _sha256(step)
        receipt.write_text(json.dumps(data), encoding="utf-8")
        result = trial.call("--review", str(root), review=True, ok=False)
        if error == "shifted":
            assert "geometry" in result["error"]["message"]
    summary = trial.call("--summary", ok=False)
    assert summary["verified_count"] == 0 and not summary["records_complete"]
    assert "saved_mm" not in summary["items"][0]["drives"][-1]
    assert environment.events == ["acquire", "release"]


def test_skipped_feature_on_cold_readback_is_not_a_completed_variant(pocket_trial, environment):
    pocket_trial.depth = 1
    result = pocket_trial.call("--pid", "9", "--apply", ok=False)
    assert result["error"]["details"]["rolled_back"] and not result["completed"]
    summary = pocket_trial.call("--summary", ok=False)
    assert not summary["records_complete"] and summary["items"][0]["status"] == "interrupted"
    assert environment.events == ["acquire", "release"]
