"""Uniform single-solid payload estimates for registered product variants."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .learn.tripod import SupportVariant, _matrix
from .part_comparison import MassFrame

Magnitude = Annotated[float, Field(strict=True, ge=0, le=1e6, allow_inf_nan=False)]
Positive = Annotated[float, Field(strict=True, gt=1e-9, le=1e9, allow_inf_nan=False)]


class ModelPayload(Strict):
    sha256: Digest
    basis: Label
    center_error_mm: tuple[Magnitude, Magnitude, Magnitude]
    allowance_percent: float = Field(strict=True, gt=0, le=100, allow_inf_nan=False,
                                     description="均质件质量上浮百分数，含体积、密度与数值误差，须另给重心误差")


class NativePayload(ModelPayload):
    native: Label
    native_sha256: Digest
    configuration: Label
    frame: MassFrame
    volume_tolerance_mm3: Magnitude
    center_tolerance_mm: Magnitude

    @model_validator(mode="after")
    def bound(self):
        if (self.native_sha256, self.configuration) != (self.frame.sha256, self.frame.configuration):
            raise ValueError("mass frame must match the native file and export configuration")
        return self


class DensityPayload(ModelPayload):
    density_upper_kg_m3: Positive = Field(description="显式试算密度上界，缺少材料时禁止采用 CAD 默认密度")


class CarriedPart(SupportVariant):
    name: Label
    pose_basis: Label
    payload: NativePayload | DensityPayload

    @model_validator(mode="after")
    def registered(self):
        if self.sha256 != self.payload.sha256:
            raise ValueError("carried part must match its STEP payload")
        return self


def combined(main, extra):
    """Each alternative takes the shared parts once. No material is removed for overlaps."""
    members = [main, *extra]
    mass = math.fsum(m["mass_upper_kg"] for m in members)
    center = [math.fsum(m["mass_upper_kg"]*m["center_mm"][i] for m in members)/mass for i in range(3)]
    # Without lower mass bounds the actual center can approach any member's
    # center. Enclose the convex hull, including every input error box.
    errors = [max(abs(m["center_mm"][i]-x)+m["center_error_mm"][i] for m in members)
              for i, x in enumerate(center)]
    fixed = [math.fsum(m["mass_upper_kg"]*m["center_error_mm"][i] for m in members)/mass
             for i in range(3)]
    z_bounds = [min(m["center_mm"][2]-m["center_error_mm"][2] for m in members),
                max(m["center_mm"][2]+m["center_error_mm"][2] for m in members)]
    return dict(mass_upper_kg=mass, center_mm=center, center_error_mm=errors,
                center_error_at_upper_masses_mm=fixed, center_z_bounds_mm=z_bounds,
                sha256=main["sha256"], basis="各件质量上限之和，重心范围覆盖全部单件误差框")


def _integrate(body):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    error = BRepGProp.VolumeProperties_s(body, props, 1e-9, True)
    volume = props.Mass()
    center = list(props.CentreOfMass().Coord())
    if (not 0 <= error <= 1e-8 or not math.isfinite(volume) or volume <= 0
            or not all(map(math.isfinite, center))):
        raise ValueError("cannot resolve STEP volume and centroid")
    return volume, center, error


def estimate(source, variant, body):
    """Compare in process coordinates, keeping export discrepancies outside the supplied allowance."""
    if source.sha256 != variant.sha256:
        raise ValueError("registered STEP digest mismatch")
    volume, center, error = _integrate(body)
    info = dict(step_volume_mm3=volume, step_centroid_mm=center, integration_estimate=error,
                sha256=variant.sha256, allowance_percent=source.allowance_percent, basis=source.basis,
                evidence="trial", uniform_density_assumed=True, production_release=False)
    errors = list(source.center_error_mm)
    if isinstance(source, NativePayload):
        frame = source.frame
        mounted = [math.fsum(a*b for a, b in zip(row, [*frame.center_mm, 1.], strict=True))
                   for row in _matrix(variant.transform)]
        delta = math.dist(center, mounted)
        dv = abs(volume-frame.volume_mm3)
        info.update(method="native_frame", native_sha256=source.native_sha256,
                    configuration=source.configuration, material=frame.material, database=frame.database,
                    native_volume_mm3=frame.volume_mm3, native_mass_kg=frame.mass_kg,
                    native_center_mm=mounted, volume_difference_mm3=dv, center_difference_mm=delta)
        if dv > source.volume_tolerance_mm3 or delta > source.center_tolerance_mm:
            return dict(info, issue="native_step_mismatch")
        # Cover both centers, even if an input uncertainty is smaller than their difference.
        errors = [e+abs(a-b) for a, b, e in zip(center, mounted, errors, strict=True)]
        center = mounted
        volume = max(volume, frame.volume_mm3, frame.bodies[0].volume_mm3)
        density = frame.density
    else:
        info.update(method="density_trial")
        density = source.density_upper_kg_m3
    effective = volume*(1+source.allowance_percent/100)
    upper = math.nextafter(effective*density/1e9, math.inf)
    if not 1e-9 < upper <= 1e9 or max(errors) > 1e6 or max(map(abs, center)) > 1e6:
        raise ValueError("model payload is outside the supported bounds")
    return dict(info, density_kg_m3=density, effective_volume_mm3=effective, mass_upper_kg=upper,
                center_mm=center, center_error_mm=errors)
