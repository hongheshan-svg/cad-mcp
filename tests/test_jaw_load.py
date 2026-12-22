"""Opposed grip screening is bound to the mounted geometry, not catalogue labels."""
import pytest
from pydantic import ValidationError

from cadmcp.jaw_contact import verify_contact
from cadmcp.jaw_load import JawLoads
from cadmcp.learn.step_pair import _volume_center
from test_jaw_contact import fixture
from test_jaw_fit import drive


def _mass(ref, shapes):
    measurements = [_volume_center(s) for s in shapes]
    volume = sum(v for v, _ in measurements)
    frame = dict(sha256=ref.native_sha256, configuration=ref.configuration,
                 configurations=[ref.configuration], database="measured", material="fixture",
                 volume_mm3=volume, mass_kg=volume*1e-6, override_mass=False,
                 bodies=[dict(volume_mm3=v, area_mm2=123.) for v, _ in measurements])
    if len(shapes) == 1:
        frame.update(solid_center_mm=list(measurements[0][1]), center_mm=list(measurements[0][1]),
                     inertia_diagonal_kg_m2=[1e-6]*3)
    return frame


def _setup(drive, *, land=False):
    args = fixture(drive, land=land)
    ref = args[0].contact.readback
    failure = dict(basis="test", stopped_ms=100, supported_ms=500,
                   vertical_accel_mm_s2=2000, horizontal_accel_mm_s2=3000, friction_min=.1)
    force = dict(basis="test", unit="per_finger", low_N=2., high_N=4., min_bar=3, max_bar=6,
                 projection_limit_mm=15, evidence="bounded")
    residual = dict(mechanism="spring", basis="test", evidence="bounded", projection_limit_mm=15,
                    periods=[dict(until_ms=500, low_N=1., high_N=3.)])
    candidate = dict(basis="test", stroke_mm=4, stroke_unit="symmetric_pair", from_export_mm=2.,
                     interface_basis="fixed", finger_limit_kg=.02, closing=force, retention={"loss": residual},
                     catalog_kg=.04, drive_upper_kg=.05, mass_basis="weighed", risk=1, total_cost_minor=50,
                     manufacturing=2, installation=1)
    data = dict(product=_mass(ref.product, [args[5]]), finger=_mass(ref.finger, [args[4]]),
                drive=_mass(ref.drive, args[3]), basis="vertical X", evidence="documented",
                vertical_axis="X", product_extra_kg=0, finger_extra_kg=0, lever_error_mm=(0, 0, 0),
                vertical_accel_mm_s2=0, horizontal_accel_mm_s2=0, factor=2., friction_min=.2,
                wall_limit_N=5., wall_basis="test", torsion_arm_mm=.2, torsion_basis="test",
                projection_mm=10., projection_basis="test", projection_datum_x_mm=-30.,
                min_bar=4., max_bar=6., loss_cases={"loss": failure}, currency="CNY", candidates={"a": candidate})
    return args, data


def _run(args, data):
    args[0].contact.loads = JawLoads(**data)
    verify_contact(*args)
    return args[1]["grip_review"]


def test_symmetric_static_load_and_fault_intervals(drive):
    args, data = _setup(drive)
    report = _run(args, data)
    assert report["selected"] == "a"
    assert report["contact_midpoint_mm"] == pytest.approx([-37, 0, 0])
    assert report["nominal"]["required_preload_N"] == pytest.approx(.000576*9.80665/.2, abs=1e-6)
    assert report["tip_to_patch_max_mm"] == pytest.approx(9.)
    assert report["candidates"]["a"]["loss"]["loss"] == [
        dict(phase="stopping", start_ms=0, end_ms=100, issues=[]),
        dict(phase="holding", start_ms=100, end_ms=500, issues=[])]
    assert not report["production_release"] and not report["motion_authorized"]


def test_short_projection_or_fictitious_torsion_arm_rejected(drive):
    args, data = _setup(drive)
    with pytest.raises(ValueError, match="projection"):
        _run(args, data | dict(projection_mm=8))
    with pytest.raises(ValueError, match="friction arm"):
        _run(args, data | dict(torsion_arm_mm=20))


def test_twist_credit_needs_measured_combined_bound(drive):
    args, data = _setup(drive)
    data.update(lever_error_mm=(0, 0, .5), torsion_arm_mm=None, torsion_basis=None)
    result = _run(args, data)
    assert result["nominal"]["twist_Nmm"] > 0 and result["nominal"]["required_preload_N"] is None
    assert "torsion_envelope" in result["missing"] and result["selected"] is None
    data.update(torsion_arm_mm=.2, torsion_basis="test")
    data["candidates"]["a"]["closing"]["low_N"] = .04
    result = _run(args, data)
    assert result["nominal"]["translation_only_preload_N"] < .04 < result["nominal"]["required_preload_N"]
    assert "twist" in result["candidates"]["a"]["issues"]


