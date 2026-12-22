"""Assembly spec. Placement is by named coordinate systems only — no face picking."""
from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, field_validator, model_serializer, model_validator

from .common import FileName, Num, Strict, Vec3
from .parameter_link import ParameterLink


class Placement(Strict):
    """Align component reference `align` onto `to` ("<component_id>.<CS_name>" or
    "ASM.CS_Origin"), then apply offset (mm, in `to` frame) and rotate (deg, XYZ)."""
    align: str = "CS_Origin"
    to: str = "ASM.CS_Origin"
    offset: Vec3 = (0.0, 0.0, 0.0)
    rotate: Vec3 = (0.0, 0.0, 0.0)
    mode: Literal["coordinate", "fixed", "offset_csys"] = Field(
        "coordinate", description="offset_csys uses an editable assembly coordinate system on supporting CAD targets")


class LinearArray(Strict):
    count: Num
    step: Vec3 = Field(description="offset between instances, mm, in assembly frame")


class NativeVersion(Strict):
    """Required identity of a workspace file used for planning the assembly."""
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    configuration: str = Field(min_length=1, pattern=r"\S")


class ComponentSpec(Strict):
    id: str = Field(description="unique instance id, used in placements and BOM balloons")
    source: str = Field(description='"part:<name>" (built in this session), "asm:<name>", "lib:<code>" (standard library) or "file:<path>"')
    place: Placement | None = Field(None, description="omit → fixed at assembly origin")
    array: LinearArray | None = None
    expected_native: NativeVersion | None = None

    @model_serializer(mode="wrap")
    def _serialize_component(self, handler):
        data = handler(self)
        if self.expected_native is None:
            data.pop("expected_native", None)
        return data

    @model_validator(mode="after")
    def _src(self):
        if self.source.split(":", 1)[0] not in ("part", "asm", "lib", "file") or ":" not in self.source:
            raise ValueError(f"{self.id}: source must be part:/asm:/lib:/file:")
        if self.expected_native is not None and not self.source.startswith("file:"):
            raise ValueError("expected_native requires a workspace file source")
        return self


class BomExtra(Strict):
    """不建模、只进明细表的件（角码、T 型螺母、螺钉、扎带…）。"""
    source: str = Field(description='"lib:<code>"')
    qty: Num
    note: str = ""


_Coordinate = Annotated[float, Field(strict=True, allow_inf_nan=False)]
_Length = Annotated[float, Field(strict=True, allow_inf_nan=False, gt=0.02)]
_EdgeSize = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=0)]


class InsertSite(Strict):
    """One cylindrical insert seated against a flat bore bottom, in assembly mm."""
    seat: str = Field(strict=True, min_length=1)
    insert: str = Field(strict=True, min_length=1)
    entry_mm: tuple[_Coordinate, _Coordinate, _Coordinate]
    inward: tuple[_Coordinate, _Coordinate, _Coordinate]
    bore_diameter_mm: _Length
    depth_mm: _Length
    depth_parameter: str | None = Field(None, min_length=1, description="Assembly parameter driving nominal bore depth")
    entry_chamfer_mm: _EdgeSize = 0
    insert_diameter_mm: _Length
    length_mm: _Length
    length_parameter: str | None = Field(None, min_length=1, description="Assembly parameter driving nominal insert length")
    end_round_mm: _EdgeSize = 0

    @model_validator(mode="after")
    def _geometry(self):
        if self.seat == self.insert or any(key.strip() != key for key in (self.seat, self.insert)):
            raise ValueError("insert site requires two distinct instance IDs without surrounding whitespace")
        if abs(math.hypot(*self.inward) - 1) > 1e-8:
            raise ValueError("insert site requires a unit inward direction")
        if self.insert_diameter_mm > self.bore_diameter_mm:
            raise ValueError("insert exceeds bore diameter")
        if self.entry_chamfer_mm >= self.depth_mm:
            raise ValueError("entry chamfer leaves no bore wall")
        if 2 * self.end_round_mm >= min(self.length_mm, self.insert_diameter_mm):
            raise ValueError("end rounds leave no cylinder or end disk")
        return self


