"""Reconcile occurrence state and rigid placement before comparing registered parts."""
from collections import Counter
from hashlib import sha256
from typing import Literal

from pydantic import Field, StrictBool, model_validator

from .drawing_delivery import Digest, Label
from .drawing_scope import spec_digest
from .ir.assembly_resolve import invert_rigid, matmul, same_frame
from .ir.common import Strict
from .jaw_pickup import Pose
from .ring_plate import RingFile
from .stepped_joint import _rigid_matrix


class FitMember(Strict):
    instance: Label
    model: Label
    suppressed: StrictBool
    pose: Pose | None = None

    @model_validator(mode="after")
    def check_pose(self):
        if self.pose is not None:
            _rigid_matrix(self.pose)
        elif not self.suppressed:
            raise ValueError("active occurrence needs a measured or explicitly assumed pose")
        return self


class FitState(Strict):
    name: Label
    configuration: Label
    basis: Label
    origin: Literal["recorded", "inferred", "trial"]
    members: list[FitMember] = Field(max_length=128)

    @model_validator(mode="after")
    def check_members(self):
        if (len({v.instance.casefold() for v in self.members}) != len(self.members)
                or sum(not v.suppressed for v in self.members) > 32):
            raise ValueError("ambiguous occurrence or more than 32 active parts")
        return self


class RecordedFit(Strict):
    assembly_sha256: Digest
    parts: dict[Label, RingFile] = Field(min_length=1, max_length=32)
    states: list[FitState] = Field(min_length=1, max_length=16)


class NativeFitPart(RingFile):
    configuration: Label


class NativeFit(Strict):
    change_id: Label
    pid: int = Field(strict=True, gt=0)
    assembly: RingFile
    configurations: list[Label] = Field(min_length=1, max_length=16)
    parts: dict[Label, NativeFitPart] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def check_keys(self):
        for keys in (self.configurations, self.parts):
            if len({k.casefold() for k in keys}) != len(keys):
                raise ValueError("ambiguous model or configuration")
        return self


def _delta(base, current):
    moved, activated, suppressed, replaced = {}, [], [], {}
    for name in sorted(base.keys() & current.keys()):
        old, new = base[name], current[name]
        if old.model != new.model:
            replaced[name] = dict(before=old.model, after=new.model)
        if old.suppressed != new.suppressed:
            (suppressed if new.suppressed else activated).append(name)
        elif not new.suppressed and not same_frame(old.pose, new.pose, tol=1e-9):
            moved[name] = matmul(new.pose, invert_rigid(old.pose))
    return dict(added=sorted(current.keys()-base.keys()), missing=sorted(base.keys()-current.keys()),
                activated=activated, suppressed=suppressed, moved=moved, replaced=replaced)


def compare(states, parts, shapes, *, assembly_sha256, native=False):
    from .learn.configuration_pairs import inspect_pairs

    for keys in (parts, [s.name for s in states]):
        if len(set(k.casefold() for k in keys)) != len(keys):
            raise ValueError("ambiguous model or state")
    fingerprints = {k: sha256(data).hexdigest() for k, data in shapes.items()}
    first = {m.instance: m for m in states[0].members}
    records, checks, seen = [], {}, {}
    total = 0
    for state in states:
        current = {m.instance: m for m in state.members}
        for m in current.values():
            if m.model not in parts or seen.setdefault(m.instance.casefold(), m.instance) != m.instance:
                raise ValueError("unknown model or ambiguous occurrence spelling")
        active = [current[k] for k in sorted(current) if not current[k].suppressed]
        counts = Counter(m.model for m in active)
        # Express the subset in a reproducible local frame. No rounding or
        # approximate matching is permitted to reuse a geometry result.
        datum = active[0] if active else None
        local = []
        if datum:
            inverse = invert_rigid(datum.pose)
            local = [dict(instance=m.instance, model=m.model, pose=matmul(inverse, m.pose))
                     for m in active]
        key = spec_digest(dict(local=local, step_sha256={k: fingerprints[k] for k in counts}))
        if key not in checks:
            total += len(active)*(len(active)-1)//2
            if total > 2016:
                raise ValueError("split the study into smaller configuration groups")
            checks[key] = inspect_pairs(local, {name: shapes[name] for name in counts})
        report = checks[key]
        records.append(dict(name=state.name, configuration=state.configuration, basis=state.basis,
            origin="saved" if native else state.origin, members=[m.model_dump(mode="json") for m in current.values()],
            active_counts={k: counts.get(k, 0) if native or any(m.model == k for m in current.values()) else None
                           for k in parts},
            datum=datum.instance if datum else None, assembly_from_datum=datum.pose if datum else None,
            geometry=key, overlap_count=report["counts"].get("overlap", 0), delta_from_first=_delta(first, current)))
    return dict(status="hold", assembly_sha256=assembly_sha256, step_sha256=fingerprints,
                states=records, checks=checks,
                checked_pairs=total, reused_states=len(records)-len(checks), native_readback=native,
                production_release=False, clearance_verified=False, effectivity_verified=False,
                pending=["assembly_features", "outside_scope", "actual_motion", "change_approval"])
