from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.pickup_load import PickupCapacity, PickupDuty, _case, check_inputs, compare, screen


def duty(**changes):
    payload = dict(sha256="1"*64, basis="bench", mass_upper_kg=1., center_mm=[5, 0, 0],
                   center_error_mm=[0, 0, 0])
    data = dict(basis="translation", evidence="trial", payloads={"work": payload},
                accel_abs_mm_s2=[0, 0, 0], factor=2, vacuum_min_kpa=50)
    return PickupDuty(**{**data, **changes})


def capacity(**changes):
    data = dict(evidence="trial", basis="bench", vacuum_required_kpa=45, normal_N=50,
                lateral_N=100, roll_Nmm=500, residual_risk=1)
    return PickupCapacity(**{**data, **changes})


def test_offset_moments_and_signs():
    d = duty()
    p = d.payloads["work"]
    r = _case(d, p, p.center_mm, 4, (-10., 10.), 0., 0., capacity())
    assert r["nominal_static_normal_N"] == pytest.approx([9.81/4, 3*9.81/4])
    assert [c["normal_upper_N"] for c in r["cups"]] == pytest.approx([4.905, 14.715])
    assert r["cups"][1]["mass_limit_kg"] == pytest.approx(50/14.715)
    d = duty(accel_abs_mm_s2=[3000, 2000, 4000])
    r = _case(d, p, (5., 1., 0.), 4., (-10., 10.), 0., 0., capacity())
    left, right = r["cups"]
    assert left["normal_lower_at_max_mass_N"] == pytest.approx(.25*11.62-4*6/20)
    assert right["normal_upper_N"] == pytest.approx(.75*27.62+4*6/20)
    assert left["roll_upper_Nmm"] == pytest.approx(27.62+4*4)
    assert right["shear_upper_N"] == pytest.approx((6**2+(3+6/20)**2)**.5)
    mirror = _case(d, p, (-5., 1., 0.), 4., (-10., 10.), 0., 0., capacity())
    assert mirror["cups"][0]["combined_use"] == pytest.approx(right["combined_use"])


def test_combined_envelope_and_loss_of_contact():
    d = duty(accel_abs_mm_s2=[2000, 0, 0])
    p = d.payloads["work"]
    s = _case(d, p, (0, 0, 0), 1, (-10, 10), 0, 0, capacity(normal_N=15, lateral_N=10))
    assert s["issues"] == ["left_combined_limit", "right_combined_limit"]
    assert s["cups"][0]["normal_upper_N"] < 15 and s["cups"][0]["shear_upper_N"] < 10
    # No normal reserve at the opposite cup. Large capacity cannot correct an invalid support state.
    assert "left_unloaded" in _case(d, p, (9, 0, 0), 10, (-10, 10), 0, 0, capacity())["issues"]
    assert "left_unloaded" in _case(d, p, (9, 0, 0), 1, (-10, 10), 0, 1, capacity())["issues"]
    for acceleration, z, error in [(9810, 0, 0), (0, 5, 0), (0, 0, 10)]:
        g = duty(accel_abs_mm_s2=[0, 0, acceleration])
        case = _case(g, p, (0, 0, z), 4, (-10, 10), 0, error, None)
        assert case["issues"] == ["outside_translation_model"]


def test_bound_to_input_and_no_default_capacity():
    v = SimpleNamespace(name="work", sha256="1"*64)
    o = SimpleNamespace(name="cup", capacity=None)
    t = SimpleNamespace(center_xy_mm=[0, 0], position_error_mm=.1, duty=duty(), options=[o])
    check_inputs(t, [v])
    with pytest.raises(ValueError, match="digest"):
        check_inputs(t, [SimpleNamespace(name="work", sha256="2"*64)])
    def check():
        return screen(t, o, [-10, 10], 0., [v], [([], [0, 0, 0], 4.)])
    result = check()
    assert result["issues"] == ["missing_joint_capacity"]
    assert not result["lifting_verified"] and "maximum_use" not in result
    o.capacity = capacity(vacuum_required_kpa=51)
    assert check()["issues"] == ["insufficient_vacuum"]
    o.capacity = capacity(evidence="documented")
    with pytest.raises(ValueError, match="mix"):
        check_inputs(t, [v])
    for change in (dict(factor=1), dict(vacuum_min_kpa=-1), dict(accel_abs_mm_s2=[0, -1, 0])):
        with pytest.raises(ValidationError):
            duty(**change)


def test_pickup_comparison_orders_safety_before_cost():
    def option(name, risk, price, make=0, fit=0):
        return SimpleNamespace(name=name, capacity=capacity(residual_risk=risk,
            total_cost_minor=price, manufacturing=make, installation=fit))
    a = option("first", 0, 10)
    assert compare([option("cheap", 1, 1), a])["preferred"] == ["first"]
    assert compare([a, option("unknown", 0, None)])["status"] == "incomplete_comparison"
    assert compare([a, option("cheaper", 0, 5, 1)])["preferred"] == ["cheaper"]
    assert compare([option("A", 0, 1, 1), option("B", 0, 1, 0, 1)])["preferred"] == ["B"]


