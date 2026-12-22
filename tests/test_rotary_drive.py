import json
import math

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.rotary_comparison import RotaryComparison, compare_rotary_groups
from cadmcp.rotary_payloads import PayloadStudy, compare_rotary_payloads
from cadmcp.rotary_drive import RotaryDrive, plan_rotary_drive


def member(name="plate"):
    frame = dict(sha256="a"*64, configuration="A", configurations=["A"], material="Test", database="test",
                 mass_kg=2., volume_mm3=1000000., bodies=[dict(volume_mm3=1000000., area_mm2=60000.)],
                 override_mass=False, center_mm=[0., 0., 0.], solid_center_mm=[0., 0., 0.],
                 inertia_diagonal_kg_m2=[.008, .006, .004])
    return dict(instance=name, frame=frame, referenced_sha256="a"*64, configuration="A",
                assembly_from_part_mm=[[1,0,0,100],[0,1,0,0],[0,0,1,0],[0,0,0,1]])


def data(**changes):
    return dict(dict(basis="test", origin_mm=[0,0,0], axis=[0,0,1], gravity_m_s2=[0,-10,0],
                     moving_instances=["plate"], parts=[member()], states=[]), **changes)


def state(**changes):
    return dict(dict(case="start", angle_rad=0, speed_rad_s=0, acceleration_rad_s2=0, external_torque_Nm=0),
                **changes)


def comparison(shared=False):
    a, b = member(), member("new")
    b["referenced_sha256"] = b["frame"]["sha256"] = "b"*64
    b["frame"]["inertia_diagonal_kg_m2"] = [.006, .005, .002]
    extra = [member("bolt")] if shared else []

    def group(p):
        parts = [p, *extra]
        return data(parts=parts, moving_instances=[q["instance"] for q in parts])

    return dict(baseline=group(a), candidate=group(b), basis="fixture", renamed_instances={"plate": "new"},
                minimum_reduction_fraction=.05)


def test_shared_inertia_changes_decision_and_budget(svc):
    r = compare_rotary_groups(RotaryComparison.model_validate(comparison()))
    assert r["status"] == "trial_only" and r["additional_common_budget_kg_m2"] == pytest.approx(.016)
    server = init(svc)

    async def check():
        result = await server.call_tool("cad_compare_rotary_groups", {"request": comparison(True)})
        r = result.structured_content
        assert r["status"] == "target_unproven" and not r["production_release"]
        assert r["shared_inertia_kg_m2"] == pytest.approx([.024]*2)
        assert r["additional_common_budget_kg_m2"] == pytest.approx(-.008)
        assert r["reduction_lower_fraction"] == pytest.approx(.002/.048)
    anyio.run(check)


def test_shared_oblique_inertia_cancels_only_in_difference():
    raw = comparison(True)
    for key in ("baseline", "candidate"):
        bolt = raw[key]["parts"][1]
        t = math.sqrt(.5)
        bolt["assembly_from_part_mm"] = [[t,0,t,100],[0,1,0,0],[-t,0,t,0],[0,0,0,1]]
    r = compare_rotary_groups(RotaryComparison.model_validate(raw))
    lo, hi = r["shared_inertia_kg_m2"]
    assert hi > lo
    assert r["inertia_change_kg_m2"] == pytest.approx([-.002, -.002])
    assert r["reduction_lower_fraction"] == pytest.approx(.002/(.024+hi))
    raw["baseline"], raw["candidate"] = raw["candidate"], raw["baseline"]
    raw["renamed_instances"] = {"new": "plate"}
    rev = compare_rotary_groups(RotaryComparison.model_validate(raw))
    assert rev["reduction_lower_fraction"] == pytest.approx(-.002/(.022+lo))


@pytest.mark.parametrize("fault", ["pose", "scope", "axis", "hash", "motion", "rename"])
def test_group_mismatch(fault):
    raw = comparison(True)
    b = raw["candidate"]
    if fault == "pose":
        b["parts"][0]["assembly_from_part_mm"][0][3] += 1
    elif fault == "scope":
        b["parts"].pop()
        b["moving_instances"].pop()
    elif fault == "axis":
        b["axis"] = [0,1,0]
    elif fault == "hash":
        p = b["parts"][0]
        p["frame"]["sha256"] = p["referenced_sha256"] = "a"*64
        raw = comparison()
        raw["candidate"]["parts"][0] = p
    elif fault == "motion":
        b["states"] = [state()]
    else:
        raw["renamed_instances"]["plate"] = "bolt"
    with pytest.raises(ValidationError):
        RotaryComparison.model_validate(raw)


def run(**changes):
    return plan_rotary_drive(RotaryDrive.model_validate(data(**changes)))


