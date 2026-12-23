import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.native_resize import learn_driver
from cadmcp.native_resize import NativeResize, SpanFamily
from test_guide_travel import box
from test_module_board import _write
from test_span_resize import span


@pytest.fixture
def resize(svc, monkeypatch):
    pytest.importorskip("OCP")
    svc.change_begin("Resize")
    session = svc._session()
    native = session.work/"Plate.SLDPRT"
    native.write_bytes(b"original")
    output = session.work/"Variant.SLDPRT"
    ref = _write(session.work/"old.step", box(0, 0, 0, 8, 6, 3))
    req = NativeResize(change_id=session.id, basis="fixture", configuration="A",
                       source=dict(file=native.name, sha256=_sha256(native)), original=ref,
                       drives=[dict(name="D1@Sketch", axis="X")], resizes=[span()], save_as=output.name)
    state = SimpleNamespace(req=req, native=native, output=output, captures=[], shift=0, driven=False,
                            changed=False, config="A", busy=False, volume_error=0,
                            notch=False, wrong_edge=False, misread=False)
    adapter = svc._target().adapter

    def inspect(path):
        length = 8 if path.read_bytes() == b"original" else 10
        dim = dict(name="D1@Sketch", unit="mm", value=length, driven=state.driven)
        dims, volume = [dim], length*18
        if state.notch:
            width = 1 if length == 8 else 2
            volume -= 3*width
            dims.append(dict(name="D1@Slot", unit="mm", value=1 if state.misread else width, driven=False))
        return dict(kind="part", dimensions=dims, configuration=state.config, material="steel",
                    source="cad", volume_mm3=volume, bbox_mm=[length, 6, 3])

    def capture(path, cfg, dest):
        state.captures.append(path.name)
        info = inspect(path)
        dx = 0 if path == native else state.shift
        shape = box(dx, 0, 0, dx+info["bbox_mm"][0], 6, 3)
        if state.notch:
            shape = _cut_slot(shape, path == output, state.wrong_edge)
        _write(dest, shape)
        if path == output:
            info["volume_mm3"] += state.volume_error
            if state.changed:
                path.write_bytes(b"unexpected")
        return info

    def apply(path, edits):
        assert path == output and path.read_bytes() == b"original"
        assert len(edits) == 1+state.notch and edits[0].name == "D1@Sketch" and edits[0].value == 10
        if state.notch:
            assert edits[1].name == "D1@Slot" and edits[1].value == 2
        path.write_bytes(b"revised")
        proof = dict(configuration="A", sha256=_sha256(path), commands=[
            dict(op=e.op, name=e.name, expected=e.value, actual=e.value) for e in edits])
        return dict(after=inspect(path), regen=dict(status="ok"), saved_edit_verification=proof)

    def idle():
        if state.busy:
            raise CadError("busy", "busy")

    monkeypatch.setattr(server, "_svc", svc)
    state.memory = dict(available_ram_mb=32768, available_commit_mb=32768)
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: state.memory.copy())
    for key, value in dict(cad="solidworks", ext=dict(part=".sldprt", assembly=".sldasm", drawing=".slddrw"),
                           capture_resize_part=capture, single_project=lambda: nullcontext(9),
                           project_memory=lambda pid: nullcontext(), release_project_references=lambda pid: None,
                           require_idle_readback=idle, inspect=inspect, apply_edits=apply,
                           references=lambda *a, **kw: None).items():
        monkeypatch.setattr(adapter, key, value, raising=False)
    return state


def _cut_slot(body, wider, wrong_edge=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.channel_export import _solid

    cutter = box(1. if wider and wrong_edge else 2., 2., -1., 2. if wider else 1., 1., 5.)
    return _solid(BRepAlgoAPI_Cut(body, cutter).Shape())


def _notch_request(svc, state):
    state.notch = True
    before = _write(svc._session().work/"notch.step", _cut_slot(box(0, 0, 0, 8, 6, 3), False))
    return NativeResize(**{**state.req.model_dump(), "original": before,
        "feature_drives": [dict(name="D1@Slot", from_mm=1., to_mm=2.)],
        "material_edits": [dict(name="clearance", operation="remove",
            tool=dict(shape="box", lower_mm=[2., 2., -1.], upper_mm=[4., 3., 4.]))]})


def test_resize_adapter_requires_clean_and_standalone(tmp_path):
    from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter

    adapter = object.__new__(SolidWorksAdapter)
    ext = SimpleNamespace(ListExternalFileReferencesCount=lambda: 0)
    config = SimpleNamespace(Name="Default")
    model = SimpleNamespace(GetType=lambda: 1, Extension=ext,
                            ConfigurationManager=SimpleNamespace(ActiveConfiguration=config),
                            GetSaveFlag=lambda: False, ListAuxiliaryExternalFileReferencesCount=lambda: 0)
    executor = SimpleNamespace(model=model, readback={})
    executor.op_inspect = lambda: executor.readback.update(inspect=[{"kind": "part"}])
    adapter.constants = SimpleNamespace(swDocPART=1)
    adapter.require_idle_readback = lambda *a: None
    adapter.saved_model_links = lambda path: []
    adapter._close_opened_documents = nullcontext
    adapter._native_document = lambda *a, **kw: nullcontext(executor)
    path, out = tmp_path/"original.SLDPRT", tmp_path/"model.step"
    adapter._export_document = lambda *a, **kw: None
    assert adapter.capture_resize_part(path, "Default", out) == dict(kind="part", source="cad")
    with pytest.raises(CadError):
        adapter.capture_resize_part(path, "Other", out)
    ext.ListExternalFileReferencesCount = lambda: 1
    with pytest.raises(CadError):
        adapter.capture_resize_part(path, "Default", out)
    ext.ListExternalFileReferencesCount = lambda: 0
    adapter._export_document = lambda *a, **kw: setattr(model, "GetSaveFlag", lambda: True)
    with pytest.raises(CadError):
        adapter.capture_resize_part(path, "Default", out)
