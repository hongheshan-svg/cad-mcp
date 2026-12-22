"""Deduplicate relative placements of selected sibling parts across stations."""
from collections import defaultdict
import math
from typing import Literal

from pydantic import Field, model_validator

from ..drawing_delivery import Digest, Label
from ..ir.assembly_resolve import invert_rigid, matmul
from ..ir.common import Strict
from ..pair_regions import PairMember
from .assembly_learning import _digest, _pose_key, _rotation_deg


def _identity(member):
    return member.sha256, member.configuration


def _parent(member):
    return member.instance.rpartition("/")[0]


class PairCapture(Strict):
    source: Label
    assembly_sha256: Digest
    configuration: Label
    evidence: Literal["native_readback", "saved_display"]
    members: list[PairMember] = Field(min_length=1, max_length=4096,
                                      description="所选实例的完整路径和同一总装坐标系的刚体矩阵，平移单位 mm")
    pair_at_root: bool = Field(default=False, strict=True, description="已确认根层零件属于同一单元时才显式启用")

    @model_validator(mode="after")
    def unique_paths(self):
        paths = set()
        for m in self.members:
            parts = m.instance.split("/")
            if (any(not s or s.strip() != s or s in {".", ".."} or "\\" in s for s in parts)
                    or m.instance.casefold() in paths or m.configuration.strip() != m.configuration):
                raise ValueError("expected unambiguous part occurrence paths and configurations")
            paths.add(m.instance.casefold())
        for path in paths:
            while "/" in path:
                path = path.rpartition("/")[0]
                if path in paths:
                    raise ValueError("a selected part cannot contain another part")
        return self


class PairLearning(Strict):
    reference: PairCapture
    anchor: Label = Field(description="已核对单元的基准实例全路径，其余实例逐一与基准配对")
    candidates: list[PairCapture] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def verify(self):
        ref = self.reference
        if (not 2 <= len(ref.members) <= 32 or self.anchor not in {m.instance for m in ref.members}
                or len({_identity(m) for m in ref.members}) != len(ref.members)
                or len({_parent(m) for m in ref.members}) != 1
                or not _parent(ref.members[0]) and not ref.pair_at_root):
            raise ValueError("reference requires one sibling group with distinct part identities")
        captures = [ref, *self.candidates]
        if len({c.source.casefold() for c in captures}) != len(captures):
            raise ValueError("duplicate source")
        if sum(len(c.members) for c in self.candidates) > 8192:
            raise ValueError("split larger pair studies")
        return self


def _relative(anchor, mate):
    return matmul(invert_rigid(anchor.pose), mate.pose)


def plan_pair_learning(request: PairLearning):
    ref = request.reference
    base = next(m for m in ref.members if m.instance == request.anchor)
    nominal = {_identity(m): (m, _relative(base, m)) for m in ref.members if m is not base}
    anchor_key = _identity(base)
    comparisons, unresolved, queued = [], [], {}
    counts = dict(reuse=0, study=0, await_result=0, verify_input=0)

    def hold(part, reason):
        counts["verify_input"] += 1
        unresolved.append(dict(source=capture.source, instance=part.instance, reason=reason))

    for capture in request.candidates:
        groups = defaultdict(lambda: defaultdict(list))
        for part in capture.members:
            if not _parent(part) and not capture.pair_at_root:
                hold(part, "root_scope_unconfirmed")
            elif _identity(part) not in nominal and _identity(part) != anchor_key:
                hold(part, "unknown_version_or_configuration")
            else:
                groups[_parent(part)][_identity(part)].append(part)
        for parent, members in groups.items():
            anchors = members.pop(anchor_key, [])
            if len(anchors) != 1:
                for part in anchors:
                    hold(part, "ambiguous_anchor")
                for rows in members.values():
                    for part in rows:
                        hold(part, "ambiguous_anchor" if anchors else "missing_anchor")
                continue
            anchor = anchors[0]
            if not any(len(rows) == 1 for rows in members.values()):
                hold(anchor, "no_unique_mate")
            for key, rows in members.items():
                if len(rows) != 1:
                    for part in rows:
                        hold(part, "ambiguous_mate")
                    continue
                mate, = rows
                expected, prior = nominal[key]
                local = _relative(anchor, mate)
                pose = _pose_key(local)
                fingerprint = _digest(["relative-pair/v1", anchor_key, key, pose])
                if pose == _pose_key(prior):
                    action = "reuse"
                    origin = dict(source=ref.source, anchor=base.instance, mate=expected.instance)
                elif fingerprint in queued:
                    action, origin = "await_result", queued[fingerprint]
                else:
                    action, origin = "study", None
                    queued[fingerprint] = dict(source=capture.source, anchor=anchor.instance, mate=mate.instance)
                counts[action] += 1
                delta = [local[i][3]-prior[i][3] for i in range(3)]
                comparisons.append(dict(source=capture.source, parent=parent, anchor=anchor.instance,
                                        mate=mate.instance, reference_mate=expected.instance,
                                        action=action, reuse_from=origin, fingerprint=fingerprint,
                                        relative_mm=local, origin_change_mm=delta, distance_mm=math.hypot(*delta),
                                        angle_deg=_rotation_deg(matmul(local, invert_rigid(prior)))))
    return dict(counts=counts, comparisons=comparisons, unresolved=unresolved,
                study=[dict(fingerprint=k, **v) for k, v in queued.items()],
                sources=[c.model_dump(exclude={"members"}) for c in [ref, *request.candidates]],
                reference=ref.source, selected_instances_only=True, source_verified=False,
                design_checks_required=True, process_state_verified=False, production_release=False)