def payloads():
    stations = []
    for name, x in (("left", -100), ("right", 100)):
        p = member(name)
        p["assembly_from_part_mm"][0][3] = x
        stations.append(dict(station=name, parts=[p], states={"empty": [], "full": [name]}))
    return dict(comparison=comparison(), stations=stations, basis="independent stations")


def test_station_loads_and_offset(svc):
    raw = payloads()
    result = compare_rotary_payloads(PayloadStudy.model_validate(raw))
    assert result["failed_count"] == 3 and result["status"] == "target_unproven"
    assert result["max_inertia_index"] == 3
    assert result["cases"][3]["candidate_inertia_kg_m2"] == pytest.approx([.070]*2)
    assert result["cases"][2]["candidate_radial_center_mm"] == pytest.approx(0)
    assert result["cases"][3]["payload_mass_kg"] == 4
    assert result["cases"][result["max_offset_index"]]["candidate_radial_center_mm"] == pytest.approx(100)
    server = init(svc)

    async def check():
        r = await server.call_tool("cad_compare_rotary_payloads", {"request": raw})
        assert r.structured_content == result
    anyio.run(check)


def test_two_variants_never_share_one_seat():
    raw = payloads()
    station = raw["stations"][0]
    station["parts"].append(member("substitute"))
    station["exclusive_groups"] = [["left", "substitute"]]
    station["states"]["alternative"] = ["substitute"]
    assert len(compare_rotary_payloads(PayloadStudy.model_validate(raw))["cases"]) == 6
    station["states"]["both"] = ["left", "substitute"]
    with pytest.raises(ValidationError, match="mutually exclusive"):
        PayloadStudy.model_validate(raw)


@pytest.mark.parametrize("fault", ["alias", "unused", "unknown", "station", "duplicate", "large"])
def test_reject_ambiguous_station_states(fault):
    raw = payloads()
    s = raw["stations"][0]
    if fault == "alias":
        s["parts"][0]["instance"] = "new"
        s["states"]["full"] = ["new"]
    elif fault == "unused":
        s["states"].pop("full")
    elif fault == "unknown":
        s["states"]["full"].append("missing")
    elif fault == "station":
        s["station"] = " RIGHT "
    elif fault == "duplicate":
        s["states"]["other"] = ["left"]
    else:
        raw["stations"] = [dict(s, station=str(i)) for i in range(10)]
    with pytest.raises(ValidationError):
        PayloadStudy.model_validate(raw)


def test_no_motion_and_repeated_hardware():
    other = member("other")
    other["assembly_from_part_mm"][0][3] = -100
    r = run(parts=[member(),other], moving_instances=["other","plate"], origin_mm=[0,0,70])
    assert r["inertia_kg_m2"] == pytest.approx([.048]*2)
    assert r["gravity_amplitude_Nm"] == 0 and r["mass_kg"] == 4
    assert r["sampled_abs_torque_upper_Nm"] is None and r["status"] == "inertia_only"
    assert not r["production_release"]


def test_horizontal_shaft_and_external_resistance():
    r = run(states=[state(case=str(i), angle_rad=i*math.pi/2, acceleration_rad_s2=10,
                          speed_rad_s=3, external_torque_Nm=-.5) for i in range(4)])
    assert [q["gravity_Nm"] for q in r["cases"]] == pytest.approx([-2,0,2,0])
    assert r["sampled_abs_torque_upper_Nm"] == pytest.approx(2.74)
    assert r["cases"][2]["mechanical_power_W"] == pytest.approx([-3.78]*2)
    assert r["cases"][0]["kinetic_energy_J"] == pytest.approx([.108]*2)
    assert run(axis=[0,1,0], states=[state(angle_rad=math.pi/2)])["cases"][0]["gravity_Nm"] == 0


def test_rotation_and_nonzero_local_centroid():
    p = member()
    p["frame"].update(center_mm=[10,0,0], solid_center_mm=[10,0,0])
    p["assembly_from_part_mm"] = [[0,0,-1,100],[0,1,0,0],[1,0,0,0],[0,0,0,1]]
    r = run(parts=[p])
    assert r["center_mm"] == pytest.approx([100,0,10])
    assert r["inertia_kg_m2"] == pytest.approx([.028]*2)


def test_oblique_axis_unknown_products_reverse_and_braking():
    a = 2**-.5
    r = run(axis=[a,a,0], origin_mm=[100,0,0],
            states=[state(speed_rad_s=-3, acceleration_rad_s2=-2)])
    # Two admissible second moment matrices with Qxy = ±sqrt(Qxx Qyy).
    error = math.sqrt(.001*.003)
    low, high = .007-error, .007+error
    assert r["inertia_kg_m2"] == pytest.approx([low,high])
    assert r["cases"][0]["drive_Nm"] == pytest.approx([-2*high,-2*low])
    assert r["cases"][0]["mechanical_power_W"] == pytest.approx([6*low,6*high])