class DrillProfile(Strict):
    """Two conical bands and a flat terminal disk. Depths start at the joint plane."""
    model_config = ConfigDict(revalidate_instances="always")

    mouth_diameter_mm: _Length
    entrance_depth_mm: _Length
    end_depth_mm: _Length
    end_diameter_mm: _Length


class ClearanceGroove(Strict):
    """Round groove in the joint plane cutting the small clearance bore."""
    model_config = ConfigDict(revalidate_instances="always")

    basis: str = Field(strict=True, min_length=1, description="Source of this specific groove requirement")
    offset_mm: tuple[_Coordinate, _Coordinate, _Coordinate] = Field(
        description="Assembly-frame perpendicular from hole entry to groove axis. "
                    "The groove runs normal to both this vector and inward.")
    radius_mm: float = Field(strict=True, gt=0, allow_inf_nan=False)

    @field_validator("basis")
    @classmethod
    def _source(cls, value):
        if value != value.strip():
            raise ValueError("expected a groove basis without surrounding whitespace")
        return value

    @field_validator("offset_mm", mode="before")
    @classmethod
    def _ordered_vector(cls, value):
        if not isinstance(value, (list, tuple)):
            raise ValueError("expected an ordered groove offset vector")
        return value


class NotchFit(Strict):
    """Finished edge departures from the tapped part's local low/high span limits."""
    notch: str = Field(min_length=1, pattern=r"^\S(?:.*\S)?$")
    axis: Literal["x", "y"]
    basis: str = Field(min_length=1, pattern=r"^\S(?:.*\S)?$")
    notch_inward_mm: tuple[_EdgeSize, _EdgeSize]
    insert_outward_mm: tuple[_EdgeSize, _EdgeSize]
    offset_bound_mm: _EdgeSize
    required_gap_mm: float = Field(strict=True, allow_inf_nan=False, gt=0)

    @field_validator("notch_inward_mm", "insert_outward_mm", mode="before")
    @classmethod
    def _ordered(cls, value):
        if not isinstance(value, (list, tuple)):
            raise ValueError("expected an ordered pair of low and high edge limits")
        return value


class MountingSite(Strict):
    """Nominal bore spans in assembly mm. Only an explicit plain hole omits the seat."""
    model_config = ConfigDict(revalidate_instances="always")

    tap: str = Field(min_length=1, description="Top-level drilled part instance ID")
    plate: str = Field(min_length=1, description="Top-level clearance hole part instance ID")
    entry_mm: tuple[_Coordinate, _Coordinate, _Coordinate] = Field(description="Drill entry at joint plane")
    inward: tuple[_Coordinate, _Coordinate, _Coordinate] = Field(description="Unit vector into drilled part")
    drill_diameter_mm: _Length
    drill_depth_mm: _Length = Field(description="Depth to the end of the cylindrical wall from the joint plane")
    drill_profile: DrillProfile | None = Field(
        None, description="Explicit conical entrance, straight wall, truncated end cone and flat disk. "
                          "Omit to require an uninterrupted cylinder starting at the joint plane.")
    clearance_diameter_mm: _Length
    clearance_groove: ClearanceGroove | None = Field(
        None, description="Round groove locally interrupting the counterbore's clearance wall at the joint. "
                          "Omit to require a full cylindrical clearance wall.")
    web_mm: _Length = Field(description="Clearance length from joint to shoulder, or full thickness for plain holes")
    hole_type: Literal["counterbore", "plain"] = "counterbore"
    seat_diameter_mm: _Length | None = None
    seat_depth_mm: _Length | None = None
    notch_fit: NotchFit | None = None

    @model_validator(mode="after")
    def _geometry(self):
        if self.tap == self.plate or abs(math.hypot(*self.inward) - 1) > 1e-8:
            raise ValueError("mounting site requires distinct parts and a unit inward direction")
        if self.drill_diameter_mm >= self.clearance_diameter_mm:
            raise ValueError("expected drill smaller than clearance")
        if self.drill_profile is not None:
            profile = self.drill_profile
            if min(self.drill_diameter_mm - profile.end_diameter_mm,
                   profile.mouth_diameter_mm - self.drill_diameter_mm,
                   self.drill_depth_mm - profile.entrance_depth_mm,
                   profile.end_depth_mm - self.drill_depth_mm) <= 0.02:
                raise ValueError("invalid drill profile diameters or axial order")
        if self.hole_type == "plain":
            if self.seat_diameter_mm is not None or self.seat_depth_mm is not None:
                raise ValueError("plain mounting site must not specify a counterbore")
        elif (self.seat_diameter_mm is None or self.seat_depth_mm is None
              or self.clearance_diameter_mm >= self.seat_diameter_mm):
            raise ValueError("expected a counterbore depth and a diameter larger than clearance")
        if self.clearance_groove is not None:
            groove = self.clearance_groove
            offset = math.hypot(*groove.offset_mm)
            radius = self.clearance_diameter_mm / 2
            if (self.hole_type != "counterbore" or groove.radius_mm >= self.web_mm
                    or not max(radius - groove.radius_mm, groove.radius_mm) < offset < radius):
                raise ValueError("clearance groove must locally cross one side of a counterbored clearance wall")
            if abs(math.fsum(u * (x / offset) for u, x in zip(self.inward, groove.offset_mm))) > 1e-8:
                raise ValueError("clearance groove offset must be perpendicular to inward")
        return self

    @model_serializer(mode="wrap")
    def _serialize_site(self, handler):
        # Preserve hashes of unmodified schedules and assembly specifications.
        data = handler(self)
        if self.drill_profile is None:
            data.pop("drill_profile", None)
        if self.clearance_groove is None:
            data.pop("clearance_groove", None)
        if self.notch_fit is None:
            data.pop("notch_fit", None)
        return data


