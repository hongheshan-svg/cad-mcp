"""Rebase a parallel-face mounting study on a changed thickness, without writing CAD."""
import math
from typing import Annotated

from pydantic import Field

from .ir import AssemblySpec
from .ir.assembly import ComponentSpec
from .ir.common import Strict
from .joint_loads import Vector
from .joint_preload import Positive, Source

_EPS = 1e-7


class MountShift(Strict):
    assembly: AssemblySpec
    basis: Source
    tap: Source
    replacement: Source = Field(description="同基准新零件来源 part:... 或 file:...")
    trial_name: Source
    trial_part_no: Source
    fixed_point_mm: Vector = Field(description="固定面上任一点的装配坐标")
    inward: Vector = Field(description="从固定面指向移动面的装配单位向量")
    old_mm: Positive
    new_mm: Positive
    followers: list[Source] = Field(min_length=1, description="经独立核对随背面移动的全部安装实例 ID")
    through_indices: list[Annotated[int, Field(strict=True, ge=0)]] = Field(
        description="原安装位中直壁贯穿被攻件的零基下标，盲孔不填入")


def plan_mount_shift(req: MountShift) -> dict:
    a = req.assembly.model_copy(deep=True)
    if req.trial_name.casefold() == a.name.casefold() or req.trial_part_no.casefold() == (a.part_no or "").casefold():
        raise ValueError("use a new assembly name and part number")
    if abs(math.hypot(*req.inward)-1) > _EPS or abs(req.new_mm-req.old_mm) <= _EPS:
        raise ValueError("expected a unit direction and a thickness change")
    if a.parameter_links or a.insert_sites or any(c.array for c in a.components):
        raise ValueError("resolve parameter links, inserts and arrays separately")
    components = {c.id: c for c in a.components}
    if req.tap not in components:
        raise ValueError("missing tapped component")
    tap = components[req.tap]
    if (not tap.source.startswith(("part:", "file:")) or not req.replacement.startswith(("part:", "file:"))
            or not req.replacement.partition(":")[2].strip()
            or req.replacement.casefold() == tap.source.casefold()):
        raise ValueError("use a separate replacement part with the same local datum")
    moving = set(req.followers)
    through = set(req.through_indices)
    if (len(moving) != len(req.followers) or len(through) != len(req.through_indices)
            or not through <= set(range(len(a.mounting_sites)))):
        raise ValueError("duplicate or unknown follower or through index")
    for c in a.components:
        if c.place and c.place.to.split(".", 1)[0] in moving | {req.tap}:
            raise ValueError("dependent placement requires separate review")
    delta = req.new_mm - req.old_mm
    translation = [delta*v for v in req.inward]
    sides = {}
    moved_sites = []
    for i, site in enumerate(a.mounting_sites):
        if site.tap not in components or site.plate not in components:
            raise ValueError("unknown mounting instance")
        if site.tap != req.tap:
            if i in through or {site.tap, site.plate} & (moving | {req.tap}):
                raise ValueError("unresolved coupled mounting site")
            continue
        if site.drill_profile is not None:
            raise ValueError("only direct plates with simple drilled spans are supported")
        if math.dist(site.inward, req.inward) <= _EPS:
            rear = False
        elif math.dist(site.inward, [-v for v in req.inward]) <= _EPS:
            rear = True
        else:
            raise ValueError("nonparallel mounting direction")
        depth = sum((x-y)*n for x, y, n in zip(site.entry_mm, req.fixed_point_mm, req.inward))
        if abs(depth - (req.old_mm if rear else 0)) > _EPS:
            raise ValueError("entry does not lie on the declared original face")
        if sides.setdefault(site.plate, rear) != rear:
            raise ValueError("one plate spans both faces")
        if i in through:
            if abs(site.drill_depth_mm-req.old_mm) > _EPS:
                raise ValueError("through designation disagrees with original bore span")
            site.drill_depth_mm = req.new_mm
        elif site.drill_depth_mm >= min(req.old_mm, req.new_mm)-_EPS:
            raise ValueError("blind span would break through or through index missing")
        if rear:
            site.entry_mm = tuple(x+v for x, v in zip(site.entry_mm, translation))
            moved_sites.append(i)
    if moving != {name for name, rear in sides.items() if rear}:
        raise ValueError("follower list differs from moving-face sites")
    shifts = []
    for c in a.components:
        if c.id not in moving:
            continue
        p = c.place
        if (not p or p.to != "ASM.CS_Origin" or p.align != "CS_Origin"
                or any(isinstance(x, str) for x in p.offset)):
            raise ValueError("followers require explicit numeric assembly-origin offsets")
        before = list(p.offset)
        p.offset = tuple(x+v for x, v in zip(before, translation))
        shifts.append(dict(instance=c.id, before_mm=before, after_mm=list(p.offset)))
    tap.source = ComponentSpec(id=tap.id, source=req.replacement).source
    a.name, a.part_no = req.trial_name, req.trial_part_no
    spec = AssemblySpec.model_validate(a.model_dump())
    return dict(status="trial_only", production_release=False, basis=req.basis,
                shifts=shifts, moved_site_indices=moved_sites, through_indices=sorted(through),
                assembly=spec.model_dump(mode="json"),
                pending=["reference_and_pose_readback", "mounting_coverage", "contact_and_interference",
                         "fastener_engagement", "adjacent_clearance"])
