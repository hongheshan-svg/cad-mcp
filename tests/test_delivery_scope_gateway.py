"""End-to-end delivery scope on the mock target, independent of review filters."""
import json
from pathlib import Path

import pytest
import yaml

from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.drawing_scope import freeze_drawing_studies, spec_digest
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.station import plan_station


@pytest.fixture
def delivery(tmp_path):
    # This schedule is owned by the project, not inferred from the models built below.
    baseline = {
        "project": "Line", "revision": "A", "basis": "Approved delivery list A",
        "models": {
            "asm:Top": dict(part_no="L-000", role="assembly", basis="Station layout",
                            drawings=["Top_DRW"], instances={"left": "asm:Body", "right": "asm:Cap"}),
            "asm:Body": dict(part_no="L-300", role="assembly", basis="Body feeder",
                             drawings=["Body_DRW"], instances={"plate#1": "part:Plate", "plate#2": "part:Plate"}),
            "asm:Cap": dict(part_no="L-500", role="assembly", basis="Cap feeder",
                            drawings=["Cap_DRW"], instances={"plate": "part:Plate"}),
            "part:Plate": dict(part_no="L-301", role="make", basis="Main and machining sheets",
                               drawings=["Plate_DRW", "Extra"]),
        },
    }
    policy = tmp_path / "policy.yaml"
    # A delivery scope cannot be waived by omitting generic release gates.
    policy.write_text(yaml.safe_dump(dict(commit_requires=[], drawing_delivery_baselines=[baseline])),
                      encoding="utf-8")
    svc = CadService.from_config(None, str(policy), str(tmp_path / "ws"))
    svc.change_begin("Line")
    return svc


def _build(svc, fault=None):
    svc.build(PartSpec(name="Plate", part_no="L-301", title="Mounting plate", material="AL6061",
                       base=dict(type="extrude", profile=dict(shape="rect", width=50, height=25), thickness=8)))
    body = [dict(id="plate", source="part:Plate", array=dict(count=2, step=[80, 0, 0]))]
    if fault == "duplicate_id":
        # Distinct component identifiers collide only after array expansion.
        body.append(dict(id="plate#2", source="part:Plate", place=dict(offset=[160, 0, 0])))
    svc.build(AssemblySpec(name="Body", part_no="L-300", title="Body feeder", components=body))
    svc.build(AssemblySpec(name="Cap", part_no="L-501" if fault == "part_no" else "L-500", title="Cap feeder",
                           components=[dict(id="plate", source="part:Plate")]))
    stations = [dict(id="left", source="asm:Body"),
                dict(id="right", source="asm:Cap", place=dict(offset=[300, 0, 0]))]
    if fault == "detached":
        stations.pop()  # The missing station itself and its drawing still exist.
    elif fault == "swapped":
        stations[0]["source"], stations[1]["source"] = stations[1]["source"], stations[0]["source"]
    elif fault == "duplicate_station":
        stations.append(dict(id="spare", source="asm:Cap", place=dict(offset=[600, 0, 0])))
    svc.build(AssemblySpec(name="Top", part_no="L-000", title="Line", components=stations))
    for model in ("Plate", "Body", "Cap", "Top"):
        if fault != f"{model}_DRW":
            svc.build(DrawingSpec(model=model))
    if fault != "Extra":
        svc.build(DrawingSpec(model="Cap" if fault == "wrong_owner" else "Plate", name="Extra"))


def _audit(svc, passed):
    validation = svc.validate()
    # Restrict the presentation only. The release scope must remain complete.
    review = svc.prepare_review(assemblies=[])
    saved = json.loads(Path(review["evidence"]).read_text(encoding="utf-8"))
    for report in (validation, review, saved):
        scope = report["drawing_delivery"]
        assert scope["passed"] is passed
        assert isinstance(scope["issues"], list)
        assert bool(scope["issues"]) == (not passed)
        assert scope["issues"] == validation["drawing_delivery"]["issues"]
    for report in (validation, saved):
        assert report["gates"]["drawing_delivery"] is passed
    return saved["drawing_delivery"]


def _blocked(svc, revision, reason=None):
    with pytest.raises(CadError) as exc:
        svc.commit(revision)
    assert exc.value.code == CHECKS_NOT_PASSED
    scope = exc.value.details["drawing_delivery"]
    assert scope["passed"] is False and scope["issues"]
    if reason:
        assert reason in {item["reason"] for item in scope["issues"]}
    assert not (svc.policy.release_root / "Line" / revision).exists()


