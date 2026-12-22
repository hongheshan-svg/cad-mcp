"""Offline assembly demand and placement tests on a synthetic two-sleeve stand."""
import pytest

from cadmcp.drawing_scope import spec_digest
from cadmcp.errors import CadError
from cadmcp.ir import AssemblySpec, DrawingSpec
from cadmcp.ir.assembly import BomExtra
from cadmcp.project_brief import AssemblyDemand, AssemblyTemplate, compile_brief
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


@pytest.mark.parametrize("pitch, thickness", [(80, 10), (96, 12)])
def test_compile_placement_drivers_and_bom(pitch, thickness):
    req, parts, template = stand(pitch, thickness)
    original = template.model_dump()
    result = compile_brief(req, parts, template)
    assert template.model_dump() == original
    assert result["status"] == "hold" and result["production_release"] is False
    assembly = AssemblySpec.model_validate(result["assembly"])
    assert DrawingSpec.model_validate(result["assembly_drawing"]) == template.drawing
    assert assembly.parameters == dict(P=pitch, Left=-pitch / 2, Z=thickness, Offset="Left", Step="P", N=2)
    review = result["assembly_review"]
    assert review["changed_parameters"] == ["P", "Z", "Left"]
    assert review["size_mm"] == pytest.approx([pitch + 40, 40, 50])
    assert review["instances"] == 3
    assert [(row["part_no"], row["qty"], row["instances"]) for row in review["bom"]] == [
        ("TRY-01", 1, ["Base"]), ("TRY-02", 2, ["Bush#1", "Bush#2"])]
    assert review["upstream_basis_sha256"] == {k: v["basis_sha256"] for k, v in result["trace"].items()}
    assert review["demand"]["checks"] == req.assembly.checks
    assert set(review["inputs"]) == {"pitch", "plate"}


def test_provenance_and_compatibility():
    req, parts, template = stand()
    original = compile_brief(req, parts, template)
    req.inputs["height"].source = "Independent height measurement"
    revised = compile_brief(req, parts, template)
    assert original["assembly"] == revised["assembly"]
    assert original["assembly_review"]["basis_sha256"] != revised["assembly_review"]["basis_sha256"]
    req.assembly = None
    legacy = compile_brief(req, parts)
    assert not any(key.startswith("assembly") for key in legacy)
    assert legacy["brief_sha256"] == spec_digest(req.model_dump(mode="json", exclude={"assembly"}))
    assert legacy["jobs"] == revised["jobs"]


@pytest.mark.parametrize("bad", [0, -1, 2.0, 1.5, "2", True])
def test_demand_only_accepts_positive_integer_quantities(bad):
    req, _, _ = stand()
    with pytest.raises(ValueError):
        AssemblyDemand.model_validate({**req.assembly.model_dump(), "quantities": {"StandSleeve": bad}})


@pytest.mark.parametrize("bad", [0.0, -1.0, "5/2", 1.99999999999, 1e30, float("inf")])
def test_check_count_before_rounding_and_expansion(bad, monkeypatch):
    req, parts, template = stand()
    template.assembly.parameters["N"] = bad
    monkeypatch.setattr("cadmcp.project_brief.resolve_assembly", lambda *_: pytest.fail("expanded prematurely"))
    with pytest.raises(ValueError):
        compile_brief(req, parts, template)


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


def test_preview_guard_checks_combined_count_even_when_quantities_match(monkeypatch):
    req, parts, template = stand()
    req.assembly.quantities["StandSleeve"] = 100_000
    template.assembly.parameters["N"] = 100_000.0
    monkeypatch.setattr("cadmcp.project_brief.resolve_assembly", lambda *_: pytest.fail("expanded prematurely"))
    with pytest.raises(ValueError, match="split the preview"):
        compile_brief(req, parts, template)


@pytest.mark.parametrize("defect", [
    "missing_template", "missing_demand", "wrong_model", "wrong_number", "duplicate_number",
    "sheet_model", "sheet_name", "sheet_project", "unknown_part", "omitted_part", "missing_quantity",
    "foreign_quantity", "external", "extra_bom", "expanded_id", "bad_link", "unread", "rotate",
    "count", "linked_count", "nonfinite_step", "missing_reference",
])
def test_reject_incomplete_assembly_or_dimension_misuse(defect):
    req, parts, template = stand()
    spec = template.assembly
    base, bush = spec.components
    if defect == "missing_template":
        template = None
    elif defect == "missing_demand":
        req.assembly = None
    elif defect == "wrong_model":
        req.assembly.model = "Other"
    elif defect == "wrong_number":
        req.assembly.part_no = "OTHER"
    elif defect == "duplicate_number":
        spec.part_no = req.assembly.part_no = "try-01"
    elif defect == "sheet_model":
        template.drawing.model = "StandBase"
    elif defect == "sheet_name":
        template.drawing.name = "standsleeve_drw"
    elif defect == "sheet_project":
        template.drawing.title_block["Project"] = "Other"
    elif defect == "unknown_part":
        bush.source = "part:Other"
    elif defect == "omitted_part":
        spec.components.remove(bush)
        del req.assembly.quantities["StandSleeve"]
    elif defect == "missing_quantity":
        del req.assembly.quantities["StandSleeve"]
    elif defect == "foreign_quantity":
        req.assembly.quantities["Other"] = 1
    elif defect == "external":
        bush.source = "file:StandSleeve.SLDPRT"
    elif defect == "extra_bom":
        spec.bom_extras = [BomExtra(source="lib:M6", qty=2)]
    elif defect == "expanded_id":
        base.id = "Bush#1"
        bush.place.to = "Bush#1.CS_Origin"
    elif defect == "bad_link":
        spec.parameter_links[0].expression = "value+1"
    elif defect == "unread":
        bush.array.step = (80.0, 0.0, 0.0)
    elif defect == "rotate":
        bush.place.rotate = (0.0, 0.0, "Offset")
    elif defect == "count":
        spec.parameters["N"] = "Step/40"
    elif defect == "linked_count":
        link = spec.parameter_links[0]
        link.target.model, link.target.parameter = "Stand", "N"
        link.inputs["value"].model, link.inputs["value"].parameter = "StandBase", "Pitch"
        link.expression = "value/40"
    elif defect == "nonfinite_step":
        bush.array.step = ("Step", 0.0, "1e999")
    elif defect == "missing_reference":
        bush.place.align = "CS_Missing"
    with pytest.raises((ValueError, CadError)):
        compile_brief(req, parts, template)
