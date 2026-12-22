"""Attribute trial mass differences without assigning a grade or trusting a title block."""
import math

from ..materials import MATERIALS
from .records import compare_mass_field
from .step_pair import _read, _volume
from .step_shoulders import measure_step_shoulders


def measured_volume(data):
    # Require a millimetre BREP binding as well as one valid imported solid.
    measure_step_shoulders(data)
    volume = _volume(_read(data))
    if volume <= 0:
        raise ValueError("nonpositive STEP volume")
    return volume


def _positive(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("expected a positive finite physical property")
    return value


def _same(a, b):
    # Numerical screening only, never a manufacturing tolerance.
    return math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-9)


def review_mass(part, step_mm3, title, saved):
    if (not part.part_no or not isinstance(saved, dict) or saved.get("code") != part.part_no
            or title["code"] != part.part_no):
        raise ValueError("expected matching part, title and physical snapshot")
    raw_material = saved.get("material")
    if isinstance(raw_material, list) and 1 <= len(raw_material) <= 2:
        raw_material = raw_material[0]
    if not isinstance(raw_material, str) or not raw_material.strip():
        raise ValueError("expected snapshot material")
    step = _positive(step_mm3)
    trial = _positive(part.volume_mm3)
    native = _positive(saved.get("volume"))
    density = _positive(part.density)
    printed = title["mass_text"]
    if len(printed) > 64:
        raise ValueError("unexpected title mass length")
    issues = ["snapshot_model_link_unverified"]
    if not title["material"] == raw_material == part.material:
        issues.append("material_labels_differ")
    if not _same(trial, step):
        issues.append("trial_volume_differs_from_step")
    if not _same(native, step):
        issues.append("snapshot_volume_differs_from_step")
    reference = MATERIALS.get(part.material, {}).get("density")
    if reference is None:
        issues.append("no_exact_library_grade")
    elif not _same(reference, density):
        issues.append("trial_density_differs_from_library")

    predictions = {"trial": _positive(part.mass_kg),
                   "step_at_trial_density": _positive(step * density * 1e-9)}
    if reference is not None:
        predictions["step_at_library_density"] = _positive(step * reference * 1e-9)
    recorded = saved.get("density")
    if recorded is not None:
        _positive(recorded)
    effective = None
    components = None
    if saved.get("mass_kg") is None:
        # Some old exports have density=1 and no mass. Never invent a mass from it.
        issues.append("missing_snapshot_mass")
    else:
        mass = predictions["snapshot"] = _positive(saved["mass_kg"])
        effective = _positive(mass / native * 1e9)
        if recorded is not None and not _same(recorded, effective):
            issues.append("snapshot_density_inconsistent")
        if not _same(density, effective):
            issues.append("trial_density_differs_from_effective")
        components = dict(volume_at_trial_density=(trial-native)*density*1e-9,
                          density_at_snapshot_volume=native*(density-effective)*1e-9,
                          trial_minus_snapshot=part.mass_kg-mass)
        if not all(math.isfinite(x) for x in components.values()):
            raise ValueError("physical property overflow")

    comparisons = {}
    for name, value in predictions.items():
        result = compare_mass_field(printed, value, native_resolution_kg=0)
        comparisons[name] = result
        if result["status"] != "consistent_with_rounding":
            issues.append(name+"_"+result["status"])
    if (components is not None and not _same(trial, native)
            and all(comparisons[k]["status"] == "consistent_with_rounding" for k in ("snapshot", "trial"))):
        issues.append("printed_rounding_masks_volume_difference")
    return dict(status="hold", production_release=False, native_executed=False, issues=issues,
                bevel_finish_losses_mm3=getattr(part, "bevel_finish_losses_mm3", {}),
                title=title, snapshot_material=raw_material, trial_material=part.material,
                volumes_mm3=dict(step=step, trial=trial, snapshot=native, trial_minus_step=trial-step,
                                 snapshot_minus_step=native-step),
                densities_kg_m3=dict(trial=density, library=reference, snapshot_field=recorded,
                                     snapshot_effective=effective),
                masses_kg=predictions, printed_checks=comparisons, delta_components_kg=components)
