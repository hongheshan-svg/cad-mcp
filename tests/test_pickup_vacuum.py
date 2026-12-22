import math

import pytest

from cadmcp.learn.pickup_surface import check_surface
from cadmcp.pickup_surface import PickupSurface
from cadmcp.pickup_vacuum import CupVacuum, VacuumLoss, pressure_screen
from test_guide_travel import box
from test_pickup_surface import request


def loss(**kw):
    return dict(basis="bench", evidence="measured", detection_ms=10, braking_ms=60, securing_ms=30,
                intervals=[dict(end_ms=50, minimum_kpa=[60, 60]), dict(end_ms=100, minimum_kpa=[45, 45])]) | kw


def spec():
    data = request(0)
    mass = dict(basis="uniform", sha256="2"*64, density_upper_kg_m3=1000, allowance_percent=5,
                center_error_mm=[0, 0, 0])
    data["vacuum"] = dict(basis="test", payloads=dict(cap=mass), up_world=[0, 1, 0],
                          motions=dict(run=[5000, 0, 5000]), factor=2, position_error_mm=.1,
                          options=dict(test=dict(basis="test", effective_diameter_mm=2,
                                                 minimum_kpa=[60, 60], loss=loss())))
    return data


def test_mass_pose_load_and_pressure_units():
    q = PickupSurface(**spec())
    r = check_surface(q, {"cap": box(-10, -4, -4, 20, 4, 8)})
    study = r["vacuum"]
    trial = study["trials"][0]
    c = trial["cases"]["run"]
    assert study["mass"]["center_mm"] == pytest.approx([0, 0, -2])
    assert study["mass"]["mass_upper_kg"] == pytest.approx(.000672)
    assert c["exclusive_min_pitch_mm"] == pytest.approx(2*(.1+10/4.81))
    assert c["exclusive_max_depth_mm"] == pytest.approx(5.9*4.81/5)
    assert c["exclusive_axial_accel_mm_s2"] == pytest.approx(5.9*4810/2)
    assert trial["contact_and_geometry_candidate"] and c["issues"] == []
    option = trial["options"]["test"]
    assert option["required_kpa"][0] == pytest.approx(c["cups"][0]["normal_upper_N"]*1000/math.pi)
    assert "missing_joint_capacity" in option["issues"] and not study["lifting_verified"]
    assert study["preferred"] is None and "no_combined_vacuum_candidate" in r["issues"]


def test_short_pitch_unloads_despite_vacuum_and_total_reference_blocks():
    data = spec()
    data["vacuum"]["total_reference"] = dict(basis="archive", mass_kg=.1)
    r = check_surface(PickupSurface(**data), {"cap": box(-10, -12, -4, 20, 12, 8)})
    assert "reference_mass_exceeds_model" in r["issues"]
    assert "no_common_footprint_and_load_case" in r["issues"]
    row = r["vacuum"]["trials"][0]
    assert not row["contact_and_geometry_candidate"]
    assert row["cases"]["run"]["issues"] == ["left_unloaded", "right_unloaded"]
    assert "load_or_contact_limit" in row["options"]["test"]["issues"]


def test_registration_digest_normal_and_position_error():
    data = spec()
    v = data["vacuum"]
    v["payloads"]["cap"]["sha256"] = "9"*64
    with pytest.raises(ValueError, match="mass evidence"):
        PickupSurface(**data)
    v["payloads"]["cap"]["sha256"] = "2"*64
    v["up_world"] = [1, 0, 0]
    with pytest.raises(ValueError, match="horizontal"):
        check_surface(PickupSurface(**data), {"cap": box(-10, -4, -4, 20, 4, 8)})
    v["up_world"] = [0, 1, 0]
    v["position_error_mm"] = .2
    assert "registration_exceeds_radial_reserve" in check_surface(
        PickupSurface(**data), {"cap": box(-10, -4, -4, 20, 4, 8)})["issues"]
    v["options"]["test"]["effective_diameter_mm"] = 3
    with pytest.raises(ValueError, match="diameter"):
        PickupSurface(**data)


def screen(profile, **kw):
    opt = CupVacuum(basis="trial", minimum_kpa=[50, 50], loss=profile, **kw)
    cases = {k: dict(issues=[], cups=[dict(normal_upper_N=f*math.pi/1000) for f in forces])
             for k, forces in (("first", (40, 10)), ("other", (20, 30)))}
    return pressure_screen(opt, cases, 1.)


