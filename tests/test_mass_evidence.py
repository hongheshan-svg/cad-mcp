from types import SimpleNamespace

import pytest

from cadmcp.learn.mass_evidence import measured_volume, review_mass


def sample():
    part = SimpleNamespace(part_no="P", material="45#", volume_mm3=100000., density=7850., mass_kg=.785)
    title = dict(code="P", material="45#", mass_text="kg 0.730")
    saved = dict(code="P", material=["45#", "archive"], volume=100000., mass_kg=.73, density=7300.)
    return part, 100000., title, saved


def test_density_discrepancy_localized_at_fixed_volume():
    report = review_mass(*sample())
    assert "trial_density_differs_from_effective" in report["issues"]
    assert "trial_volume_differs_from_step" not in report["issues"]
    assert report["delta_components_kg"] == pytest.approx(dict(volume_at_trial_density=0.,
        density_at_snapshot_volume=.055, trial_minus_snapshot=.055))
    assert report["printed_checks"]["snapshot"]["status"] == "consistent_with_rounding"
    assert report["printed_checks"]["trial"]["status"] == "different_beyond_rounding"
    assert report["status"] == "hold" and not report["production_release"] and not report["native_executed"]


def test_rounding_can_hide_volume_and_density_errors_at_once():
    part, step, title, saved = sample()
    title["mass_text"] = "0.79 kg"
    part.volume_mm3 += 100
    part.mass_kg = part.volume_mm3*part.density*1e-9
    saved.update(mass_kg=.7888, density=7888.)
    report = review_mass(part, step, title, saved)
    assert {"trial_volume_differs_from_step", "printed_rounding_masks_volume_difference",
            "trial_density_differs_from_effective"} <= set(report["issues"])
    delta = report["delta_components_kg"]
    assert delta["volume_at_trial_density"] == pytest.approx(.000785)
    assert delta["density_at_snapshot_volume"] == pytest.approx(-.0038)
    assert delta["trial_minus_snapshot"] == pytest.approx(.000785-.0038)


def test_placeholder_and_missing_mass_never_create_effective_density():
    part, step, title, saved = sample()
    saved.pop("mass_kg")
    saved["density"] = 1
    title["mass_text"] = "g 785.00"
    r = review_mass(part, step, title, saved)
    assert "snapshot" not in r["masses_kg"] and r["delta_components_kg"] is None
    assert r["densities_kg_m3"]["snapshot_effective"] is None
    assert "missing_snapshot_mass" in r["issues"]
    assert r["printed_checks"]["trial"]["printed_resolution_g"] == .01


def test_unmapped_grade_and_untrusted_field():
    part, step, title, saved = sample()
    title.update(material="A3", mass_text="710")
    part.material = "A3"
    saved["density"] = 1
    r = review_mass(part, step-100, title, saved)
    assert {"snapshot_volume_differs_from_step", "snapshot_density_inconsistent",
            "material_labels_differ", "no_exact_library_grade", "trial_ambiguous_printed_mass"} <= set(r["issues"])
    assert "step_at_library_density" not in r["masses_kg"]


@pytest.mark.parametrize("field,value", [("volume", None), ("volume", -5), ("mass_kg", True),
                                         ("density", float("nan")), ("mass_kg", float("inf")),
                                         ("code", "other"), ("material", [])])
def test_invalid_snapshot(field, value):
    part, step, title, saved = sample()
    saved[field] = value
    with pytest.raises(ValueError):
        review_mass(part, step, title, saved)


def test_bad_step_never_falls_back_to_snapshot():
    with pytest.raises(ValueError):
        measured_volume(b"not a solid")
