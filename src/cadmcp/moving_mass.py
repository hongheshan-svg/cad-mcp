"""Bind measured part frames to a complete set of moving leaf occurrences."""
from collections import defaultdict
from decimal import Decimal
import math

from pydantic import Field, model_validator

from .ir.assembly_resolve import apply, matmul
from .ir.common import Strict
from .joint_loads import CarriedPart, Row, Vector, _scale, _sum, validate_moving_names, validate_moving_scope
from .joint_preload import Positive, Source
from .materials import density_review
from .part_comparison import MassFrame
from .stepped_joint import _rigid_matrix


class MovingLeaf(Strict):
    instance: Source
    referenced_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    configuration: Source
    assembly_from_part_mm: tuple[Row, Row, Row, Row]


class PhysicalReading(Strict):
    """One actual installed item, in the corresponding part coordinate system."""
    instance: Source
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    configuration: Source
    model: Source
    record_id: Source
    basis: Source = Field(description="实物称重和重心测量记录，注明版本、附件和装配状态")
    datum: Source = Field(description="实测基准到所引用零件局部坐标的对应依据")
    mass_kg: Positive
    center_mm: Vector
    min_mm: Vector
    max_mm: Vector

    @model_validator(mode="after")
    def check_bounds(self):
        if self.mass_kg > 1e9 or any(lo >= hi or not lo <= c <= hi for lo, c, hi in
                                     zip(self.min_mm, self.center_mm, self.max_mm, strict=True)):
            raise ValueError("physical mass or center outside supported part bounds")
        return self


class WeighedPart(MovingLeaf):
    frame: PhysicalReading

    @model_validator(mode="after")
    def bind(self):
        _rigid_matrix(self.assembly_from_part_mm)
        if (self.instance, self.referenced_sha256, self.configuration) != (
                self.frame.instance, self.frame.sha256, self.frame.configuration):
            raise ValueError("physical reading does not match installed instance")
        return self


def validate_translation_scope(parts, names, states):
    validate_moving_names(parts, names, states)
    native = [p for p in parts if isinstance(p, CarriedPart)]
    validate_moving_scope(native, [p.instance for p in native], [])
    native_keys = {(p.referenced_sha256, p.configuration) for p in native}
    seen = set()
    for p in parts:
        if isinstance(p, WeighedPart):
            record = p.frame.record_id.strip().casefold()
            if record in seen or (p.referenced_sha256, p.configuration) in native_keys:
                raise ValueError("duplicate physical record or mixed evidence for one configuration")
            seen.add(record)


class CatalogMass(Strict):
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    configuration: Source
    model: Source
    basis: Source
    identity_confirmed: bool = Field(False, strict=True)
    low: Positive = Field(description="目录质量下界，给定 length_mm 时按 kg/m，否则按 kg/件")
    high: Positive = Field(description="同一单位的目录质量上界")
    length_mm: Positive | None = None
    bom_unit_kg: Positive | None = None

    @model_validator(mode="after")
    def ordered(self):
        if self.high < self.low:
            raise ValueError("reversed catalog mass range")
        return self


def _compare_catalog(entries, groups, frames, weighed):
    rows = []
    seen = set()
    for item in entries:
        key = item.sha256, item.configuration
        if key not in groups or key in seen:
            raise ValueError("each catalog entry must identify a distinct referenced configuration")
        seen.add(key)
        scale = Decimal(str(item.length_mm))/1000 if item.length_mm else Decimal(1)
        low, high = Decimal(str(item.low))*scale, Decimal(str(item.high))*scale
        samples = [(groups[key], frames.get(key))]
        if key in weighed:
            samples = [([name], weighed[key].get(name)) for name in groups[key]]
        for ids, frame in samples:
            value = frame.mass_kg if frame else item.bom_unit_kg
            issues = []
            if isinstance(frame, PhysicalReading) and frame.model != item.model:
                issues.append("model_mismatch")
            if not item.identity_confirmed:
                issues.append("identity_unconfirmed")
            if not frame:
                issues.append("missing_frame")
            delta = None
            if value is not None:
                mass = Decimal(str(value))
                delta = [float(low-mass), float(high-mass)]
                if not low <= mass <= high:
                    issues.append("mass_outside_range")
            source = "physical" if isinstance(frame, PhysicalReading) else "frame" if frame else "bom" if value else None
            rows.append(dict(model=item.model, basis=item.basis, instances=ids, issues=issues,
                             reference_kg=[float(low), float(high)], compared_kg=value,
                             compared_source=source,
                             reference_minus_compared_kg=delta))
    return rows


