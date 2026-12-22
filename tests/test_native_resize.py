import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.native_resize import learn_driver, trial_resize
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


@pytest.mark.parametrize("fault", [None, "wrong_edge", "misread"])
def test_local_slot_closure(svc, resize, fault):
    req = _notch_request(svc, resize)
    preview = asyncio.run(server.mcp.call_tool("cad_trial_native_resize", dict(
        request=req.model_dump(mode="json")))).structured_content
    assert preview["ok"] and preview["drives"][-1]["axis"] is None and not resize.output.exists()
    assert preview["replay"][-1]["volume_delta_mm3"] == pytest.approx(-3.)
    req.dry_run = False
    if fault:
        setattr(resize, fault, True)
        with pytest.raises(CadError) as exc:
            trial_resize(svc, req)
        assert exc.value.details["rolled_back"] and not resize.output.exists()
        if fault == "wrong_edge":
            assert set(exc.value.details["cause"]["issues"]) == {"unexpected_material", "missing_material"}
    else:
        result = trial_resize(svc, req)
        assert result["after"]["removed_mm3"] == pytest.approx(3.)
        assert result["after"]["status"] == "matched" and not result["production_release"]
    assert resize.native.read_bytes() == b"original"


def test_bind_local_drivers_to_material_and_full_span(svc, resize):
    from cadmcp.gateway.native_resize import plan_resize

    req = _notch_request(svc, resize)
    original = (svc._session().work/"notch.step").read_bytes()
    for update in (dict(feature_drives=[]), dict(material_edits=[]),
                   dict(feature_drives=[dict(name="d1@sketch", from_mm=1, to_mm=2)]),
                   dict(feature_drives=[dict(name="slot", from_mm=1, to_mm=1)]),
                   dict(material_edits=[dict(req.material_edits[0].model_dump(), operation="add")])):
        with pytest.raises(ValidationError):
            NativeResize(**{**req.model_dump(), **update})
    local = NativeResize(**{**req.model_dump(), "drives": [], "resizes": []})
    assert len(plan_resize(local, original)["drives"]) == 1
    assert not local.change(baseline=True).edits
    with pytest.raises(CadError, match="digest"):
        plan_resize(local, original+b" ")
    local.material_edits[0].tool.upper_mm = (10., 8., 8.)
    local.material_edits[0].tool.lower_mm = (7., -1., -1.)
    with pytest.raises(CadError, match="envelope"):
        plan_resize(local, original)


def test_driver_preflight_and_cold_revision(svc, resize):
    preview = asyncio.run(server.mcp.call_tool("cad_trial_native_resize", dict(
        request=resize.req.model_dump(mode="json")))).structured_content
    assert preview["ok"] and preview["pending_native_revision"] and not preview["applied"]
    assert preview["drives"][0]["to_mm"] == 10
    assert not resize.output.exists() and resize.captures == [resize.native.name]
    resize.req.dry_run = False
    result = trial_resize(svc, resize.req)
    assert result["applied"] and not result["pending_native_revision"] and not result["production_release"]
    assert result["after"]["status"] == "matched"
    assert result["after"]["resize_delta_mm3"] == pytest.approx(36)
    assert result["after"]["native_sha256"] == _sha256(resize.output)
    assert resize.native.read_bytes() == b"original"
    assert resize.output.name in svc._session().verified_native_edits


@pytest.mark.parametrize("fault", ["omitted", "duplicate", "wrong_target", "stale_readback", "errors", "unknown"])
def test_gateway_rejects_inconsistent_save_before_accepting_cold_shape(svc, resize, monkeypatch, fault):
    req = _notch_request(svc, resize)
    req.dry_run = False
    adapter = svc._target().adapter
    save = adapter.apply_edits

    def inconsistent(path, edits):
        result = save(path, edits)
        commands = result["saved_edit_verification"]["commands"]
        if fault == "omitted":
            commands.pop()
        elif fault == "duplicate":
            commands[1] = commands[0]
        elif fault == "wrong_target":
            commands[1].update(expected=3., actual=3.)
        elif fault == "stale_readback":
            commands[1]["actual"] = 1.
        elif fault == "errors":
            result["regen"]["errors"] = ["rebuild failed"]
        else:
            result["regen"]["status"] = "pending"
        return result

    monkeypatch.setattr(adapter, "apply_edits", inconsistent)
    response = asyncio.run(server.mcp.call_tool("cad_trial_native_resize", dict(
        request=req.model_dump(mode="json")))).structured_content
    assert not response["ok"] and response["error"]["details"]["rolled_back"]
    assert resize.captures == [resize.native.name] and not resize.output.exists()
    assert _sha256(resize.native) == req.source.sha256 and not svc._session().verified_native_edits
    assert not svc._session().edits and not any(r["op"] == "trial_native_resize" for r in svc._session().history())


