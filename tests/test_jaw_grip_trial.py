import base64
from hashlib import sha256

import pytest
from pydantic import ValidationError

from cadmcp.jaw_family import JawFamily, compare_jaws
from cadmcp.jaw_grip_trial import _targets
from test_jaw_campaign import proposal
from test_jaw_family import options
from test_jaw_fit import drive  # noqa: F401
from test_jaw_pickup import box


def study():
    duty = dict(native_sha256="0"*64, step_sha256="1"*64, configuration="Default", basis="trial",
                vertical_axis="X", vertical_accel_mm_s2=1000, horizontal_accel_mm_s2=2000,
                friction_min=.2, factor=2, allowance_fraction=.05, lever_error_mm=[.2]*3,
                loss_cases=dict(stop=dict(basis="test", stopped_ms=200, supported_ms=2000,
                                          vertical_accel_mm_s2=5000, horizontal_accel_mm_s2=7000,
                                          friction_min=.1)))
    grip = dict(products=dict(a=dict(duty, mass_kg=.01), b=dict(duty, density_kg_m3=1000)),
                preload_trials=dict(small=dict(basis="trial", low_N=.001, high_N=.01),
                                    large=dict(basis="trial", low_N=8, high_N=10)))
    return dict(**options(), campaign=dict(proposal(), grip=grip))


@pytest.mark.parametrize("change", ["native_sha256", "step_sha256", "configuration", "missing", "both", "neither"])
def test_trials_bind_mass_to_export(change):
    args = study()
    products = args["campaign"]["grip"]["products"]
    if change == "missing":
        del products["a"]
    elif change == "both":
        products["a"]["density_kg_m3"] = 1200
    elif change == "neither":
        del products["a"]["mass_kg"]
    else:
        products["a"][change] = "f"*64
    with pytest.raises(ValidationError):
        JawFamily(**args)


def test_grip_proofs_precede_any_native_credit(drive):
    args = study()
    args["alternatives"][1].pop("land")
    result = compare_jaws(JawFamily(**args), drive, dict(a=box(), b=box()))
    c = result["campaign"]
    assert c["trial_offer"] == "common" and not c["jobs"] and not c["selection"]["preferred"]
    r = c["grip"]
    assert not any(r[k] for k in ("native_verified", "production_release", "motion_authorized"))
    a, b = (r["products"][k] for k in "ab")
    assert a["trial_upper_kg"] == .0105
    assert b["mass_kg"] == pytest.approx(.000576)
    for row in (a, b):
        proof = row["contact"]
        assert proof["solid_count"] == 6 and proof["passed"]
        assert sha256(base64.b64decode(proof["step_base64"])).hexdigest() == proof["sha256"]
        assert row["half_span_lower_mm"] == pytest.approx(11.9)
        assert row["nominal"]["required_preload_N"] is None
        loss = row["loss"]["stop"]
        assert loss["stopping"]["force_abs_N"][0] > row["nominal"]["force_abs_N"][0]
        assert loss["holding"]["force_abs_N"][1:] == [0, 0]
        assert {"retention", "torsion_envelope", "wall_limit"} <= set(row["missing"])
    first = r["stations"]["first"]
    assert set(first["small"]["blockers"]) == {"a", "b"}
    assert set(r["stations"]["second"]["small"]["blockers"]) == {"a"}
    assert first["small"]["minimum_test_arm_mm"] is None
    assert not first["large"]["blockers"] and not first["large"]["selection_credit"]
    assert first["large"]["peak_normal_N"] == pytest.approx(10.147)


def test_force_bounds_include_tolerance_and_offset():
    grip = JawFamily(**study()).campaign.grip
    duty = grip.products["a"]
    contact = dict(product_center_mm=[0, 0, 0], patches=[
        dict(center_mm=[0, y, 0], area_mm2=8, outer_radius_mm=2) for y in (-10, 10)])
    duty.wall_limit_N = .3
    duty.torsion_arm_mm = .5
    row = _targets(duty, grip.preload_trials, contact, .2, [5, 6])
    assert row["issues"] == ["empty_force_window"] and row["support_area_ceiling_mm2"] == 5
    assert row["nominal"]["required_preload_N"] > row["nominal"]["translation_only_preload_N"]
    assert "wall" in row["preload_trials"]["large"]["constraints"]
    from cadmcp.jaw_load import PadPressure

    duty.pad_pressure = PadPressure(basis="test", evidence="trial", area_lower_mm2=5.1, mean_limit_MPa=1)
    with pytest.raises(ValueError, match="area"):
        _targets(duty, grip.preload_trials, contact, .2, [5, 6])