class AssemblyMassCheck(Strict):
    """Independent mass properties for exactly the same active CAD leaves."""
    basis: Source
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    configuration: Source
    instances: list[Source] = Field(min_length=1, max_length=2000)
    override_mass: bool = Field(strict=True)
    mass_kg: Positive
    center_mm: Vector = Field(description="整个装配体在装配坐标系下的重心，mm")
    mass_tolerance_kg: Positive
    center_tolerance_mm: Positive


class MovingMass(Strict):
    assembly_check: AssemblyMassCheck | None = None
    require_physical: list[Source] = Field(default_factory=list, max_length=2000,
                                           description="指定实例及其同文件同配置的全部实例均须逐件实测")
    physical: list[PhysicalReading] = Field(default_factory=list, max_length=2000)
    catalog: list[CatalogMass] = Field(default_factory=list, max_length=2000)
    basis: Source
    moving_instances: list[Source] = Field(min_length=1, max_length=2000)
    occurrences: list[MovingLeaf] = Field(min_length=1, max_length=2000)
    moving_from_assembly_mm: tuple[Row, Row, Row, Row]
    frames: list[MassFrame] = Field(default_factory=list, max_length=2000)

    @model_validator(mode="after")
    def scope(self):
        _rigid_matrix(self.moving_from_assembly_mm)
        for leaf in self.occurrences:
            _rigid_matrix(leaf.assembly_from_part_mm)
        names = [leaf.instance for leaf in self.occurrences]
        for ids in (names, self.moving_instances):
            if len({name.strip().casefold() for name in ids}) != len(ids):
                raise ValueError("duplicate moving instance")
        if set(names) != set(self.moving_instances):
            raise ValueError("moving instance scope differs from active leaf readback")
        if check := self.assembly_check:
            if len(check.instances) != len(names) or set(check.instances) != set(names):
                raise ValueError("assembly readback must cover exactly the active moving leaves")
            if self.physical or self.require_physical:
                raise ValueError("compare CAD assembly with CAD frames only")
        return self


def moving_properties(parts):
    rows = [dict(instance=p.instance, sha256=p.referenced_sha256, configuration=p.configuration,
                 center_mm=apply(p.assembly_from_part_mm, p.frame.center_mm), mass_kg=p.frame.mass_kg,
                 **(dict(record_id=p.frame.record_id, model=p.frame.model) if isinstance(p, WeighedPart) else {}))
            for p in parts]
    mass = math.fsum(r["mass_kg"] for r in rows)
    center = _scale(_sum([_scale(r["center_mm"], r["mass_kg"]) for r in rows]), 1/mass)
    return rows, mass, center


def _density_sensitivity(parts, rows, mass, center):
    """Only replace density in known, uniform CAD solids. Preserve weighed items."""
    groups = {}
    physical = []
    alternative = []
    for part, row in zip(parts, rows, strict=True):
        if isinstance(part, WeighedPart):
            physical.append(part.instance)
            alternative.append(row["mass_kg"])
            continue
        key = part.referenced_sha256, part.configuration
        if key not in groups:
            frame = part.frame
            grade = frame.material.strip()
            comparison = density_review(dict(kind="part", material=grade,
                                             effective_density_kg_m3=frame.density, volume_mm3=frame.volume_mm3))
            status = comparison["status"] if comparison else "unavailable"
            unit = comparison["library_mass_kg"] if status == "review" else frame.mass_kg
            groups[key] = dict(sha256=key[0], configuration=key[1], material=grade, database=frame.database,
                               status=status, instances=[], density_review=comparison, cad_unit_kg=frame.mass_kg,
                               scenario_unit_kg=unit)
        group = groups[key]
        group["instances"].append(part.instance)
        alternative.append(group["scenario_unit_kg"])

    for group in groups.values():
        count = len(group["instances"])
        group.update(quantity=count, delta_kg=count * (group["scenario_unit_kg"] - group["cad_unit_kg"]))
    scenario_mass = math.fsum(alternative)
    shift = [math.fsum((m - r["mass_kg"]) * (r["center_mm"][i] - center[i])
                       for r, m in zip(rows, alternative, strict=True)) / scenario_mass for i in range(3)]
    return dict(groups=list(groups.values()), physical_unchanged=physical,
                unavailable_instances=[name for g in groups.values() if g["status"] == "unavailable"
                                       for name in g["instances"]],
                scenario_mass_kg=scenario_mass, delta_kg=scenario_mass - mass,
                absolute_change_sum_kg=math.fsum(abs(g["delta_kg"]) for g in groups.values()),
                scenario_center_mm=[a+b for a, b in zip(center, shift, strict=True)], center_shift_mm=shift,
                production_release=False)


