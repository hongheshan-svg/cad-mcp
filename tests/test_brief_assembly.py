"""Offline assembly demand and placement tests on a synthetic two-sleeve stand."""
import pytest

from cadmcp.project_brief import AssemblyDemand, AssemblyTemplate
from inspection_stand import brief, templates


def stand(pitch=80, thickness=10):
    req = brief(pitch=pitch, thickness=thickness)
    req.assembly = AssemblyDemand(
        model="Stand", part_no="TRY-00", function="Support a gauge",
        basis="Sleeve bases on the top surface, centred on the hole pitch",
        quantities={"StandBase": 1, "StandSleeve": 2},
        drivers_mm=dict(P=dict(pitch=1), Z=dict(plate=1), Left=dict(pitch=-0.5)),
        checks=["Verify mounting screws and parallelism"])
    parts = [(job.part, job.drawing) for job in templates()]
    template = AssemblyTemplate(
        assembly=dict(name="Stand", part_no="TRY-00", title="Trial stand",
                      parameters=dict(P=60, Left=-30, Z=8, Offset="Left", Step="P", N=2),
                      parameter_links=[
                          dict(target=dict(model="StandBase", parameter="Pitch"),
                               inputs=dict(value=dict(model="Stand", parameter="P")), expression="value")],
                      components=[
                          dict(id="Base", source="part:StandBase"),
                          dict(id="Bush", source="part:StandSleeve",
                               place=dict(to="Base.CS_Origin", offset=["Offset", 0, "Z"]),
                               array=dict(count="N", step=["Step", 0, 0]))]),
        drawing=dict(model="Stand", title_block={"Project": "GaugeStand", "designer": "Test"}))
    return req, parts, template


@pytest.mark.parametrize("bad", [0, -1, 2.0, 1.5, "2", True])
def test_demand_only_accepts_positive_integer_quantities(bad):
    req, _, _ = stand()
    with pytest.raises(ValueError):
        AssemblyDemand.model_validate({**req.assembly.model_dump(), "quantities": {"StandSleeve": bad}})


@pytest.mark.parametrize("parameter", [True, False])
def test_boolean_array_count_cannot_be_coerced_to_one(parameter):
    _, _, template = stand()
    raw = template.model_dump()
    if parameter:
        raw["assembly"]["parameters"]["N"] = True
    else:
        raw["assembly"]["components"][1]["array"]["count"] = True
    with pytest.raises(ValueError):
        AssemblyTemplate.model_validate(raw)