@pytest.mark.parametrize("fault", [
    "Top_DRW", "Cap_DRW", "Plate_DRW", "Extra", "wrong_owner",
    "detached", "swapped", "duplicate_station", "duplicate_id", "part_no",
])
def test_incomplete_scope_blocks_commit_even_with_all_parts_drawn(delivery, fault):
    _build(delivery, fault)
    # A supplemental sheet alone satisfies the old per-part count, as does
    # a main sheet alone. The independent list requires each named drawing.
    validation = delivery.validate()
    assert validation["missing_part_drawings"] == []
    assert validation["gates"]["every_part_has_drawing"] == (fault not in {"Plate_DRW", "Extra", "wrong_owner"})
    issues = _audit(delivery, False)["issues"]
    if fault == "wrong_owner":
        assert {(item["source"], item["reason"]) for item in issues} == {
            ("part:Plate", "missing_drawing"), ("asm:Cap", "unexpected_drawing")}
    elif fault in ("detached", "swapped", "duplicate_station"):
        assert {item["instance"] for item in issues if item["reason"] == "instance_mismatch"} == {
            "detached": {"right"}, "swapped": {"left", "right"}, "duplicate_station": {"spare"}}[fault]
    elif fault == "part_no":
        assert any(item["reason"] == "part_no_mismatch" and item["source"] == "asm:Cap" for item in issues)
    elif fault == "duplicate_id":
        assert any(item["source"] == "asm:Body" and item["reason"] == "duplicate_instance" for item in issues)
    else:
        assert any(item["reason"] == "missing_drawing" and item["drawing"] == fault for item in issues)
    _blocked(delivery, "A")


def test_commit_rechecks_after_an_extra_sheet_is_added_to_a_reviewed_set(delivery):
    _build(delivery)
    _audit(delivery, True)
    delivery.build(DrawingSpec(model="Plate", name="Unlisted"))
    _blocked(delivery, "A", "unexpected_drawing")


def test_approved_spec_can_pin_a_same_number_variant(delivery):
    _build(delivery)
    baseline = delivery.policy.delivery_for("Line")
    spec = delivery._models()["Plate"].spec.model_dump(mode="json")
    baseline.models["part:Plate"].spec_sha256 = spec_digest(spec)
    assert delivery.validate()["drawing_delivery"]["passed"]
    spec["base"]["thickness"] += 1
    baseline.models["part:Plate"].spec_sha256 = spec_digest(spec)
    _blocked(delivery, "A", "spec_sha256_mismatch")


def _study_reference():
    brief = dict(project="Line", station="Body", revision="R1", configuration="default",
                 scope_source="Station interface review", actions=[dict(id="hold", objective="hold", source="R1")],
                 components=[dict(occurrence=f"plate#{n}", model="StationPlate", configuration="default",
                                  role="part", part_no="L-301", basis="drawing register") for n in (1, 2)])
    approved = dict(occurrences=["plate#1", "plate#2"], model="StationPlate", configuration="default",
                    part=dict(name="Plate", part_no="L-301", title="Mounting plate", material="AL6061",
                              base=dict(type="extrude", profile=dict(shape="rect", width=50, height=25),
                                        thickness=8)),
                    drawings=[dict(model="Plate"), dict(model="Plate", name="Extra")])
    report = plan_station(brief, {})
    return freeze_drawing_studies([dict(baseline=brief, proposal={}, studies=[approved],
                                         brief_sha256=report["brief_sha256"],
                                         proposal_sha256=report["proposal_sha256"])], source="Line review R1")


@pytest.fixture
def bound_delivery(delivery):
    reference = _study_reference()
    delivery.policy.drawing_study_baselines["line"] = reference
    delivery.policy.delivery_for("Line").study_sha256 = spec_digest(reference)
    _build(delivery)
    return delivery


@pytest.mark.parametrize("sheet", ["Plate_DRW", "Extra"])
def test_commit_rechecks_same_name_drawing_content_after_review(bound_delivery, sheet):
    svc = bound_delivery
    assert _audit(svc, True)["study_parts"] == ["part:Plate"]
    svc.build(DrawingSpec(model="Plate", name=None if sheet == "Plate_DRW" else sheet,
                          notes=["Different machining requirement"]))
    _blocked(svc, "A", "study_drawing_mismatch")
    issue, = _audit(svc, False)["issues"]
    assert issue["drawing"] == sheet and issue["source"] == "part:Plate"


@pytest.mark.parametrize("fault,reason", [
    ("changed_plan", "study_baseline_mismatch"), ("missing", "study_baseline_missing"),
    ("legacy", "invalid_study_baseline"), ("wrong_project", "study_baseline_mismatch"),
    ("different_part", "study_part_mismatch"), ("swapped", "study_drawing_mismatch"),
    ("ambiguous", "study_part_unresolved"), ("missing_binding", "study_part_unresolved"),
    ("fewer", "study_sheet_count_mismatch"),
])
def test_study_mismatch_cannot_bypass_delivery(bound_delivery, fault, reason):
    svc = bound_delivery
    baseline = svc.policy.delivery_for("Line")
    reference = svc.policy.drawing_baseline_for("Line")
    station, = reference["stations"]
    study, = station["studies"]
    if fault == "changed_plan":
        station["proposal_sha256"] = "1" * 64
    elif fault == "missing":
        svc.policy.drawing_study_baselines.clear()
    elif fault == "swapped":
        baseline.models["part:Plate"].drawings = ("Extra", "Plate_DRW")
    elif fault == "ambiguous":
        baseline.models["part:Other"] = baseline.models["part:Plate"].model_copy(update={"drawings": ("Other",)})
    else:
        if fault == "legacy":
            reference["version"] = 1
            del station["proposal_sha256"]
        elif fault == "wrong_project":
            reference["project"] = "Another line"
        elif fault == "different_part":
            study["part_sha256"] = "a" * 64
        elif fault == "missing_binding":
            study["part_no"] = "L-302"
        elif fault == "fewer":
            study["drawing_sha256"].pop()
        baseline.study_sha256 = spec_digest(reference)
    _blocked(svc, "A", reason)


