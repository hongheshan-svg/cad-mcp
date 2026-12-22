import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from scripts.win import sw2024_resize as cli
from test_native_resize import resize  # noqa: F401


@pytest.fixture
def environment(tmp_path, monkeypatch):
    state = SimpleNamespace(
        processes={9: "sldworks.exe"}, lock="unlocked", stamp="t0", memory=16384,
        probe=dict(ok=True, pid=9, observed_pid=9, started="t0", desktop_lock="unlocked",
                   documents=0, command_in_progress=False, revision="32.5.0"),
        events=[], owner=True,
    )
    monkeypatch.setattr(cli, "WORKSPACE", tmp_path.resolve() / "trial")
    monkeypatch.setattr(cli, "cad_processes", lambda: state.processes)
    monkeypatch.setattr(cli, "_desktop_lock_state", lambda pid: state.lock)
    monkeypatch.setattr(cli, "_desktop_started", lambda pid: state.stamp)
    monkeypatch.setattr(cli, "probe_existing", lambda version: state.probe)
    monkeypatch.setattr("cadmcp.adapters.solidworks.memory.available_memory_mb",
                        lambda: dict(available_ram_mb=16384, available_commit_mb=state.memory))
    monkeypatch.setattr(cli.cad_owner, "held_here", lambda: False)
    monkeypatch.setattr(cli.cad_owner, "acquire", lambda mode: state.events.append("acquire") or state.owner)
    monkeypatch.setattr(cli.cad_owner, "release", lambda: state.events.append("release"))
    monkeypatch.setattr(cli.SolidWorksAdapter, "__init__", lambda *a, **kw: pytest.fail("real CAD access"))
    return state


@pytest.mark.parametrize("patch", [
    dict(processes={}), dict(processes={9: "sldworks.exe", 7: "sldworks.exe"}),
    dict(lock="locked"), dict(lock="unknown"), dict(memory=100), dict(stamp="replacement"),
    dict(probe={"ok": False}),
])
def test_refuses_unsafe_desktop(environment, patch):
    vars(environment).update(patch)
    with pytest.raises(CadError):
        cli._identity(9)


@pytest.mark.parametrize("patch", [
    dict(observed_pid=8), dict(revision="33.0.0"), dict(documents=1), dict(command_in_progress=True),
])
def test_refuses_wrong_or_busy_instance(environment, patch):
    environment.probe.update(patch)
    with pytest.raises(CadError):
        cli._identity(9)


def test_attach_only_and_recheck_before_write(environment, monkeypatch):
    host = cli._identity(9)
    calls = []
    monkeypatch.setattr(cli.SolidWorksAdapter, "__init__",
                        lambda self, version, *, recovery_host: calls.append((version, recovery_host)))
    desktop = cli.TrialDesktop(host)
    assert calls == [("2024", host)]
    environment.stamp = "new"
    with pytest.raises(CadError, match="process changed"):
        desktop.apply_edits(None, [])


def test_write_requires_distinct_unchanged_copy(environment, monkeypatch, tmp_path):
    desktop = object.__new__(cli.TrialDesktop)
    desktop.require_idle_readback = lambda: None
    desktop.source = tmp_path.resolve() / "Source.SLDPRT"
    desktop.output = tmp_path.resolve() / "Trial.SLDPRT"
    desktop.source.write_bytes(b"part")
    desktop.output.write_bytes(b"part")
    desktop.source_digest = _sha256(desktop.source)
    monkeypatch.setattr(cli.SolidWorksAdapter, "apply_edits", lambda self, path, edits: path)
    assert desktop.apply_edits(desktop.output, []) == desktop.output
    with pytest.raises(CadError):
        desktop.apply_edits(desktop.source, [])
    desktop.source.write_bytes(b"changed")
    with pytest.raises(CadError):
        desktop.apply_edits(desktop.output, [])


@pytest.fixture
def inputs(tmp_path, resize, environment):
    draft = tmp_path / "request.json"
    resize.req.dry_run = False
    draft.write_text(json.dumps(dict(request=resize.req.model_dump(mode="json"))), encoding="utf-8")
    return ["--request", str(draft), "--source", str(resize.native)]