def test_no_mass_or_stroke_credit_for_catalogue_or_override(drive):
    args, data = _setup(drive)
    data["drive"].update(override_mass=True, material="", database="")
    data["candidates"]["a"].update(from_export_mm=None, drive_upper_kg=None, mass_basis=None)
    data["candidates"]["a"]["closing"]["evidence"] = "nominal"
    result = _run(args, data)
    assert result["drive_mass_override"] and result["drive_material_missing"]
    row = result["candidates"]["a"]
    assert {"verified_drive_mass", "usable_from_export", "closing_bounds"} <= set(row["missing"])
    assert row["rated_per_jaw_mm"] == 2 and row["payload_upper_kg"] is None
    assert row["catalog_minus_model_kg"] > 0 and not result["selected"]


def test_priority_and_fault_pressure_do_not_trade_for_price(drive):
    args, data = _setup(drive)
    a = data["candidates"]["a"]
    data["candidates"]["b"] = a | dict(risk=2, total_cost_minor=1)
    data["candidates"]["c"] = a | dict(risk=0, total_cost_minor=0, retention=None)
    assert _run(args, data)["selected"] == "a"
    a["retention"]["loss"]["periods"] = [dict(until_ms=200, low_N=0., high_N=4.)]
    result = _run(args, data)
    row = result["candidates"]["a"]
    assert "retention:loss" in row["issues"] and "duration:loss" in row["missing"]
    assert result["selected"] is None


def test_high_force_can_break_wall_limit_and_unknown_split_is_not_half(drive):
    args, data = _setup(drive)
    a = data["candidates"]["a"]
    a["closing"].update(unit="pair_sum", high_N=9.)
    assert "force_split" in _run(args, data)["candidates"]["a"]["missing"]
    a["closing"].update(weaker_share_min=.4)
    row = _run(args, data)["candidates"]["a"]
    assert row["per_finger_high_N"] == pytest.approx(5.4)
    assert "wall" in row["issues"]


@pytest.mark.parametrize("key,value", [("sha256", "9"*64), ("center_mm", [2, 3, 4]), ("mass_kg", -1)])
def test_wrong_mass_record_blocks_calculation(drive, key, value):
    args, data = _setup(drive)
    data["product"][key] = value
    if key == "center_mm":
        data["product"]["solid_center_mm"] = value
    with pytest.raises((ValueError, ValidationError)):
        _run(args, data)


def test_trial_without_fault_or_wall_evidence_cannot_rank(drive):
    args, data = _setup(drive)
    data.update(evidence="trial", wall_limit_N=None, wall_basis=None, loss_cases={})
    data["candidates"]["a"]["retention"] = None
    result = _run(args, data)
    assert {"documented_duty", "wall_limit", "loss_cases"} <= set(result["missing"])
    assert result["selected"] is None


def test_sw_body_inventory_order_does_not_define_identity(drive):
    args, data = _setup(drive)
    data["drive"]["bodies"].reverse()
    assert _run(args, data)["selected"] == "a"
    data["drive"]["bodies"][0]["volume_mm3"] += .1
    with pytest.raises(ValueError, match="volume"):
        _run(args, data)


def test_contact_loads_need_the_same_native_readback(drive):
    from cadmcp.jaw_contact import JawContact

    args, data = _setup(drive)
    with pytest.raises(ValueError, match="readback"):
        JawContact(product="case", assembly_no="trial", loads=JawLoads(**data))
    args[0].contact.loads = JawLoads(**data)
    args[-1]["interference"].update(count=1, interferences=[{}])
    verify_contact(*args)
    assert "grip_review" not in args[1]
    assert "contact_interference" in args[1]["issues"]


def _pressure(area=2., limit=2., evidence="documented"):
    return dict(basis="pad compression test", evidence=evidence, area_lower_mm2=area, mean_limit_MPa=limit)


def _band(lo, hi):
    return dict(basis="trial only", low_N=lo, high_N=hi)


