from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.adapters.solidworks.hole_faces import _register_properties
from cadmcp.changeset import _sha256
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.register_review import bind_budget, radial_fields, restore_budget
from cadmcp.register_budget import register_budget
from cadmcp.source_review import source_status
from test_register_budget import _bounds
from test_plate_register_pdf import _draft
from test_step_flange import _sample


def test_persist_and_restore_drawing_warning(tmp_path):
    draft = _draft(tmp_path)
    report = register_budget(draft, _bounds())
    bind_budget(draft, report)
    spec = PartSpec.model_validate(draft["part"])
    part = resolve_part(spec)
    props = next(o.args["properties"] for o in compile_part(spec, part) if o.op == "set_custom_properties")
    assert len(radial_fields(props)) >= 3
    assert restore_budget(props).model_dump(exclude_none=True) == report["requested"]
    assert report["input_sha256"] == props["CADMCP_RADIAL_SHA256"]
    assert "低于项目要求" in draft["drawing"]["notes"][1]
    plan = plan_part_drawing(DrawingSpec(model=part.name), part)
    assert any("低于项目要求" in note for note in plan.notes)
    assert source_status(dict(props, CADMCP_REVIEW="review_only")) == "hold"


@pytest.mark.parametrize("key", ["CADMCP_STEP_SHA256", "CADMCP_PDF_SHA256", "CADMCP_ALT_PDF_0",
                                 "CADMCP_RADIAL_0000", "CADMCP_RADIAL_SHA256", "CADMCP_REVIEW"])
def test_changed_inputs_or_sources_rejected(tmp_path, key):
    draft = _draft(tmp_path)
    bind_budget(draft, register_budget(draft, _bounds()))
    props = draft["part"]["properties"]
    props[key] = "0"*64
    with pytest.raises(ValueError):
        restore_budget(props)


def test_sw_properties_roundtrip(tmp_path):
    draft = _draft(tmp_path)
    bind_budget(draft, register_budget(draft, _bounds()))
    props = draft["part"]["properties"]
    store = {}
    mgr = Obj(GetNames=store.keys, Get6=lambda k, _: (0, store[k], store[k], True, False),
              Add3=lambda k, t, v, r: store.__setitem__(k, v) or 0)
    model = Obj(Extension=Obj(CustomPropertyManager=lambda _: mgr))
    ex = Obj(model=model, c=Obj(swCustomInfoText=30, swCustomPropertyReplaceValue=2), _k=lambda _, d: d)
    SwExecutor.op_set_custom_properties(ex, props)
    restored = _register_properties(model)
    assert restore_budget(restored) == restore_budget(props)
    mgr.Get6 = lambda k, _: (0, store[k], "changed", True, False)
    with pytest.raises(ValueError):
        _register_properties(model)
    mgr.Add3 = lambda *args: 1
    with pytest.raises(OpFailed):
        SwExecutor.op_set_custom_properties(ex, radial_fields(props))


def test_reopen_checks_native_budget_and_geometry(tmp_path, monkeypatch):
    source = tmp_path/"input.step"
    data, measurement = _sample(solid_hub=True)
    source.write_bytes(data)
    svc = CadService.from_config(None, workspace_root=tmp_path/"work")
    svc.policy.read_allow.append(tmp_path)
    args = dict(file=str(source), name="Review", expected_sha256=_sha256(source))
    svc.change_begin("BudgetCheck", target="mock-sw2024")
    draft = svc.draft_step_plate(**args, material="Q235", register_budget=_bounds())
    svc.build(PartSpec.model_validate(draft["part"]))
    model = svc._models()["Review"]
    model.spec_basis_sha256 = _sha256(model.file)
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: {"available_commit_mb": 10000})
    props = dict(model.spec.properties)
    monkeypatch.setattr(svc._target().adapter, "read_saved_plate", lambda p: dict(
        measurement, sha256=_sha256(p), configuration="Default", register_properties=props), raising=False)
    result = svc.check_step_plate(**args)
    assert result["geometry_status"] == "review_only" and result["status"] == "hold"
    assert result["register_clearance"] == draft["register_clearance"]
    props.pop("CADMCP_RADIAL_0000")
    with pytest.raises(CadError, match="saved register evidence"):
        svc.check_step_plate(**args)
    props.clear()
    with pytest.raises(CadError, match="saved register evidence"):
        svc.check_step_plate(**args)


def test_full_notes_and_incomplete_budget_with_contact(tmp_path):
    draft = _draft(tmp_path)
    notes = draft["drawing"]["notes"]
    notes.extend(f"risk {i}" for i in range(8-len(notes)))
    original = list(notes[1:])
    budget = _bounds()
    del budget["groups"]["Seats1"]
    budget["groups"]["Bores2"]["position_radial_mm"] = 1
    report = register_budget(draft, budget)
    assert report["minimum_gap_mm"] is None
    bind_budget(draft, report)
    assert len(draft["drawing"]["notes"]) == 8
    assert "可能接触" in draft["drawing"]["notes"][1]
    assert all(any(line in note for note in draft["drawing"]["notes"]) for line in original)
