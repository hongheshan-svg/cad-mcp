"""Build test targets from reopened contact solids. No native or retention credit."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .grip_drive import Nonnegative, Positive, _q, _up
from .grip_loss import LossCase
from .ir.common import Strict
from .jaw_load import PadPressure, PreloadTrial, _contact_bounds, _phases, _test_plan


class TrialDuty(Strict):
    native_sha256: Digest
    configuration: Label
    step_sha256: Digest
    basis: Label = Field(description="质量或均质密度假设、体积形心偏差、工况和界面各项试算值依据")
    mass_kg: Positive | None = None
    density_kg_m3: Positive | None = None
    allowance_fraction: float = Field(strict=True, ge=0, le=10, allow_inf_nan=False,
                                      description="附加质量和误差的相对上浮量，0.05 表示加 5%")
    vertical_axis: Literal["X", "Y", "Z"]
    vertical_accel_mm_s2: Nonnegative
    horizontal_accel_mm_s2: Nonnegative
    lever_error_mm: tuple[Nonnegative, Nonnegative, Nonnegative] = Field(
        description="各轴相对接触中点的力臂附加偏差上界，含体积形心到实际质心偏差和定位误差")
    friction_min: float = Field(strict=True, gt=0, le=5, allow_inf_nan=False)
    factor: float = Field(strict=True, gt=1, le=100, allow_inf_nan=False)
    loss_cases: dict[Label, LossCase] = Field(min_length=1, max_length=8)
    wall_limit_N: Positive | None = None
    torsion_arm_mm: Positive | None = None
    pad_pressure: PadPressure | None = None

    @model_validator(mode="after")
    def mass_source(self):
        if (self.mass_kg is None) == (self.density_kg_m3 is None):
            raise ValueError("supply either a trial mass or a density")
        return self


class JawTrialLoads(Strict):
    products: dict[Label, TrialDuty] = Field(min_length=2, max_length=8)
    preload_trials: dict[Label, PreloadTrial] = Field(min_length=1, max_length=16,
        description="全阶段同一单指预紧力假设，用于反求试验条件。不得据此判定失压保持或气爪选型")

    def bind(self, products):
        if self.products.keys() != products.keys():
            raise ValueError("load trials must cover every registered product exactly once")
        for key, duty in self.products.items():
            src = products[key].source
            if (src.native_sha256, src.configuration, src.sha256) != (
                    duty.native_sha256, duty.configuration, duty.step_sha256):
                raise ValueError("load trial product revision or configuration mismatch")


def _targets(duty, bands, contact, offset, lower):
    mass = (_q(duty.mass_kg) if duty.mass_kg is not None else
            _q(contact["product_volume_mm3"])*_q(duty.density_kg_m3)/10**9)
    upper = mass*(1+_q(duty.allowance_fraction))
    origin, lever, radius, outer, area = _contact_bounds(
        duty, contact["patches"], contact["product_center_mm"], offset, min(lower))
    normal, losses, rows, issues = _phases(duty, lever, radius, upper)
    missing = ["native_readback", "verified_duty", "closing_envelope", "retention"]
    if any(row["required_preload_N"] is None for row in rows):
        missing.append("torsion_envelope")
    if duty.wall_limit_N is None:
        missing.append("wall_limit")
    if duty.pad_pressure is None:
        missing.append("pad_pressure")
    return dict(contact=contact, mass_kg=float(mass), trial_upper_kg=_up(upper),
                contact_midpoint_mm=origin, lever_abs_mm=list(map(_up, lever)),
                half_span_lower_mm=float(radius), arm_ceiling_mm=outer, support_area_ceiling_mm2=area,
                nominal=normal, loss=losses, issues=issues, missing=missing,
                preload_trials=_test_plan(duty, normal, losses, _q(outer), bands=bands))


def summarize_trials(study, results):
    loads = study.grip
    if results.keys() != loads.products.keys():
        raise ValueError("incomplete contact trial set")
    stations = {}
    for station, seq in study.batches.items():
        bands = stations[station] = {}
        for name in loads.preload_trials:
            trials = {k: results[k]["preload_trials"][name] for k in dict.fromkeys(seq)}
            failures = {k: sorted(set(results[k]["issues"] + v["constraints"])) for k, v in trials.items()}
            arms = [trial["minimum_test_arm_mm"] for trial in trials.values()]
            bands[name] = dict(blockers={k: v for k, v in failures.items() if v},
                               minimum_test_arm_mm=None if None in arms else max(arms),
                               peak_normal_N=max(t["peak_normal_N"] for t in trials.values()),
                               selection_credit=False)
    return dict(scope="test_targets_only", assumptions=loads.model_dump(mode="json"),
                products=results, stations=stations, native_verified=False,
                motion_authorized=False, purchase_authorized=False, production_release=False)
