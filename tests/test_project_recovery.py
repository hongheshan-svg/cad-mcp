from contextlib import nullcontext
import json
from pathlib import Path

import pytest
import yaml

from cadmcp.adapters.mock import MockAdapter
from cadmcp.errors import CadError
from cadmcp.gateway import drawing_pool, service
from cadmcp.gateway.project_recovery import read_header, restore_project
from project_queue_stress import jobs


@pytest.mark.parametrize("fault", ["rebind", "timeout", "changed", "edited", "unload", "saved_probe", "recovery_identity"])
def test_disconnect_at_verified_boundary(svc, monkeypatch, fault):
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    host = dict(pid=345, started=12, revision="32.5.0")
    monkeypatch.setattr(MockAdapter, "project_connection_identity", lambda self: host.copy(), raising=False)
    monkeypatch.setattr(MockAdapter, "single_project", lambda self: nullcontext(345), raising=False)
    monkeypatch.setattr(MockAdapter, "project_host_identity", lambda self: pytest.fail("lost proxy"), raising=False)
    svc.change_begin("Disconnect")
    batch = list(jobs(2))
    probes = []

    def probe(self, expected):
        assert expected == host
        probes.append(len(svc._models()))
        if fault == "edited":
            next(iter(svc._models().values())).file.write_bytes(b"changed")
        if fault in ("saved_probe", "recovery_identity"):
            raise CadError("TARGET_BUSY", "busy", details={"stage": fault})
        if fault in ("timeout", "changed"):
            raise CadError("TARGET_BUSY", "no PID registration", details={"stage": "rot_lookup"})
        return 0x80010108

    monkeypatch.setattr(MockAdapter, "reconnect_after_save", probe, raising=False)
    if fault == "unload":
        def fail(*args):
            raise RuntimeError("unconfirmed unload")
        monkeypatch.setattr(MockAdapter, "unload_generated", fail)
        with pytest.raises(RuntimeError, match="unconfirmed unload"):
            svc.drawing_pool.run(svc, batch)
        assert not probes and len(svc._models()) == 1
        return
    if fault in ("edited", "rebind"):
        monkeypatch.setattr(MockAdapter, "project_host_identity", lambda self: host.copy(), raising=False)
        with pytest.raises(CadError, match="saved model changed" if fault == "edited" else "stopped") as caught:
            svc.drawing_pool.run(svc, batch, cancelled=lambda: len(svc._models()) == 2)
        if fault == "edited":
            assert probes == [1] and len(svc._models()) == 1
        else:
            journal = json.loads(Path(caught.value.details["progress"]).read_text("utf8"))
            assert probes == [1, 2] and journal["reconnections"] == 2
        return
    busy = fault in ("saved_probe", "recovery_identity")
    with pytest.raises(CadError, match="busy or disconnected after save" if busy else "registration unavailable") as caught:
        svc.drawing_pool.run(svc, batch)
    assert probes == [1]
    details = caught.value.details
    ticket = details["project_recovery"]
    path = next(iter(svc._models().values())).file
    stamp = path.stat().st_mtime_ns
    fresh = service.CadService.from_config(None, None, str(svc.policy.workspace_root))
    header = read_header(fresh.policy, ticket)
    monkeypatch.setattr(MockAdapter, "project_host_identity", lambda self: host.copy())
    restore_project(fresh, ticket, header)
    monkeypatch.setattr(MockAdapter, "reconnect_after_save", lambda self, expected: None)
    if fault == "changed":
        host["started"] += 1
    with pytest.raises(CadError, match="identity changed" if fault == "changed" else "stopped"):
        fresh.drawing_pool.run(fresh, batch, resume=True, cancelled=lambda: len(fresh._models()) == 2)
    assert len(fresh._models()) == (1 if fault == "changed" else 2)
    assert path.stat().st_mtime_ns == stamp


@pytest.mark.parametrize("fault", [None, "part", "progress", "manifest", "snapshot", "pid", "drawing", "startup", "review"])
def test_restart_generated_queue(svc, monkeypatch, fault):
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    monkeypatch.setattr(MockAdapter, "project_host_identity", lambda self: dict(pid=345, started=12), raising=False)
    monkeypatch.setattr(MockAdapter, "single_project", lambda self: nullcontext(345), raising=False)
    svc.change_begin("Restart")
    batch = list(jobs(2))
    size = 4 if fault == "review" else 3 if fault == "drawing" else 1
    def interrupted():
        if fault == "review":
            return any(svc._session().out.glob(".review-*"))
        return len(svc._models()) == size

    old = svc._session()
    with pytest.raises(CadError, match="stopped at project boundary") as caught:
        svc.drawing_pool.run(svc, batch, cancelled=interrupted)
    details = caught.value.details
    assert "project_recovery" in details, details
    ticket = details["project_recovery"]
    original = svc._models()
    stamps = {m.file: m.file.stat().st_mtime_ns for m in original.values()}
    if fault in {"part", "progress", "manifest", "snapshot"}:
        path = {"part": next(iter(stamps)), "progress": Path(details["progress"]),
                "manifest": old.root / "recovery.jsonl", "snapshot": old.root / "snapshots/1/extra"}[fault]
        path.write_bytes(b"changed")
        with pytest.raises(CadError, match="mismatch|workspace changed"):
            read_header(svc.policy, ticket)
        return
    fresh = service.CadService.from_config(None, None, str(svc.policy.workspace_root))
    header = read_header(fresh.policy, ticket)
    if fault == "pid":
        monkeypatch.setattr(fresh._target().adapter, "project_host_identity", lambda: dict(pid=345, started=13))
        with pytest.raises(CadError, match="process changed"):
            restore_project(fresh, ticket, header)
        assert fresh.current is None
        return
    if fault == "startup":
        from cadmcp.gateway import cad_owner

        def attach(worker, *, recovery_host):
            assert worker["id"] == old.target_id and recovery_host == dict(pid=345, started=12)
            return MockAdapter()

        monkeypatch.setattr(cad_owner, "acquire", lambda *args: True)
        monkeypatch.setattr(service, "make_adapter", attach)
        config = svc.policy.workspace_root / "restart.yaml"
        config.write_text(yaml.safe_dump(dict(workspace_root=str(svc.policy.workspace_root), project_recovery=ticket,
                                              workers=[dict(id=old.target_id, adapter="solidworks"),
                                                       dict(id="other", adapter="solidworks")])), encoding="utf8")
        fresh = service.CadService.from_config(str(config))
        assert list(fresh.targets) == [old.target_id]
    else:
        restore_project(fresh, ticket, header)
    assert fresh.current == old.id and fresh._session().checkpoints == old.checkpoints
    assert fresh._models().keys() == original.keys()
    for key, model in fresh._models().items():
        assert model.measured == original[key].measured and model.regen == original[key].regen
    if fault == "review":
        assert len(fresh._models()) == 4 and fresh.drawing_pool._review is None
        return
    # The simulated writer has no native verification. Stop after rebuilding the next item.
    with pytest.raises(CadError, match="stopped at project boundary"):
        fresh.drawing_pool.run(fresh, batch, resume=True, cancelled=lambda: len(fresh._models()) > size)
    assert len(fresh._models()) == size + 1
    assert all(path.stat().st_mtime_ns == stamp for path, stamp in stamps.items())
    fresh.rollback(1)
    assert not fresh._models() and not list(old.work.iterdir())