def test_loss_uses_first_weak_interval_not_recovery_or_average():
    profile = loss(intervals=[dict(end_ms=20, minimum_kpa=[41, 31]), dict(end_ms=80, minimum_kpa=[50, 30]),
                              dict(end_ms=100, minimum_kpa=[50, 50])])
    out = screen(profile)
    assert out["required_kpa"] == pytest.approx([40, 30])
    assert out["loss"]["first_unsupported_interval"] == dict(start_ms=20, end_ms=80, cups=[1])
    assert out["loss"]["pressure_covered_through_ms"] == 20
    assert "loss_pressure_shortfall" in out["issues"] and "unknown_effective_area" in out["issues"]
    assert not out["loss"]["retention_verified"]


def test_loss_requires_full_horizon_and_does_not_extrapolate():
    assert "loss_history_too_short" in screen(loss(securing_ms=31))["issues"]
    assert "missing_loss_history" in screen(None)["issues"]
    ok = screen(loss(), effective_diameter_mm=2)
    assert ok["loss"]["pressure_covered_through_ms"] == 100
    assert ok["issues"] == ["missing_joint_capacity"]
    with pytest.raises(ValueError, match="increasing"):
        VacuumLoss(**loss(intervals=[dict(end_ms=30, minimum_kpa=[0, 0])]*2))


def test_rating_cannot_exceed_ideal_and_does_not_replace_load_limit():
    cap = dict(basis="hypothesis", evidence="trial", vacuum_required_kpa=45,
               normal_N=1, lateral_N=1, roll_Nmm=1, residual_risk=1)
    result = screen(loss(), capacity=cap)
    assert "rating_above_ideal_normal_force" in result["issues"]
    assert result["required_kpa"] == [45, 45]
    assert result["loss"]["pressure_covered_through_ms"] == 50


def test_archive_needs_both_mass_agreement_and_shared_interior():
    from cadmcp.ir.assembly_resolve import translate

    obj = box(-10, -4, -4, 20, 4, 8)
    q = spec()
    v = q["vacuum"]
    other = dict(name="alternate", counterpart="cap", held_world_mm=translate(0, 0, 0),
                 reported_mass_kg=.00064, reported_volume_mm3=640, volume_tolerance_mm3=.01,
                 source=dict(native="alternate.SLDPRT", native_sha256="3"*64, configuration="a",
                             step="alternate.step", sha256="4"*64))
    v["total_reference"] = dict(basis="archive", mass_kg=.00128, rounding_kg=.00001, alternative=other)
    with pytest.raises(ValueError, match="native payloads"):
        PickupSurface(**q)
    m = v["payloads"]["cap"]
    del m["density_upper_kg_m3"]
    frame = dict(sha256="1"*64, configuration="a", configurations=["a"], material="test",
                 database="sample", mass_kg=.00064, volume_mm3=640, override_mass=False,
                 bodies=[dict(volume_mm3=640, area_mm2=544)], center_mm=[0, -2, 0],
                 solid_center_mm=[0, -2, 0], inertia_diagonal_kg_m2=[1., 1., 1.])
    m.update(native="cap.SLDPRT", native_sha256="1"*64, configuration="a", frame=frame,
             volume_tolerance_mm3=.01, center_tolerance_mm=.01)

    def run():
        return check_surface(PickupSurface(**q), {"cap": obj}, alternate=obj)["vacuum"]

    result = run()
    assert "possible_alternative_double_count" in result["issues"]
    assert result["mass"]["mass_upper_kg"] == pytest.approx(.000672)
    assert not result["reference_audit"]["applied_to_payload"]
    assert "native" not in result["conditions"]["total_reference"]["alternative"]["source"]
    v["total_reference"]["mass_kg"] = .002
    assert not run()["reference_audit"]["possible_double_count"]
    v["total_reference"]["mass_kg"] = .00128
    other["held_world_mm"] = translate(30, 0, 0)
    assert not run()["reference_audit"]["possible_double_count"]
    other["reported_volume_mm3"] = 610
    invalid = run()
    assert "archive_alternative_volume_mismatch" in invalid["issues"]
    assert not invalid["reference_audit"]["volume_matches"]
    assert not invalid["production_release"]
