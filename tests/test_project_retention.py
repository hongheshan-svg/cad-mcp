import json
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway import project_retention as retention


def batch(root, number, host):
    path = root / str(number)
    (path / "work").mkdir(parents=True)
    (path / "out").mkdir()
    native = path / "work" / "Test.SLDPRT"
    native.write_bytes(b"saved")
    evidence = path / "out" / "review.json"
    evidence.write_text(json.dumps(dict(change_id=number, gates=dict(drawing_delivery=True))), encoding="utf-8")
    created = [dict(file=str(native), pid=host["pid"], sha256=_sha256(native))]
    journal = path / "project.json"
    fields = dict(change_id=number, pid=host["pid"], project="Test", target="sw", checkpoint=1)
    data = dict(**fields, completed=created, stage="complete", remaining=[], host=host,
                memory=dict(saved_cleanup=dict(attempts=2, net_change_mb=0), commit_samples=dict(
                    sw_cleanup=dict(attempts=2, net_change_mb=0),
                    initial=dict(solidworks_mb=1000 * number, solidworks_handles=200),
                    latest=dict(solidworks_mb=1000 * number + 1800, solidworks_handles=200 + number))))
    journal.write_text(json.dumps(data), encoding="utf-8")
    return dict(**fields, ok=True, progress=str(journal), created=created, review=dict(
        ok=True, evidence=str(evidence), evidence_sha256=_sha256(evidence)))


@pytest.mark.parametrize("case", ["retained", "recovered", "no_owner", "not_authorized", "changed",
                                  "same_batch", "paused", "no_cleanup", "changed_host", "missing_review",
                                  "client_only", "changed_previous"])
def test_retention_exit_needs_final_files_and_repeat_observations(tmp_path, monkeypatch, case):
    host = dict(pid=7, started="start", revision="32.5.0")
    old, new = [batch(tmp_path, n, host) for n in (1, 2)]
    monkeypatch.setattr(retention.cad_owner, "held_here", lambda: case != "no_owner")
    monkeypatch.setattr(retention.time, "sleep", lambda _: None)
    path = tmp_path / "2" / "project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if case == "paused":
        data["stage"] = "paused"
    if case == "no_cleanup":
        data["memory"]["commit_samples"]["sw_cleanup"]["attempts"] = 0
    if case == "client_only":
        del data["memory"]["commit_samples"]["sw_cleanup"]
    if case == "missing_review":
        new["review"]["evidence_sha256"] = "a" * 64
    if case == "same_batch":
        old = new
    path.write_text(json.dumps(data), encoding="utf-8")
    samples = iter([3600, 2200 if case == "recovered" else 3500])
    exits = []

    def check(expected, needed, *, required_mb, retained_mb):
        assert (required_mb, retained_mb) == (4096, 3024)
        if case == "changed_previous":
            (tmp_path / "1" / "work" / "Test.SLDPRT").write_bytes(b"modified")
        if case == "changed":
            (tmp_path / "2" / "work" / "Test.SLDPRT").write_bytes(b"modified")
        if needed({}, SimpleNamespace(sample=lambda: next(samples))):
            exits.append(expected)
        return dict(exited=bool(exits))

    adapter = SimpleNamespace(project_host_identity=lambda: {} if case == "changed_host" else host,
                              _exit_idle_desktop=check, memory_reserve_mb=4096)

    def run():
        return retention.exit_after_completed_batches(adapter, host, old, new,
                                                       authorized=case != "not_authorized", minimum_mb=1024)

    if case in {"retained", "recovered"}:
        assert run()["exited"] == (case == "retained")
    else:
        with pytest.raises(CadError):
            run()
    assert exits == ([host] if case == "retained" else [])