@pytest.mark.parametrize("key,value", [("shift", 1), ("changed", True), ("volume_error", 1)])
def test_invalid_native_output_restores_checkpoint(svc, resize, key, value):
    setattr(resize, key, value)
    resize.req.dry_run = False
    with pytest.raises(CadError) as error:
        trial_resize(svc, resize.req)
    assert error.value.details["rolled_back"]
    if key == "shift":
        assert "unexpected_material" in error.value.details["cause"]["issues"]
    assert resize.native.read_bytes() == b"original" and not resize.output.exists()
    assert not svc._session().verified_native_edits and not svc._session().edits


@pytest.mark.parametrize("key,value", [("driven", True), ("config", "B"), ("busy", True)])
def test_preconditions(svc, resize, key, value):
    setattr(resize, key, value)
    resize.req.dry_run = False
    with pytest.raises(CadError):
        trial_resize(svc, resize.req)
    assert not resize.output.exists() and not svc._session().edits


def test_no_overwrite_or_unsupported_panel(svc, resize):
    original = resize.req.save_as
    for bad in (resize.native.name, "../bad.SLDPRT", "Z:/unsafe.SLDPRT", "x:bad.SLDPRT"):
        resize.req.save_as = bad
        with pytest.raises(CadError):
            trial_resize(svc, resize.req)
    assert not resize.captures
    resize.req.save_as = original
    resize.req.panel_k_factor = .5
    with pytest.raises(CadError, match="panel development"):
        trial_resize(svc, resize.req)
    with pytest.raises(ValidationError):
        NativeResize(**{**resize.req.model_dump(), "drives": [dict(name="D2", axis="Y")]})


def test_memory_pressure_stops_before_capture(svc, resize):
    resize.memory["available_commit_mb"] = 1
    resize.req.dry_run = False
    with pytest.raises(CadError, match="insufficient memory"):
        trial_resize(svc, resize.req)
    assert not resize.captures and not resize.output.exists()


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


def test_family_requires_more_than_one_matching_value(svc, resize):
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    tools = plan_workflow([], Library.default(), activities=["part-comparison"])["activities"]["suggested_tools"]
    assert {"cad_learn_span_driver", "cad_trial_native_resize"} <= set(tools)
    work = resize.output.parent

    def sample(n):
        return dict(native_sha256=f"{n:064x}", configuration="A",
                    step=_write(work/f"{n}.step", box(0, 0, 0, n, 6, 3)),
                    dimensions_mm={"Width": n, "Height": 6})

    variants = [dict(**sample(n), resizes=[span(high_shift_mm=n-8, station_mm=4)]) for n in (6, 10)]
    req = SpanFamily(original=sample(8), variants=variants, basis="sketch", axis="X")
    result = asyncio.run(server.mcp.call_tool("cad_learn_span_driver", dict(
        request=req.model_dump(mode="json")))).structured_content
    assert result["suggested_drive"] == {"axis": "X", "name": "Width"}
    assert result["samples"][1]["candidates"] == ["Height", "Width"]
    assert not result["native_controls_verified"]
    for row in [req.original, *req.variants]:
        row.dimensions_mm["Other"] = row.dimensions_mm["Width"]
    assert learn_driver(svc.policy, req)["issues"] == ["ambiguous_driver"]
    with pytest.raises(ValidationError, match="duplicate family"):
        SpanFamily(original=req.original, variants=variants*2, basis="sketch", axis="X")
    from test_assembly_step import blank
    from cadmcp.ring_plate import RingFile
    req.variants[1].step = RingFile(**_write(work/"wrong.step", blank(2)))
    with pytest.raises(CadError, match="differs beyond"):
        learn_driver(svc.policy, req)
