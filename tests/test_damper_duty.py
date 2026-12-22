"""Synthetic loads and ratings, not approved operating data for a machine."""
import json

import pytest

from cadmcp.damper_duty import DamperDuty, screen_damper_duty


def _candidate(**updates):
    return dict(dict(model="D-1", manufacturer="Study", rating_source="test table",
                     max_speed_m_s=1, max_energy_J=1.5, max_energy_J_h=3000,
                     max_effective_mass_kg=3, stroke_mm=6, reserve_mm=1), **updates)


def _duty(**updates):
    return dict(dict(occurrence="Head/Stop", purchase_model="D-2", purchase_source="purchase row",
                     native_model="D-1", native_source="model property", direction="down",
                     moving_mass_kg=2, impact_speed_m_s=1, assisting_force_N=80, gravity_m_s2=10,
                     compression_mm=5, impacts_per_hour=2000, duty_source="test duty",
                     candidates=[_candidate()]), **updates)


def test_downward_work_is_positive_and_limits_are_independent():
    second = _candidate(model="D-2", max_speed_m_s=.9, max_energy_J=1.4, max_energy_J_h=2850,
                        max_effective_mass_kg=2, stroke_mm=5.5)
    inputs = _duty(candidates=[_candidate(), second])
    result = screen_damper_duty(DamperDuty.model_validate(inputs))
    assert result == screen_damper_duty(inputs) == json.loads(json.dumps(result, allow_nan=False))
    assert result["request"] == inputs
    assert result["status"] == "hold" and not result["production_release"] and result["selection"] is None
    assert result["conflicts"] == ["model_conflict"] and not result["missing"]
    assert result["demand"] == dict(impact_speed_m_s=1, compression_mm=5, gravity_along_motion_N=20,
                                    kinetic_energy_J=1, propelling_energy_J=.5, energy_J=1.5,
                                    effective_mass_kg=3, energy_J_h=3000)
    first, second = result["candidates"]
    assert first["matches_native_model"] and not first["matches_purchase_model"]
    assert second["matches_purchase_model"] and not second["matches_native_model"]
    assert first["status"] == "hold" and not first["missing"] and not first["exceeded"]
    assert {"speed_energy_curve", "reset_time", "effective_mass_definition"} <= set(first["pending"])
    assert first["margins"] == dict(impact_speed_m_s=0, energy_J=0, energy_J_h=0, effective_mass_kg=0,
                                    stroke_mm=1, usable_stroke_mm=0)
    assert second["status"] == "exceeded"
    assert set(second["exceeded"]) == {"impact_speed_m_s", "energy_J", "energy_J_h", "effective_mass_kg",
                                       "usable_stroke_mm"}
    assert second["margins"] == dict(impact_speed_m_s=-.1, energy_J=-.1, energy_J_h=-150,
                                     effective_mass_kg=-1, stroke_mm=.5, usable_stroke_mm=-.5)


@pytest.mark.parametrize(("force", "work", "effective"), [(0, 0, 2), (80, .4, 2.8)])
def test_horizontal_does_not_infer_gravity_or_use_rated_travel(force, work, effective):
    result = screen_damper_duty(_duty(direction="horizontal", gravity_m_s2=None, assisting_force_N=force,
                                      purchase_model="D-1", candidates=[_candidate(stroke_mm=40)]))
    assert not result["missing"] and not result["conflicts"]
    assert result["demand"]["propelling_energy_J"] == work
    assert result["demand"]["effective_mass_kg"] == effective
    assert result["status"] == "hold" and result["candidates"][0]["status"] == "hold"


def test_no_duty_or_ratings_are_inferred_from_model_identity():
    result = screen_damper_duty({"occurrence": "Damper"})
    assert {"purchase_model", "native_model", "candidates", "duty_source", "impacts_per_hour"} <= set(result["missing"])
    assert not result["candidates"] and all(v is None for v in result["demand"].values())
    result = screen_damper_duty(_duty(duty_source=None, native_source=None, candidates=[{"model": "D-1"}]))
    assert {"duty_source", "native_source"} <= set(result["missing"])
    row, = result["candidates"]
    assert not row["margins"] and row["status"] == "hold"
    assert {"manufacturer", "rating_source", "max_energy_J", "reserve_mm"} <= set(row["missing"])


@pytest.mark.parametrize("key", ["direction", "moving_mass_kg", "gravity_m_s2", "assisting_force_N",
                                  "impact_speed_m_s", "compression_mm"])
def test_partial_load_does_not_become_a_complete_energy(key):
    result = screen_damper_duty(_duty(**{key: None}))
    assert key in result["missing"]
    row, = result["candidates"]
    for quantity in ("energy_J", "energy_J_h", "effective_mass_kg"):
        assert result["demand"][quantity] is None and quantity not in row["margins"]
    assert ("impact_speed_m_s" in row["margins"]) == (key != "impact_speed_m_s")
    assert ("stroke_mm" in row["margins"]) == (key != "compression_mm")


def test_missing_frequency_and_reserve_do_not_hide_known_overtravel():
    result = screen_damper_duty(_duty(impacts_per_hour=None, candidates=[_candidate(stroke_mm=4, reserve_mm=None)]))
    assert result["demand"]["energy_J_h"] is None and "impacts_per_hour" in result["missing"]
    row, = result["candidates"]
    assert row["exceeded"] == ["stroke_mm"] and row["missing"] == ["reserve_mm"]
    assert "usable_stroke_mm" not in row["margins"] and "energy_J_h" not in row["margins"]


def test_hourly_excess_is_independent_of_per_hit_energy():
    row, = screen_damper_duty(_duty(impacts_per_hour=2001))["candidates"]
    assert row["exceeded"] == ["energy_J_h"] and row["margins"]["energy_J_h"] == -1.5


def test_no_floating_point_false_deficit_at_decimal_boundary():
    row, = screen_damper_duty(_duty(compression_mm=.2, candidates=[_candidate(stroke_mm=.3, reserve_mm=.1)]))["candidates"]
    assert row["margins"]["usable_stroke_mm"] == 0 and not row["exceeded"]


@pytest.mark.parametrize("patch", [
    {"extra": 1}, {"moving_mass_kg": 0}, {"duty_source": "  "}, {"direction": "up"},
    {"compression_mm": True}, {"impact_speed_m_s": 0}, {"assisting_force_N": -1},
    {"gravity_m_s2": "9.81"}, {"impacts_per_hour": 0}, {"impacts_per_hour": float("nan")},
    {"moving_mass_kg": float("inf")}, {"impact_speed_m_s": 1e308}, {"impact_speed_m_s": 1e-299},
    {"candidates": [_candidate(), _candidate(model=" d-1 ")]}, {"candidates": [_candidate(reserve_mm=6)]},
    {"candidates": [_candidate(max_energy_J=False)]}, {"candidates": [_candidate(max_effective_mass_kg=-5)]},
    {"candidates": [_candidate(max_speed_m_s=float("inf"))]}, {"candidates": [_candidate(safe=True)]},
])
def test_invalid_or_unrepresentable_inputs_are_rejected(patch):
    with pytest.raises(ValueError):
        screen_damper_duty(_duty(**patch))


def test_revalidate_mutated_candidate():
    req = DamperDuty.model_validate(_duty())
    req.candidates[0].reserve_mm = -1
    with pytest.raises(ValueError):
        screen_damper_duty(req)
