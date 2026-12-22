"""Rank measured alternatives for a rotating part at unchanged assembly poses."""
import math

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_loads import _cross, _sub, _unit_vector
from .joint_preload import Source
from .part_comparison import MassFrame
from .rotary_drive import RotaryDrive, plan_rotary_drive


class InertiaOption(Strict):
    label: Source
    frame: MassFrame


class InertiaStudy(Strict):
    baseline: RotaryDrive
    target_instance: Source = Field(description="替换此实例及所有同文件同构型的随动实例")
    basis: Source
    minimum_reduction_fraction: float = Field(strict=True, gt=0, lt=1)
    max_radial_center_shift_mm: float = Field(strict=True, ge=0, le=1e6)
    options: list[InertiaOption] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def check_options(self):
        if self.target_instance not in self.baseline.moving_instances:
            raise ValueError("target not in moving set")
        labels = {o.label.strip().casefold() for o in self.options}
        hashes = {o.frame.sha256 for o in self.options}
        if len(labels) != len(self.options) or len(hashes) != len(self.options):
            raise ValueError("duplicate option label or file")
        if hashes.intersection(p.referenced_sha256 for p in self.baseline.parts):
            raise ValueError("use independent files for candidates")
        return self


def compare_rotary_options(request: InertiaStudy) -> dict:
    base = request.baseline
    original = next(p.frame for p in base.parts if p.instance == request.target_instance)
    names = [p.instance for p in base.parts if p.frame.sha256 == original.sha256
             and p.configuration == original.configuration]
    before = plan_rotary_drive(base)
    lower = before["inertia_kg_m2"][0]
    axis = _unit_vector(base.axis)
    rows = []
    for i, option in enumerate(request.options):
        f = option.frame
        reasons = []
        if (f.material != original.material or f.database != original.database
                or not math.isclose(f.density, original.density, rel_tol=1e-7)):
            reasons.append("material_or_density")
        removed = (original.volume_mm3-f.volume_mm3)*len(names)
        if removed <= 0:
            reasons.append("no_volume_reduction")
        trial = base.model_dump()
        for p in trial["parts"]:
            if p["instance"] in names:
                p.update(frame=f, referenced_sha256=f.sha256, configuration=f.configuration)
        result = plan_rotary_drive(RotaryDrive.model_validate(trial))
        shift = math.hypot(*_cross(axis, _sub(result["center_mm"], before["center_mm"])))
        if shift > request.max_radial_center_shift_mm:
            reasons.append("radial_center_shift")
        upper = result["inertia_kg_m2"][1]
        reduction = 1-upper/lower if lower > 0 else None
        if reduction is None or reduction < request.minimum_reduction_fraction:
            reasons.append("inertia_target_unproven")
        rows.append(dict(index=i, label=option.label, sha256=f.sha256, configuration=f.configuration,
                         reasons=reasons, extra_removed_mm3=removed, radial_center_shift_mm=shift,
                         inertia_kg_m2=result["inertia_kg_m2"], reduction_lower_fraction=reduction,
                         mass_kg=result["mass_kg"], sampled_abs_torque_upper_Nm=result["sampled_abs_torque_upper_Nm"]))
    best = min((r for r in rows if not r["reasons"]),
               key=lambda r: (r["extra_removed_mm3"], r["inertia_kg_m2"][1]), default=None)
    return dict(status="trial_only" if best else "no_candidate", production_release=False,
                basis=request.basis, moving_scope=base.basis, replaced_instances=names,
                baseline_inertia_kg_m2=before["inertia_kg_m2"], baseline_mass_kg=before["mass_kg"],
                trial=best["index"] if best else None, options=rows)
