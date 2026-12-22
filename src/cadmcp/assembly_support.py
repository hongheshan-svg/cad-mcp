"""Bind self-weight screening to one assembly configuration and installation."""
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictBool

from .drawing_delivery import Digest, Label
from .ir.assembly_resolve import apply
from .ir.common import Strict
from .learn.records import assembly_reference_summary
from .stepped_joint import _rigid_matrix
from .support_envelope import SupportCheck, VerticalCase, _Coord, support_envelope

_XYZ = Annotated[list[_Coord], Field(min_length=3, max_length=3)]
_Row = Annotated[list[_Coord], Field(min_length=4, max_length=4)]


# Read only the relevant fields of a normalized learning record.
class ComponentObservation(BaseModel):
    name: Label
    file: str = ""
    configuration: str | None = None
    suppressed: StrictBool | None = None


class CenterObservation(BaseModel):
    status: Label
    configuration: str | None = None
    frame: str | None = None
    xyz_mm: _XYZ | None = None
    reason: str | None = None


class Snapshot(BaseModel):
    source_sha256: Digest | None = None


class AssemblyObservation(BaseModel):
    kind: Literal["assembly"]
    file: Label
    status: str
    errors: list
    configuration: Label | None = None
    mass_kg: float | None = Field(default=None, strict=True, allow_inf_nan=False, le=1e9)
    components: list[ComponentObservation] = Field(max_length=100_000)
    unresolved_references: list[Label] | None = None
    assembly_center: CenterObservation | None = None
    readback_snapshot: Snapshot | None = None


class InstalledPart(Strict):
    file: Label
    configuration: Label


class Contact(Strict):
    owner: Label
    document_xyz_mm: _XYZ


class Installation(Strict):
    basis: Label
    configuration: Label
    source_sha256: Digest
    active: dict[Label, InstalledPart] = Field(min_length=1, max_length=100_000)
    contacts: dict[Label, Contact] = Field(min_length=3, max_length=16)
    document_to_floor_mm: list[_Row] = Field(min_length=4, max_length=4)
    gravity_m_s2: float = Field(strict=True, gt=0, le=100, allow_inf_nan=False)


class AssemblySupport(Strict):
    record: AssemblyObservation
    configuration: Label
    required_supports: list[Label] = Field(min_length=1, max_length=16)
    installation: Installation | None = None


def check_assembly_support(request: AssemblySupport) -> dict:
    record, setup = request.record, request.installation
    required = set(request.required_supports)
    if len(required) != len(request.required_supports):
        raise ValueError("duplicate required support owner")
    summary = assembly_reference_summary([c.model_dump() for c in record.components],
                                         record.unresolved_references)
    blockers = []
    if record.status != "ok" or record.errors:
        blockers.append("readback_incomplete")
    if record.configuration != request.configuration:
        blockers.append("configuration_mismatch")
    if not record.mass_kg or record.mass_kg < 0:
        blockers.append("missing_positive_mass")
    center = record.assembly_center
    if not center or center.status != "observed" or center.xyz_mm is None:
        blockers.append("center_unavailable")
    elif center.configuration != request.configuration or center.frame != "active_document":
        blockers.append("center_scope_mismatch")
    if (record.unresolved_references is None or summary["active_unresolved"]
            or summary["unclassified_unresolved"]):
        blockers.append("references_incomplete")
    if summary["unknown_count"] or len({c.name for c in record.components}) != len(record.components):
        blockers.append("ambiguous_components")
    active = {c.name: c for c in record.components if c.suppressed is False}
    missing = sorted(required - active.keys())
    if missing:
        blockers.append("support_not_active")
    digest = record.readback_snapshot and record.readback_snapshot.source_sha256
    if not digest:
        blockers.append("missing_source_hash")
    if not setup:
        blockers.append("installation_required")
    else:
        if setup.configuration != request.configuration:
            blockers.append("installation_configuration_mismatch")
        if digest != setup.source_sha256:
            blockers.append("installation_hash_mismatch")
        if setup.active.keys() != active.keys() or any(
            (row.file, row.configuration) != (active[k].file, active[k].configuration)
            for k, row in setup.active.items()
        ):
            blockers.append("active_manifest_mismatch")
        if {p.owner for p in setup.contacts.values()} != required:
            blockers.append("contact_owners_mismatch")
        transform = _rigid_matrix(setup.document_to_floor_mm)
        contacts = {k: apply(transform, tuple(p.document_xyz_mm)) for k, p in setup.contacts.items()}
        if any(abs(p[2]) > 1e-4 for p in contacts.values()):
            blockers.append("contact_off_floor")
    result = dict(ok=True, scope="assembly_self_weight_only", file=record.file, source_sha256=digest,
                  configuration=record.configuration, missing_active_supports=missing, references=summary,
                  blockers=blockers, calculation=None, source_verified=False, production_release=False)
    if blockers:
        return result
    xyz = apply(transform, tuple(center.xyz_mm))
    if xyz[2] <= 0:
        blockers.append("center_not_above_floor")
        return result
    case = VerticalCase(name="self_weight", basis=setup.basis, resultant_xy_mm=list(xyz[:2]),
                        downward_n=record.mass_kg * setup.gravity_m_s2)
    result["center_floor_mm"] = list(xyz)
    result["mass_kg"] = record.mass_kg
    result["gravity_m_s2"] = setup.gravity_m_s2
    result["calculation"] = support_envelope(SupportCheck(
        contact_basis=setup.basis, contacts_xy_mm={k: list(v[:2]) for k, v in contacts.items()}, cases=[case]))
    return result