def prepare_moving_mass(request: MovingMass):
    groups = defaultdict(list)
    for leaf in request.occurrences:
        groups[leaf.referenced_sha256, leaf.configuration].append(leaf.instance)
    frames = {}
    for frame in request.frames:
        key = frame.sha256, frame.configuration
        if key not in groups:
            raise ValueError("mass frame does not match any referenced file and configuration")
        if frames.setdefault(key, frame) != frame:
            raise ValueError("conflicting readings for one file and configuration")
    weighed = defaultdict(dict)
    records = set()
    required = set(request.require_physical)
    if len(required) != len(request.require_physical) or required - set(request.moving_instances):
        raise ValueError("physical measurement list must contain distinct moving instances")
    for key, names in groups.items():
        if required.intersection(names):
            if key in frames:
                raise ValueError("physical measurement required, remove the corresponding CAD frame")
            weighed[key] = {}
    for reading in request.physical:
        key = reading.sha256, reading.configuration
        record = reading.record_id.strip().casefold()
        if key not in groups or reading.instance not in groups[key]:
            raise ValueError("physical reading does not identify a referenced instance")
        if key in frames or reading.instance in weighed[key] or record in records:
            raise ValueError("duplicate physical record or mixed evidence for one configuration")
        weighed[key][reading.instance] = reading
        records.add(record)
    missing = []
    for key, ids in groups.items():
        if key in frames:
            continue
        absent = [name for name in ids if name not in weighed.get(key, {})]
        if absent:
            row = dict(sha256=key[0], configuration=key[1], instances=absent)
            if key in weighed:
                row["physical_required"] = True
            missing.append(row)
    result = dict(status="incomplete", production_release=False, basis=request.basis,
                  instance_count=len(request.occurrences), unique_readings=len(groups),
                  matched_readings=len(groups)-len(missing), missing=missing, mass_kg=None, center_mm=None,
                  translation_inputs=None, pending=["moving_scope", "actual_mass", "pose_and_frame"])
    parts = []
    for leaf in request.occurrences:
        key = leaf.referenced_sha256, leaf.configuration
        frame = frames.get(key) or weighed.get(key, {}).get(leaf.instance)
        if frame is None:
            continue
        pose = matmul(request.moving_from_assembly_mm, leaf.assembly_from_part_mm)
        cls = WeighedPart if isinstance(frame, PhysicalReading) else CarriedPart
        parts.append(cls(instance=leaf.instance, referenced_sha256=leaf.referenced_sha256,
                         configuration=leaf.configuration, frame=frame, assembly_from_part_mm=pose))
    if weighed:
        result["physical_instances"] = len(records)
        result["pending"].append("physical_measurement_review")
    if request.catalog:
        checks = _compare_catalog(request.catalog, groups, frames, weighed)
        result["catalog"] = checks
        if any(row["issues"] for row in checks):
            result["pending"].append("catalog_review")
            if not missing:
                result["status"] = "conflict"
            return result
    if missing:
        return result
    validate_translation_scope(parts, request.moving_instances, [])
    rows, mass, center = moving_properties(parts)
    if check := request.assembly_check:
        expected = apply(request.moving_from_assembly_mm, check.center_mm)
        delta = mass - check.mass_kg
        distance = math.dist(center, expected)
        issues = []
        if check.override_mass:
            issues.append("mass_override")
        if abs(delta) > check.mass_tolerance_kg:
            issues.append("mass_mismatch")
        if distance > check.center_tolerance_mm:
            issues.append("center_mismatch")
        result["assembly_check"] = dict(readback=check.model_dump(mode="json"), issues=issues,
                                        moving_center_mm=expected, leaves_minus_assembly_kg=delta,
                                        center_distance_mm=distance)
        if issues:
            result["pending"].append("assembly_mass_review")
            result["status"] = "conflict"
            return result
    sensitivity = _density_sensitivity(parts, rows, mass, center)
    result["density_sensitivity"] = sensitivity
    if any(g["status"] != "match" for g in sensitivity["groups"]):
        result["pending"].append("density_review")
    inputs = dict(moving_instances=request.moving_instances,
                  parts=[p.model_dump(mode="json") for p in parts if isinstance(p, CarriedPart)])
    if weighed:
        inputs["weighed_parts"] = [p.model_dump(mode="json") for p in parts if isinstance(p, WeighedPart)]
    result.update(status="review_only", mass_kg=mass, center_mm=center, translation_inputs=inputs)
    return result