def test_study_reference_recorded_in_release(bound_delivery):
    result = bound_delivery.commit("A")
    report = json.loads((Path(result["release"]) / "change_report.json").read_text(encoding="utf-8"))
    assert report["drawing_delivery"]["study_sha256"] == spec_digest(_study_reference())


@pytest.mark.parametrize("fault,reason", [
    ("missing", "station_occurrence_scope_mismatch"),
    ("duplicate", "station_occurrence_mismatch"),
    ("wrong_station", "station_occurrence_mismatch"),
    ("revision", "station_path_scope_mismatch"),
    ("detached", "station_assembly_missing"),
    ("non_root", "station_assembly_missing"),
])
def test_pinned_study_paths_rechecked_even_if_all_part_specs_match(bound_delivery, fault, reason):
    from cadmcp.drawing_delivery import StationPaths

    svc = bound_delivery
    placement = StationPaths(station="Body", revision="R1", configuration="default",
                             root="asm:Top", station_path=["left"],
                             occurrences={"plate#1": ["plate#1"], "plate#2": ["plate#2"]})
    baseline = svc.policy.delivery_for("Line")
    baseline.station_paths = [placement]
    report = _audit(svc, True)
    assert report["station_paths_required"] and not report["production_release"]
    if fault == "missing":
        del placement.occurrences["plate#2"]
    elif fault == "duplicate":
        placement.occurrences["plate#2"] = ("plate#1",)
    elif fault == "wrong_station":
        placement.station_path = ("right",)
    elif fault == "revision":
        placement.revision = "R2"
    elif fault == "non_root":
        placement.root, placement.station_path = "asm:Body", ()
    else:
        placement.station_path = ("absent",)
    _blocked(svc, "A", reason)


def test_complete_scope_is_recorded_only_for_the_approved_revision(delivery):
    _build(delivery)
    _audit(delivery, True)
    _blocked(delivery, "B", "wrong_revision")
    result = delivery.commit("A")
    assert result["gates"]["drawing_delivery"] is True
    report = json.loads((Path(result["release"]) / "change_report.json").read_text(encoding="utf-8"))
    assert report["revision"] == "A"
    assert report["gates"]["drawing_delivery"] is True
    assert report["drawing_delivery"]["passed"] is True
    assert report["drawing_delivery"]["issues"] == []
    assert report["drawing_delivery"]["revision"] == "A"
    rows = {item["source"]: item for item in report["drawing_delivery"]["models"]}
    assert set(rows) == {"asm:Top", "asm:Body", "asm:Cap", "part:Plate"}
    assert set(rows["part:Plate"]["observed"]["drawings"]) == {"Extra", "Plate_DRW"}
    assert rows["asm:Body"]["observed"]["instances"] == {"plate#1": "part:Plate", "plate#2": "part:Plate"}


@pytest.mark.parametrize("source,mass,use_measurement", [
    ("cad", .0713265, True), ("freecad", .0709418, True), ("estimate", .06, False),
    ("cad", 0, False), ("cad", True, False), ("cad", float("nan"), False), ("cad", -1., False),
])
def test_registered_mass_reaches_repeated_and_nested_components(delivery, source, mass, use_measurement):
    svc = delivery
    svc.build(PartSpec(name="Jaw", part_no="J", title="Jaw", material="SUS304",
                       base=dict(type="extrude", profile=dict(shape="rect", width=34, height=26), thickness=12)))
    part = svc._models()["Jaw"]
    estimate = part.resolved.mass_kg
    part.measured.update(mass_kg=mass, source=source)
    expected = mass if use_measurement else estimate
    head = svc.build(AssemblySpec(name="Head", part_no="H", title="Head", components=[
        dict(id="jaw", source="part:Jaw", array=dict(count=2, step=[50, 0, 0]))]))
    assert head["bom"][0]["unit_mass_kg"] == round(expected, 4)
    svc.build(AssemblySpec(name="Machine", part_no="M", title="Machine",
                           components=[dict(id="head", source="asm:Head")]))
    assert svc._models()["Machine"].resolved.mass_kg == pytest.approx(2*expected)
    exported = svc.export_bom("Machine", fmt="csv")
    jaw, = [r for r in exported["bom"] if r["part_no"] == "J"]
    assert jaw["unit_mass_kg"] == round(expected, 4)
    assert jaw["total_mass_kg"] == round(2 * expected, 3)
    assert part.resolved.mass_kg == estimate  # Keep the independent estimate for M001.
