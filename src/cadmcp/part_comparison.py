"""Compare measured properties of saved parts. No geometric or material certification."""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .materials import density_review

Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
VOLUME_TOLERANCE_MM3 = 0.0001


class Solid(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    volume_mm3: Positive
    area_mm2: Positive


class PartReading(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    configuration: str = Field(min_length=1)
    configurations: list[str]
    material: str
    database: str
    mass_kg: Positive
    volume_mm3: Positive
    override_mass: bool
    bodies: list[Solid] = Field(min_length=1)

    @model_validator(mode="after")
    def check(self):
        if (not all(s.strip() for s in self.configurations) or self.configuration not in self.configurations
                or len(self.configurations) != len(set(self.configurations))):
            raise ValueError("missing or ambiguous active configuration")
        if not math.isfinite(self.density) or self.density <= 0 or not math.isfinite(self.area):
            raise ValueError("invalid mass properties")
        return self

    @property
    def density(self):
        return self.mass_kg / self.volume_mm3 * 1e9

    @property
    def area(self):
        return sum(body.area_mm2 for body in self.bodies)


class MassFrame(PartReading):
    """Document and single-solid readings in part coordinates, at uniform density."""
    center_mm: list[Annotated[float, Field(allow_inf_nan=False)]] = Field(min_length=3, max_length=3)
    solid_center_mm: list[Annotated[float, Field(allow_inf_nan=False)]] = Field(min_length=3, max_length=3)
    inertia_diagonal_kg_m2: list[Positive] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def check_solid(self):
        if (len(self.bodies) != 1 or self.override_mass or not self.material.strip() or not self.database.strip()
                or math.isclose(self.density, 1., rel_tol=1e-8)
                or not _volume_equal(self.volume_mm3, self.bodies[0].volume_mm3)
                or math.dist(self.center_mm, self.solid_center_mm) > 1e-5):
            raise ValueError("need one material-assigned solid with matching mass properties")
        diag = self.inertia_diagonal_kg_m2
        if not math.isfinite(sum(diag)) or 2*max(diag) > sum(diag)*(1+1e-10):
            raise ValueError("impossible inertia diagonal")
        return self


def _volume_equal(a, b):
    return abs(Decimal(str(a)) - Decimal(str(b))) <= Decimal(str(VOLUME_TOLERANCE_MM3))


def _reading_issues(part):
    issues = []
    if not _volume_equal(sum(b.volume_mm3 for b in part.bodies), part.volume_mm3):
        issues.append("solid_volume")
    if len(part.bodies) != 1:
        issues.append("multiple_bodies")
    if part.override_mass:
        issues.append("mass_override")
    if math.isclose(part.density, 1., rel_tol=1e-8):
        issues.append("unit_density")
    if not part.material.strip() or not part.database.strip():
        issues.append("material_unknown")
    return issues


def compare_parts(original: PartReading, replica: PartReading) -> dict:
    """Preserve independent findings. A density inferred from mass is not a second measurement."""
    issues = []
    if original.sha256 == replica.sha256:
        issues.append("same_file_content")
    for label, part in (("original", original), ("replica", replica)):
        issues.extend(f"{label}.{issue}" for issue in _reading_issues(part))
    volume_equal = _volume_equal(original.volume_mm3, replica.volume_mm3)
    checks = dict(volume=volume_equal,
                  surface_area=math.isclose(original.area, replica.area, rel_tol=1e-9, abs_tol=1e-5),
                  mass=math.isclose(original.mass_kg, replica.mass_kg, rel_tol=1e-9, abs_tol=1e-9),
                  effective_density=math.isclose(original.density, replica.density, rel_tol=1e-8),
                  material_label=original.material == replica.material)
    issues.extend(name for name, equal in checks.items() if not equal)
    return dict(original=original.model_dump(), replica=replica.model_dump(),
                density_kg_m3=[original.density, replica.density],
                database_changed=original.database != replica.database,
                delta_volume_mm3=replica.volume_mm3 - original.volume_mm3,
                delta_area_mm2=replica.area - original.area, delta_mass_kg=replica.mass_kg - original.mass_kg,
                checks=checks, issues=issues, release=False)


class MaterialSample(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    code: str = Field(min_length=1, max_length=256, pattern=r"\S")
    reading: PartReading


class MaterialBatch(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    samples: list[MaterialSample] = Field(min_length=1, max_length=4096)


def review_material_batch(batch: MaterialBatch):
    """Screen effective densities, never assign a grade or promote a library value."""
    identities = {}
    for sample in batch.samples:
        part = sample.reading
        identities.setdefault((part.sha256, part.configuration), []).append(sample)
    labels, excluded = {}, []
    for (digest, config), samples in sorted(identities.items()):
        part = samples[0].reading
        issues = _reading_issues(part)
        if any(s.reading != part for s in samples[1:]):
            issues.append("inconsistent_readback")
        item = dict(sha256=digest, configuration=config, codes=sorted({s.code for s in samples}))
        if issues:
            excluded.append(dict(item, issues=issues))
            continue
        group = labels.setdefault(part.material.strip(), {})
        comparison = density_review(dict(kind="part", material=part.material.strip(),
                                         effective_density_kg_m3=part.density, volume_mm3=part.volume_mm3))
        group.setdefault(part.database.strip(), []).append(
            dict(item, density_kg_m3=part.density, density_review=comparison))

    def span(rows):
        values = [r["density_kg_m3"] for r in rows]
        lo, hi = min(values), max(values)
        return dict(count=len(values), range_kg_m3=[lo, hi],
                    conflict=not math.isclose(lo, hi, rel_tol=1e-8))

    materials = []
    for label, sources in sorted(labels.items()):
        databases = [dict(database=db, **span(rows), readings=rows) for db, rows in sorted(sources.items())]
        readings = [r for rows in sources.values() for r in rows]
        statuses = {r["density_review"]["status"] if r["density_review"] else "unavailable"
                    for r in readings}
        status = "review" if "review" in statuses else "unavailable" if "unavailable" in statuses else "match"
        materials.append(dict(material=label, **span(readings), library_status=status, databases=databases))
    return dict(samples=len(batch.samples), unique=len(identities), excluded=excluded, materials=materials,
                conflicting_labels=[m["material"] for m in materials if m["conflict"]],
                library_differences=[m["material"] for m in materials if m["library_status"] == "review"],
                missing_library_grades=[m["material"] for m in materials if m["library_status"] == "unavailable"],
                scope="supplied_effective_density_only", production_release=False)