def test_offline_and_digest_checks(inputs, resize, environment, capsys):
    assert cli.main([*inputs, "--offline"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert not report["native_verified"] and report["drives"][0]["to_mm"] == 10
    with pytest.raises(SystemExit):
        cli.main([*inputs, "--offline", "--apply"])
    for source in (resize.native, Path(resize.req.original.file)):
        old = source.read_bytes()
        source.write_bytes(b"mismatch")
        assert cli.main([*inputs, "--pid", "9", "--apply"]) == 1
        assert "digest" in json.loads(capsys.readouterr().out)["error"]["message"]
        source.write_bytes(old)
    assert not environment.events and not cli.WORKSPACE.exists()


@pytest.fixture
def desktop(resize, svc, monkeypatch):
    adapter = svc._target().adapter

    def attach(self, version, *, recovery_host):
        self.version = version
        self.ext = adapter.ext
        self.revision = recovery_host["revision"]
        self.sw = SimpleNamespace(GetDocuments=lambda: ())
        self._project_pid = recovery_host["pid"]
        for name in ("single_project", "project_memory", "release_project_references",
                     "inspect", "require_idle_readback", "references", "unload_for_rollback"):
            setattr(self, name, getattr(adapter, name))

    monkeypatch.setattr(cli.SolidWorksAdapter, "__init__", attach)
    monkeypatch.setattr(cli.SolidWorksAdapter, "capture_resize_part",
                        lambda self, *args: adapter.capture_resize_part(*args))

    def apply_copy(self, path, edits):
        assert path.is_relative_to(cli.WORKSPACE) and path.name == resize.output.name
        assert _sha256(path) == resize.req.source.sha256
        path.write_bytes(b"revised")
        proof = dict(configuration="A", sha256=_sha256(path), commands=[
            dict(op=e.op, name=e.name, expected=e.value, actual=e.value) for e in edits])
        return dict(after=adapter.inspect(path), regen=dict(status="ok"), saved_edit_verification=proof)

    monkeypatch.setattr(cli.SolidWorksAdapter, "apply_edits", apply_copy)
    return adapter


@pytest.mark.parametrize("apply", [False, True])
def test_trial_in_fresh_change_only(inputs, environment, resize, desktop, capsys, apply):
    assert cli.main([*inputs, "--pid", "9", *(["--apply"] if apply else [])]) == 0
    result = json.loads(capsys.readouterr().out)
    root = Path(result["workspace"])
    assert root.parent == cli.WORKSPACE and root.name != resize.req.change_id
    assert json.loads((root / "resize-result.json").read_text(encoding="utf-8")) == result
    assert result["applied"] is apply and result["dry_run"] is not apply
    assert result["idle_after"] and result["inputs_unchanged"]
    assert (root / "work" / resize.req.save_as).exists() is apply
    assert (root / "review").exists() is apply
    if not apply:
        assert cli.main([*inputs, "--review", str(root)]) == 1
        assert not json.loads(capsys.readouterr().out)["ok"]
    if apply:
        assert resize.captures == [resize.native.name, resize.output.name]
        for key in ("before", "after"):
            step = root / result["files"][key]["step"]
            assert _sha256(step) == result[key]["revised_sha256"]
        assert cli.main([*inputs, "--review", str(root)]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["geometry_verified"] and not report["native_verified"] and not report["applied"]
        assert report["files"] == result["files"]
        with pytest.raises(SystemExit):
            cli.main([*inputs, "--review", str(root), "--apply"])
    assert _sha256(resize.native) == resize.req.source.sha256
    assert environment.events == ["acquire", "release"]


def test_wrong_capture_pid_refuses_even_preflight(inputs, environment, resize, desktop, monkeypatch, capsys):
    # Simulate a mismatch between the probed desktop and the pinned project.
    original_attach = cli.SolidWorksAdapter.__init__

    def mismatched(self, version, *, recovery_host):
        original_attach(self, version, recovery_host=recovery_host)
        self._project_pid = 8

    monkeypatch.setattr(cli.SolidWorksAdapter, "__init__", mismatched)
    assert cli.main([*inputs, "--pid", "9"]) == 1
    assert "capture host" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert not resize.captures and environment.events == ["acquire", "release"]


def test_lock_failure_and_probe_failure(inputs, environment):
    environment.owner = False
    assert cli.main([*inputs, "--pid", "9"]) == 1
    assert environment.events == ["acquire"]
    environment.owner = True
    environment.lock = "locked"
    assert cli.main([*inputs, "--pid", "9"]) == 1
    assert environment.events == ["acquire", "acquire", "release"]
    assert not cli.WORKSPACE.exists()


def test_review_rechecks_digests_and_geometry(inputs, environment, desktop, capsys):
    from test_guide_travel import box
    from test_module_board import _write

    assert cli.main([*inputs, "--pid", "9", "--apply"]) == 0
    result = json.loads(capsys.readouterr().out)
    root = Path(result["workspace"])
    review = [*inputs, "--review", str(root)]
    for entry in result["files"].values():
        for key in ("native", "step"):
            path = root / entry[key]
            original = path.read_bytes()
            path.write_bytes(b"unexpected")
            assert cli.main(review) == 1
            assert not json.loads(capsys.readouterr().out)["ok"]
            path.write_bytes(original)

    # A shifted solid with the expected volume and an updated digest still fails.
    step = root / "review" / "after.step"
    _write(step, box(1, 0, 0, 11, 6, 3))
    result["files"]["after"]["step_sha256"] = result["after"]["revised_sha256"] = _sha256(step)
    (root / "resize-result.json").write_text(json.dumps(result), encoding="utf-8")
    assert cli.main(review) == 1
    assert "geometry" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert environment.events == ["acquire", "release"]


def test_review_step_collision_rolls_back_new_part(inputs, environment, resize, desktop, monkeypatch, capsys):
    capture = desktop.capture_resize_part

    def occupied(path, cfg, dest):
        if path.name == resize.output.name:
            (dest.parent.parent / "review" / "after.step").write_bytes(b"occupied")
        return capture(path, cfg, dest)

    monkeypatch.setattr(desktop, "capture_resize_part", occupied)
    assert cli.main([*inputs, "--pid", "9", "--apply"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["details"]["rolled_back"]
    root, = cli.WORKSPACE.iterdir()
    assert (root / "review" / "after.step").read_bytes() == b"occupied"
    assert not (root / "resize-result.json").exists() and not (root / "work" / resize.output.name).exists()
    assert _sha256(resize.native) == resize.req.source.sha256
    assert environment.events == ["acquire", "release"]


def test_review_requires_real_saved_dimension_readings(inputs, environment, desktop, capsys):
    assert cli.main([*inputs, "--pid", "9", "--apply"]) == 0
    result = json.loads(capsys.readouterr().out)
    root = Path(result["workspace"])
    receipt = root / "resize-result.json"
    proof = result["saved_edit_verification"]
    original, = proof["commands"]
    for commands in ([], [dict(original, actual=11)], [dict(original, expected=11)],
                     [dict(original, name="wrong")], [dict(original, actual=True)], [original, original]):
        proof["commands"] = commands
        receipt.write_text(json.dumps(result), encoding="utf-8")
        assert cli.main([*inputs, "--review", str(root)]) == 1
        assert "dimension" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert environment.events == ["acquire", "release"]


def test_review_does_not_discard_rebuild_errors(inputs, desktop, capsys):
    assert cli.main([*inputs, "--pid", "9", "--apply"]) == 0
    result = json.loads(capsys.readouterr().out)
    root = Path(result["workspace"])
    result["regen"].update(status="warnings", errors=["rebuild failed"])
    (root / "resize-result.json").write_text(json.dumps(result), encoding="utf-8")
    assert cli.main([*inputs, "--review", str(root)]) == 1
    assert "regeneration" in json.loads(capsys.readouterr().out)["error"]["message"]


def test_standalone_review_requires_recorded_sw2024_identity(inputs, environment, desktop, capsys):
    assert cli.main([*inputs, "--pid", "9", "--apply"]) == 0
    result = json.loads(capsys.readouterr().out)
    root = Path(result["workspace"])
    host = result["host"]
    for invalid in (None, dict(host, revision="33.0.0"), dict(host, started=""), dict(host, pid=True)):
        result["host"] = invalid
        (root / "resize-result.json").write_text(json.dumps(result), encoding="utf-8")
        assert cli.main([*inputs, "--review", str(root)]) == 1
        assert "host" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert environment.events == ["acquire", "release"]