def test_contact_pressure_applies_per_finger_and_never_substitutes_for_wall_data(drive):
    args, data = _setup(drive)
    data["pad_pressure"] = _pressure()
    result = _run(args, data)
    assert result["nominal"]["maximum_preload_N"] == 4 and result["selected"] == "a"
    data.update(wall_limit_N=None, wall_basis=None, pad_pressure=_pressure(evidence="trial"))
    result = _run(args, data)
    assert {"wall_limit", "documented_pad_pressure"} <= set(result["missing"])
    assert not result["selected"]
    data["pad_pressure"] = _pressure(.001, .01)
    result = _run(args, data)
    assert "empty_force_window" in result["issues"]
    assert "mean_pressure" in result["candidates"]["a"]["issues"]


def test_loss_pressure_uses_upper_residual_plus_imbalance_only_during_stop(drive):
    args, data = _setup(drive)
    data["pad_pressure"] = _pressure()
    data["candidates"]["a"]["retention"]["loss"]["periods"][0]["high_N"] = 4.
    result = _run(args, data)
    assert result["selected"] is None
    stop, wait = result["candidates"]["a"]["loss"]["loss"]
    assert stop["issues"] == ["mean_pressure"] and not wait["issues"]
    assert result["candidates"]["a"]["issues"] == ["retention:loss"]


def test_invert_combined_shear_and_torque_without_authorizing_trial(drive):
    args, data = _setup(drive)
    data.update(torsion_arm_mm=None, torsion_basis=None, lever_error_mm=(0, 0, 1), pad_pressure=_pressure(),
                preload_trials={"experiment": _band(.4, 4.), "lost": _band(0., .1)})
    result = _run(args, data)
    assert result["selected"] is None and result["nominal"]["required_preload_N"] is None
    trial = result["preload_trials"]["experiment"]
    assert not trial["selection_credit"]
    normal, stopping, holding = trial["phases"]
    load = result["nominal"]
    arm = load["twist_Nmm"] / (.4*.2 - load["shear_per_finger_N"])
    assert arm <= normal["minimum_test_arm_mm"] < arm + 1e-6
    assert stopping["mean_upper_MPa"] > holding["mean_upper_MPa"] == 2
    assert stopping["required_area_mm2"] > 2
    assert "mean_pressure" in stopping["constraints"] and not holding["constraints"]
    lost = result["preload_trials"]["lost"]
    assert "no_friction_budget" in lost["constraints"] and lost["minimum_test_arm_mm"] is None


def test_inverse_targets_at_exact_friction_boundary(drive):
    from fractions import Fraction
    from cadmcp.jaw_load import _test_targets

    _, data = _setup(drive)
    duty = JawLoads(**data)
    load = dict(force_abs_N=[0, .25, 0], shear_per_finger_N=.5, twist_Nmm=0, friction_min=.5,
                translation_only_preload_N=1.25, required_preload_N=None)
    def result(low):
        return _test_targets(duty, load, low, 3, Fraction(1))
    assert result(Fraction(5, 4))["minimum_test_arm_mm"] == 0
    load["twist_Nmm"] = .25
    assert result(Fraction(5, 4))["minimum_test_arm_mm"] is None
    assert "test_arm_outside_patch" in result(Fraction(3, 2))["constraints"]
    assert result(Fraction(7, 4))["minimum_test_arm_mm"] == 1.


def test_recheck_new_land_width_and_keep_evidence_bound_to_original(drive):
    args, data = _setup(drive, land=True)
    data.update(pad_pressure=_pressure(15.01, 1.), projection_mm=None, projection_datum_x_mm=None,
                projection_basis=None)
    with pytest.raises(ValueError, match="pressure area"):
        _run(args, data)
    data.update(pad_pressure=_pressure(15., 1.), preload_trials={
        "near": _band(2, 15.1), "rib": _band(2, 22.5), "outside": _band(2, 60.)})
    report = _run(args, data)
    assert report["support_area_ceiling_mm2"] == 15
    trials = report["preload_trials"]
    proposed = trials["near"]["land_resize"]
    assert proposed["width_mm"] == 4.1 and proposed["min_area_mm2"] >= proposed["required_area_mm2"]
    assert not proposed["applied"] and proposed["requires_new_readback"]
    assert trials["rib"]["land_resize"]["issues"]
    assert trials["outside"]["land_resize"]["issues"] == ["outside_design_range"]
    assert args[0].pickup.land.width_mm == 4 and args[1]["parameters"]["LandW"] == 4


@pytest.mark.parametrize("update", [
    dict(preload_trials={"a": _band(3, 1)}), dict(preload_trials={"a": _band(-1, 3)}),
    dict(pad_pressure=_pressure(0)), dict(pad_pressure=_pressure(1, float("inf")))])
def test_invalid_interface_trials(drive, update):
    _, data = _setup(drive)
    with pytest.raises(ValidationError):
        JawLoads(**(data | update))
