from pathlib import Path
import json

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError, CHECKS_NOT_PASSED
from cadmcp.gateway import release_gates
from cadmcp.gateway import drawing_pool, server
from cadmcp.gateway.part_recovery import restore_part
from cadmcp.gateway.service import CadService
from cadmcp.ir import DrawingSpec, PartSpec


def sample():
    return PartSpec(name="Fixture", title="试件", part_no="P1", material="AL6061",
                    parameters={"Length": 80}, base=dict(type="extrude", thickness=10,
                    profile=dict(shape="rect", width="Length", height=40)))


@pytest.fixture
def transfer(svc, monkeypatch):
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    svc.change_begin("T")
    adapter = svc._target().adapter
    monkeypatch.setattr(adapter, "tracks_native_specs", True)
    build = adapter.build_part
    measured = dict(source="cad", mass_kg=.0864, bbox_mm=[80., 40., 10.], volume_mm3=32000., material="6061",
                    override_mass=False)

    def record(*args):
        native = build(*args)
        native.measured = measured.copy()
        return native

    monkeypatch.setattr(adapter, "build_part", record)
    result = svc.build(sample())
    ticket = result["part_recovery"]
    old = Path(result["file"])
    new = CadService.from_config(None, None, str(svc.policy.workspace_root))
    new.change_begin("T", existing="new")
    fresh = new._target().adapter
    monkeypatch.setattr(fresh, "tracks_native_specs", True)
    monkeypatch.setattr(fresh, "build_part", lambda *_: pytest.fail("part was regenerated"))
    calls = []

    def cold(file, refs):
        assert file.parent == new._session().work and file != old and not refs
        calls.append(file)
        return dict(measured, kind="part", file=str(file))

    monkeypatch.setattr(fresh, "read_cold_native", cold)
    return new, old, ticket, measured, calls


def test_restore_part_cross_process_and_continue_drawing(transfer, monkeypatch):
    new, old, ticket, _, calls = transfer
    monkeypatch.setattr(server, "_svc", new)
    result = server.cad_restore_part(**ticket)
    assert result["ok"], result
    part = new._models()["Fixture"]
    assert not result["restored_from"]["rebuilt"]
    assert calls == [part.file]
    assert _sha256(old) == part.spec_basis_sha256 == _sha256(part.file)
    assert not part.file.samefile(old) and part.spec == sample()
    # 恢复的规格是平台写出的文件，不因此多要一次签署
    assert release_gates._other_files(new, new._session(), new._target().adapter) == []
    assert new.build(DrawingSpec(model="Fixture", name="Proof"))["rules"]["passed"]
    assert new.validate()["gates"]["every_part_has_drawing"]
    with pytest.raises(CadError, match="name already"):
        restore_part(new, **ticket)
    assert calls == [part.file] and _sha256(part.file) == _sha256(old)


@pytest.mark.parametrize("fault", ["receipt", "traversal", "manifest", "spec", "part", "project",
                                   "version", "redirect", "collision", "pressure"])
def test_reject_before_cad(transfer, fault, monkeypatch):
    new, old, ticket, _, calls = transfer
    if fault == "receipt":
        ticket["sha256"] = "0"*64
    elif fault == "traversal":
        ticket["change_id"] = "../"+ticket["change_id"]
    elif fault == "manifest":
        (old.parent.parent/("part-"+ticket["sha256"]+".json")).write_bytes(b"{}")
    elif fault == "spec":
        sidecar = old.with_suffix(".spec.json")
        data = json.loads(sidecar.read_bytes())
        data["parameters"]["Length"] = 79
        sidecar.write_text(json.dumps(data), encoding="utf-8")
    elif fault == "part":
        old.write_bytes(b"changed")
    elif fault == "project":
        new.change_begin("Another")
    elif fault == "version":
        monkeypatch.setattr(new._target().adapter, "version", "2026")
    elif fault == "redirect":
        copy = old.with_suffix(".original")
        old.rename(copy)
        old.hardlink_to(copy)
    elif fault == "collision":
        (new._session().work/old.name.lower()).write_bytes(b"existing")
    elif fault == "pressure":
        monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=512))
    with pytest.raises(CadError, match="insufficient memory" if fault == "pressure" else None):
        restore_part(new, **ticket)
    assert not calls and not new._models()
    assert [f.read_bytes() for f in new._session().work.iterdir()] == ([b"existing"] if fault == "collision" else [])


@pytest.mark.parametrize("fault", ["mass", "volume", "material", "bbox", "source", "path", "mutated", "failed", "override"])
def test_failed_native_read_leaves_no_registered_or_partial_model(transfer, fault, monkeypatch):
    new, old, ticket, measured, calls = transfer
    adapter = new._target().adapter
    read = adapter.read_cold_native

    def bad(file, refs):
        out = read(file, refs)
        if fault == "mutated":
            file.write_bytes(b"changed")
        elif fault == "failed":
            raise CadError(CHECKS_NOT_PASSED, "reference found")
        else:
            out.update(dict(mass=dict(mass_kg=.09), volume=dict(volume_mm3=32001), material=dict(material="other"),
                            bbox=dict(bbox_mm=[80, 40, 11]), source=dict(source="estimate"),
                            path=dict(file=str(old)), override=dict(override_mass=True))[fault])
        return out

    digest = _sha256(old)
    monkeypatch.setattr(adapter, "read_cold_native", bad)
    with pytest.raises(CadError):
        restore_part(new, **ticket)
    assert len(calls) == 1 and not new._models() and not list(new._session().work.iterdir())
    assert digest == _sha256(old)
    monkeypatch.setattr(adapter, "read_cold_native", read)
    assert restore_part(new, **ticket)["ok"]


def test_estimates_not_resumable(svc):
    svc.change_begin("T", existing="new")
    assert "part_recovery" not in svc.build(sample())
