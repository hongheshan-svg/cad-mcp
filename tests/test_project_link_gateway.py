"""Project edits through registered, nested assemblies on the mock CAD adapter."""

import anyio
import pytest

from cadmcp.errors import SPEC_INVALID, CadError
from cadmcp.gateway.server import init
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec


def _link(source, parameter, target, driven):
    return {"target": {"model": target, "parameter": driven},
            "inputs": {"h": {"model": source, "parameter": parameter}}, "expression": "h"}


def _specs():
    plate = PartSpec(name="Plate", part_no="P01", title="板", material="AL6061", surface_treatment="无",
                     parameters={"Stock": 6, "Net": "Stock-1"},
                     base=dict(type="extrude", thickness="Net", profile=dict(shape="rect", width=90, height=35)))
    carrier = AssemblySpec(name="Carrier", part_no="A01", title="支架", parameters={"Rise": 8, "Required": "Rise-2"},
                           components=[dict(id="plate", source="part:Plate")],
                           parameter_links=[_link("Carrier", "Required", "Plate", "Stock")])
    line = AssemblySpec(name="Line", part_no="A02", title="总装", parameters={"Nominal": 10, "Lift": "Nominal-2"},
                        components=[dict(id="carrier", source="asm:Carrier")],
                        parameter_links=[_link("Line", "Lift", "Carrier", "Rise")])
    return plate, carrier, line


def _project(svc):
    svc.change_begin("Linked", target="mock-sw2024")
    for spec in _specs():
        svc.build(spec)
    for name in ("Plate", "Carrier", "Line"):
        svc.build(DrawingSpec(model=name))


def _snapshot(svc):
    return ({k: svc.get_model(k) for k in svc._models()},
            {p: p.read_bytes() for p in svc._session().work.rglob("*") if p.is_file()})


def test_project_preview_apply_and_manual_rollback(svc):
    _project(svc)
    before = _snapshot(svc)
    session = svc._session()
    history = session.history()
    edits = {"Line": {"Nominal": 12}}
    order = ["Plate", "Carrier", "Plate_DRW", "Line", "Carrier_DRW", "Line_DRW"]
    changes = [
        {**_link("Line", "Lift", "Carrier", "Rise"), "old": 8, "new": 10},
        {**_link("Carrier", "Required", "Plate", "Stock"), "old": 6, "new": 8},
    ]
    preview = svc.set_project_parameters(edits, dry_run=True)
    assert preview["ok"] and not preview["applied"]
    assert preview["planned_order"] == order and preview["linked_changes"] == changes
    assert preview["changed"] == {"Line": {"Nominal": {"old": 10, "new": 12}},
                                  "Carrier": {"Rise": {"old": 8, "new": 10}},
                                  "Plate": {"Stock": {"old": 6, "new": 8}}}
    for drawing in ("Plate_DRW", "Carrier_DRW", "Line_DRW"):
        dims = preview["planned_models"][drawing]["plan"]["dimensions"]
        assert [d["value"] for d in dims if d["ref"] == "overall_z"] == [7]
    assert _snapshot(svc) == before and session.history() == history and session.checkpoints == ["begin"]

    result = svc.set_project_parameters(edits)
    assert result["applied"] and result["rebuilt_order"] == order
    assert result["changed"] == preview["changed"] and result["linked_changes"] == changes
    assert svc.get_model("Plate")["spec"]["parameters"] == {"Net": "Stock-1", "Stock": 8}
    assert svc.get_model("Carrier")["spec"]["parameters"] == {"Required": "Rise-2", "Rise": 10}
    assert svc.get_model("Line")["spec"]["parameters"] == {"Lift": "Nominal-2", "Nominal": 12}
    for name in ("Plate", "Carrier", "Line"):
        assert svc._get(name).resolved.bbox.size[2] == 7
        dims = svc.get_model(name + "_DRW")["dimensions"]
        assert [d["text"] for d in dims if d["ref"] == "overall_z"] == ["7"]
    event = session.history()[-1]
    assert event["op"] == "set_project_parameters"
    assert event["args"]["requested"] == edits == {"Line": {"Nominal": 12}}
    assert event["args"]["linked_changes"] == changes
    assert event["args"]["updates"] == {**edits, "Carrier": {"Rise": 10}, "Plate": {"Stock": 8}}
    svc.rollback(result["rollback_to"])
    assert _snapshot(svc) == before
    assert svc.set_project_parameters(edits, dry_run=True)["linked_changes"] == changes


