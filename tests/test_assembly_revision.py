import anyio
import pytest

from cadmcp.assembly_revision import AssemblyRevision, plan_assembly_revision
from cadmcp.gateway.server import init
from cadmcp.ir import AssemblySpec


def request(**updates):
    assembly = dict(name="Base", part_no="A0", title="Original", parameters={"N": 2},
                    components=[dict(id="Seat", source="part:BasePlate"),
                                dict(id="Pad", source="part:Wear", array=dict(count="N+1", step=[20, 0, 0])),
                                dict(id="Last", source="part:Wear", place=dict(to="Seat.CS_Origin"))])
    return dict(dict(assembly=assembly, name="Changed", part_no="A1", title="New", basis="assembly BOM",
                     original="part:Wear", replacement="part:NewWear",
                     expected_instances=["Pad#1", "Pad#2", "Pad#3", "Last"]), **updates)


def test_plan_changes_only_intended_occurrences_and_remaps_links():
    raw = request()
    raw["assembly"]["properties"] = {"Approved": "old", "DrawingRev": "A0"}
    raw["assembly"]["parameter_links"] = [dict(target=dict(model="Wear", parameter="Width"),
        inputs={"n": dict(model="Base", parameter="N")}, expression="n+2")]
    req = AssemblyRevision.model_validate(raw)
    before = req.model_dump()
    result = plan_assembly_revision(req)
    revised = AssemblySpec.model_validate(result["assembly"])
    assert req.model_dump() == before
    assert result["quantity"] == 4 and not result["production_release"]
    assert [c.source for c in revised.components] == ["part:BasePlate", "part:NewWear", "part:NewWear"]
    assert revised.components[2].place == req.assembly.components[2].place
    assert revised.components[1].array == req.assembly.components[1].array
    assert revised.parameter_links[0].target.model == "NewWear"
    assert revised.parameter_links[0].inputs["n"].model == revised.name
    assert revised.properties["Designer"] == "AI"
    assert set(result["properties_to_review"]) == {"Approved", "DrawingRev"}
    assert not set(result["properties_to_review"]).intersection(revised.properties)


@pytest.mark.parametrize("updates", [
    dict(name="base"), dict(part_no="a0"), dict(name="BasePlate"), dict(replacement="part:wear"),
    dict(replacement="part:BasePlate"), dict(replacement="asm:Child"), dict(replacement="file:../x.SLDPRT"),
    dict(replacement="file:C:/x.SLDPRT"), dict(original="part:Unknown"), dict(expected_instances=["Last"]),
    dict(expected_instances=["Pad#1", "Pad#1", "Pad#3", "Last"]),
])
def test_reject_ambiguous_or_incomplete_revision(updates):
    with pytest.raises(ValueError):
        plan_assembly_revision(AssemblyRevision.model_validate(request(**updates)))


def test_mcp_revision_matches_workspace_aliases(svc):
    raw = request(original="file:parts/wear.SLDPRT", replacement="file:parts/trial.SLDPRT")
    for c in raw["assembly"]["components"][1:]:
        c["source"] = r"file:Parts\Wear.sldprt"
    server = init(svc)

    async def check():
        tools = {t.name: t for t in await server.list_tools()}
        assert tools["cad_plan_assembly_revision"].annotations.read_only_hint
        response = await server.call_tool("cad_plan_assembly_revision", {"request": raw})
        assert response.structured_content["instances"] == raw["expected_instances"]
    anyio.run(check)


@pytest.mark.parametrize("count", [0, -1, 1.5, 2000])
def test_invalid_or_oversize_array(count):
    raw = request()
    raw["assembly"]["components"][1]["array"]["count"] = count
    with pytest.raises(ValueError, match="occurrence count"):
        plan_assembly_revision(AssemblyRevision.model_validate(raw))


def test_array_instance_cannot_alias_another_component():
    raw = request()
    raw["assembly"]["components"][0]["id"] = "pad#1"
    raw["assembly"]["components"][2].pop("place")
    with pytest.raises(ValueError, match="ambiguous occurrence"):
        plan_assembly_revision(AssemblyRevision.model_validate(raw))