def test_estimated_payload_cannot_be_marked_documented_or_override_bounds():
    source = dict(sha256="1"*64, basis="assumed", density_upper_kg_m3=1000, allowance_percent=1,
                  center_error_mm=[.1]*3)
    v = SimpleNamespace(name="work", sha256=source["sha256"])
    d = duty(evidence="documented", payloads={"work": source})
    with pytest.raises(ValueError, match="trial inputs only"):
        check_inputs(SimpleNamespace(duty=d, options=[]), [v])
    for invalid in (dict(mass_upper_kg=.001), dict(center_mm=[0, 0, 0]), dict(allowance_percent=0),
                    dict(density_upper_kg_m3=float("nan"))):
        with pytest.raises(ValidationError):
            duty(payloads={"work": {**source, **invalid}})


def test_native_payload_requires_original_configuration_and_material():
    from cadmcp.model_payload import NativePayload

    frame = dict(configuration="A", configurations=["A", "B"], material="test", database="base",
                 override_mass=False, mass_kg=.003, sha256="1"*64, volume_mm3=3000,
                 bodies=[dict(volume_mm3=3000, area_mm2=1600)],
                 center_mm=[0]*3, solid_center_mm=[0]*3, inertia_diagonal_kg_m2=[1, 2, 2])
    data = dict(native="part.sldprt", configuration="A", frame=frame, native_sha256="1"*64,
                sha256="2"*64, basis="trial", allowance_percent=1, center_error_mm=[.1]*3,
                volume_tolerance_mm3=.01, center_tolerance_mm=.001)
    NativePayload(**data)
    for change in (dict(configuration="B"), dict(native_sha256="3"*64), dict(frame=dict(frame, material="")),
                   dict(frame=dict(frame, override_mass=True))):
        with pytest.raises(ValidationError):
            NativePayload(**{**data, **change})


def test_motion_study_brackets_load_boundary_without_changing_duty():
    p = dict(sha256="1"*64, basis="test", mass_upper_kg=1, center_error_mm=[0]*3, center_mm=[0]*3)
    d = duty(payloads={"work": p}, accel_abs_mm_s2=[0, 0, 4000],
             motion_study=dict(basis="stop envelope", floor_mm_s2=[0, 0, 1000]))
    v = SimpleNamespace(name="work", sha256=p["sha256"])
    o = SimpleNamespace(name="cup", capacity=capacity(normal_N=12))
    t = SimpleNamespace(center_xy_mm=[0, 0], position_error_mm=0, duty=d, options=[o])

    def run():
        check_inputs(t, [v])
        return screen(t, o, [-10, 10], 0., [v], [([], [0, 0, 0], 5.)])

    data = run()
    assert data["issues"] == ["payload_outside_limits"] and "maximum_use" not in data
    bound = data["sensitivity"]
    assert bound["status"] == "bracketed" and not bound["motion_authorized"]
    assert bound["exclusive_capacity_multiplier"] == pytest.approx(13.81/12)
    low, high = bound["passing"], bound["failing"]
    assert low["accel_abs_mm_s2"][2] < 2190 <= high["accel_abs_mm_s2"][2]
    assert high["fraction"]-low["fraction"] < 4e-6
    assert high["issues"]["work"] == ["left_combined_limit", "right_combined_limit"]
    assert d.accel_abs_mm_s2 == (0, 0, 4000)
    d.motion_study.floor_mm_s2 = (0., 0., 2300.)
    assert run()["sensitivity"]["status"] == "irreducible_load_failed"
    d.motion_study.floor_mm_s2 = (0., 0., 4001.)
    with pytest.raises(ValueError, match="irreducible"):
        run()
    d.motion_study.floor_mm_s2 = (0., 0., 1000.)
    o.capacity = capacity(vacuum_required_kpa=55)
    assert run()["sensitivity"]["status"] == "no_applicable_capacity"
    o.capacity = capacity()
    assert run()["sensitivity"]["status"] == "original_load_passed"
    d.payloads["work"].center_mm = (10., 0., 0.)
    result = run()["sensitivity"]
    assert result["capacity_only"] == "cannot_restore_contact"
    assert "exclusive_capacity_multiplier" not in result


def test_turned_load_about_offset_datum_must_pass_both_ways():
    d = duty(half_turn=dict(basis="nest", pivot_xy_mm=[-3, 2]))
    v = SimpleNamespace(name="work", sha256="1"*64)
    o = SimpleNamespace(name="cup", capacity=capacity())
    t = SimpleNamespace(center_xy_mm=[0, 0], position_error_mm=0, duty=d, options=[o])
    result = screen(t, o, [-10, 10], 0., [v], [([], [0, 0, 0], 5.)])
    assert result["issues"] and "maximum_use" not in result
    poses = result["orientations"]
    assert not poses["direct"]["issues"]
    assert poses["turned"]["cases"]["work"]["center_mm"] == [-11., 4., 0.]
    assert "right_unloaded" in poses["turned"]["cases"]["work"]["issues"]
    d.contact_part = "unknown"
    with pytest.raises(ValueError, match="contact_part"):
        check_inputs(t, [v])