def test_reject_single_model_bypasses_conflicts_and_invalid_replacements(svc):
    _project(svc)
    before = _snapshot(svc)
    history = svc._session().history()
    plate, _, top = _specs()
    plate.parameters["Stock"] = 7
    top.parameters["Nominal"] = 11
    duplicate = AssemblySpec(name="Other", part_no="A03", title="另一个支架", parameters={"Stock": 6},
                             components=[dict(id="plate", source="part:Plate")],
                             parameter_links=[_link("Other", "Stock", "Plate", "Stock")])
    for action in [
        lambda: svc.set_parameters("Plate", {"Stock": 7}),
        lambda: svc.set_parameters("Line", {"Nominal": 11}, dry_run=True),
        lambda: svc.set_project_parameters({"Carrier": {"Rise": 9}}, dry_run=True),
        lambda: svc.set_project_parameters({"Line": {"Nominal": 11}, "Plate": {"Stock": 7}}),
        lambda: svc.build(plate),
        lambda: svc.build(top),
        lambda: svc.build(duplicate),
    ]:
        with pytest.raises(CadError) as err:
            action()
        assert err.value.code == SPEC_INVALID
        assert _snapshot(svc) == before and svc._session().history() == history


def test_late_drawing_failure_restores_every_driven_model(svc, monkeypatch):
    _project(svc)
    before = _snapshot(svc)
    build = svc._build_model
    saved = []

    def fail_last(session, target, models, spec, *args, **kwargs):
        result = build(session, target, models, spec, *args, **kwargs)
        if kwargs.get("restored") is None:
            saved.append(result["name"])
            if result["name"] == "Line_DRW":
                assert models["Plate"].resolved.bbox.size[2] == models["Line"].resolved.bbox.size[2] == 7
                result["regen"] = {"status": "errors", "errors": ["failed drawing"], "warnings": []}
        return result

    monkeypatch.setattr(svc, "_build_model", fail_last)
    with pytest.raises(CadError, match="native regeneration failed for Line_DRW"):
        svc.set_project_parameters({"Line": {"Nominal": 12}})
    assert saved == ["Plate", "Carrier", "Plate_DRW", "Line", "Carrier_DRW", "Line_DRW"]
    assert svc._session().history()[-1]["op"] == "rollback"
    assert _snapshot(svc) == before


def test_mcp_build_and_edit_linked_assemblies(svc):
    server = init(svc)

    async def run():
        await server.call_tool("cad_change_begin", {"project": "LinkMCP"})
        for spec in _specs():
            result = await server.call_tool("cad_build_" + spec.kind, {"spec": spec.model_dump(mode="json")})
            assert result.structured_content["ok"]
        command = "cad_set_project_parameters"
        denied = await server.call_tool(command, {"updates": {"Plate": {"Stock": 8}}})
        assert denied.structured_content["error"]["code"] == SPEC_INVALID
        request = {"updates": {"Line": {"Nominal": 12}}}
        preview = (await server.call_tool(command, {**request, "dry_run": True})).structured_content
        assert not preview["applied"] and preview["changed"]["Plate"]["Stock"] == {"old": 6, "new": 8}
        changed = (await server.call_tool(command, request)).structured_content
        assert changed["applied"] and changed["rebuilt_order"] == ["Plate", "Carrier", "Line"]
        assert changed["linked_changes"] == preview["linked_changes"]
        assert [row["new"] for row in changed["linked_changes"]] == [10, 8]

    anyio.run(run)