@pytest.mark.parametrize("change", [dict(moving_instances=[]), dict(moving_instances=["other"]),
                                    dict(parts=[member(),member()]), dict(axis=[2,0,0]),
                                    dict(states=[state(),state(case=" START ")]),
                                    dict(states=[state(speed_rad_s=float("nan"))])])
def test_invalid_scope(change):
    with pytest.raises(ValidationError):
        run(**change)


def test_inconsistent_duplicate_readings():
    other = member("second")
    other["frame"]["mass_kg"] = 3
    with pytest.raises(ValidationError, match="inconsistent"):
        run(parts=[member(),other], moving_instances=["plate","second"])


def test_mcp(svc):
    server = init(svc)

    async def check():
        tools = {t.name:t for t in await server.list_tools()}
        assert tools["cad_plan_rotary_drive"].annotations.read_only_hint
        result = await server.call_tool("cad_plan_rotary_drive", {"request": data()})
        assert result.structured_content == json.loads(json.dumps(run()))
    anyio.run(check)


def study(**changes):
    from cadmcp.rotary_options import InertiaStudy

    def option(label, ratio):
        frame = member()["frame"]
        frame.update(sha256=label*64, mass_kg=2*ratio, volume_mm3=1000000*ratio,
                     inertia_diagonal_kg_m2=[v*ratio for v in frame["inertia_diagonal_kg_m2"]])
        frame["bodies"][0]["volume_mm3"] = frame["volume_mm3"]
        return dict(label=label, frame=frame)

    return InertiaStudy.model_validate(dict(dict(baseline=data(), target_instance="plate", basis="test",
                    minimum_reduction_fraction=.1, max_radial_center_shift_mm=.01,
                    options=[option("b",.95),option("c",.7),option("d",.85)]), **changes))


def test_select_least_cut_and_replace_all_occurrences():
    from cadmcp.rotary_options import compare_rotary_options

    req = study(baseline=data(parts=[member(), member("other")], moving_instances=["plate","other"]))
    result = compare_rotary_options(req)
    assert result["trial"] == 2 and not result["production_release"]
    assert result["replaced_instances"] == ["plate","other"]
    assert result["options"][0]["reasons"] == ["inertia_target_unproven"]
    assert result["options"][2]["extra_removed_mm3"] == pytest.approx(300000)
    assert result["options"][2]["reduction_lower_fraction"] == pytest.approx(.15)


def test_material_and_offset_exclude_otherwise_lighter_candidates():
    from cadmcp.rotary_options import compare_rotary_options

    options = study().model_dump()["options"]
    options[1]["frame"]["material"] = "Other"
    options[2]["frame"].update(center_mm=[1,0,0], solid_center_mm=[1,0,0])
    result = compare_rotary_options(study(options=options))
    assert result["trial"] is None and result["status"] == "no_candidate"
    assert "material_or_density" in result["options"][1]["reasons"]
    assert "radial_center_shift" in result["options"][2]["reasons"]


def test_duplicate_files_and_unbound_target_rejected():
    opts = study().model_dump()["options"]
    opts[1]["frame"]["sha256"] = opts[0]["frame"]["sha256"]
    with pytest.raises(ValidationError):
        study(options=opts)
    with pytest.raises(ValidationError):
        study(target_instance="missing")
    with pytest.raises(ValidationError):
        study(options=[dict(label="original", frame=member()["frame"])])


def test_options_mcp(svc):
    server = init(svc)

    async def check():
        result = await server.call_tool("cad_compare_rotary_options", {"request": study().model_dump(mode="json")})
        assert result.structured_content["trial"] == 2
    anyio.run(check)


def test_neutral_revision_reports_increase_without_inventing_a_target(svc):
    raw = comparison(True)
    del raw["minimum_reduction_fraction"]
    raw["baseline"], raw["candidate"] = raw["candidate"], raw["baseline"]
    raw["renamed_instances"] = {"new": "plate"}
    server = init(svc)

    async def check():
        result = await server.call_tool("cad_compare_rotary_groups", {"request": raw})
        r = result.structured_content
        assert r["status"] == "comparison_only" and not r["production_release"]
        assert r["mass_change_kg"] == 0
        assert r["inertia_change_kg_m2"] == pytest.approx([.002, .002])
        assert r["additional_common_budget_kg_m2"] is r["target_fraction"] is None
    anyio.run(check)


def test_payload_comparison_without_reduction_requirement():
    raw = payloads()
    del raw["comparison"]["minimum_reduction_fraction"]
    r = compare_rotary_payloads(PayloadStudy.model_validate(raw))
    assert r["status"] == "comparison_only" and not r["production_release"]
    assert r["failed_count"] == 0 and r["target_fraction"] is None
    for row in r["cases"]:
        assert row["status"] == "comparison_only" and row["additional_common_budget_kg_m2"] is None
        assert row["inertia_change_kg_m2"] == pytest.approx([-.002, -.002])