class AssemblySpec(Strict):
    kind: Literal["assembly"] = "assembly"
    name: FileName
    part_no: str
    title: str
    parameters: dict[str, Num] = {}
    parameter_links: list[ParameterLink] = Field(
        default_factory=list, description="Cross-model driving formulas for this assembly and its registered direct components")
    components: list[ComponentSpec] = Field(min_length=1)
    mounting_sites: list[MountingSite] = Field(
        default_factory=list, description="Verify native counterbored or explicit plain mounting sites before drawing and release")
    insert_sites: list[InsertSite] = Field(
        default_factory=list, description="Verify a cylindrical insert and its flat seat from measured faces")
    properties: dict[str, str] = {}
    bom_extras: list[BomExtra] = Field([], description="只进 BOM 不建模的紧固件/附件")

    @model_validator(mode="after")
    def _ids(self):
        scope = {self.name, *(c.source.split(":", 1)[1] for c in self.components
                              if c.source.startswith(("part:", "asm:")))}
        for link in self.parameter_links:
            if any(ref.model not in scope for ref in (link.target, *link.inputs.values())):
                raise ValueError("parameter links require this assembly or a direct registered component")
        if any(s.depth_parameter or s.length_parameter for s in self.insert_sites):
            from ..expr import resolve_parameters

            values = resolve_parameters(self.parameters)
            for site in self.insert_sites:
                for key, nominal in ((site.depth_parameter, site.depth_mm), (site.length_parameter, site.length_mm)):
                    if key is not None and (key not in values or not math.isclose(
                            values[key], nominal, rel_tol=0, abs_tol=1e-8)):
                        raise ValueError(f"insert site nominal does not match assembly parameter {key!r}")
        ids = [c.id for c in self.components]
        dup = {i for i in ids if ids.count(i) > 1}
        if dup:
            raise ValueError(f"duplicate component ids: {sorted(dup)}")
        for c in self.components:
            if c.place and c.place.to.split(".", 1)[0] not in ({"ASM"} | set(ids)):
                raise ValueError(f"{c.id}: placement target {c.place.to!r} unknown")
        arrays = {c.id for c in self.components if c.array}
        for site in self.insert_sites:
            for key in (site.seat, site.insert):
                base, _, index = key.rpartition("#")
                # Array counts may be expressions. Verify the expanded instance at resolution.
                if key not in ids and not (base in arrays and index.isdecimal() and not index.startswith("0")):
                    raise ValueError(f"unknown insert site instance {key!r}")
        return self
