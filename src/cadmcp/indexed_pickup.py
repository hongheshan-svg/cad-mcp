"""Tie a stationary pair of pickup heads to an indexed, level workpiece transfer."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .discharge_bins import DischargeBins
from .drawing_delivery import Label
from .indexed_landing import LandingFixture
from .ir.assembly_resolve import apply, invert_rigid, matmul, translate
from .ir.common import Strict
from .pickup_surface import PickupSurface
from .slot_layout import Allowance, Length
from .stepped_joint import _rigid_matrix


class IndexedDischarge(Strict):
    basis: Label
    receiver: LandingFixture = Field(description="接料板单实体，pose_mm 为退回端原件至世界坐标的变换")
    toward: Literal["+X", "-X", "+Y", "-Y"]
    stroke_mm: Length = Field(description="从直落旁通位至斜板接料位的水平行程")
    release_above_mm: Allowance = Field(description="第二头相对落座高度的释放抬高量")
    allowance_xy_mm: tuple[Allowance, Allowance] = Field(description="世界 X、Y 各方向单边总误差，含释放、漂移及接料板定位")
    clearance_mm: Length
    bins: DischargeBins | None = None
    resolution_mm: float = Field(default=.05, strict=True, ge=.001, le=1.)
    export_step: bool = False

    @model_validator(mode="after")
    def check(self):
        _rigid_matrix(self.receiver.pose_mm)
        if self.stroke_mm <= self.resolution_mm:
            raise ValueError("selector stroke must exceed the search resolution")
        return self


class IndexedPickup(Strict):
    basis: Label
    surface: PickupSurface
    discharge: IndexedDischarge | None = None
    product_names: dict[Label, Label] = Field(description="落座件名到吸头产品名，必须一一对应")
    offset_increment_mm: float | None = Field(None, strict=True, ge=.001, le=100, allow_inf_nan=False,
        description="无共同孔距时，将第二块新制座的孔组沿局部 X 按该步距试移至侧挡终位，独立保留原方案")

    @model_validator(mode="after")
    def check(self):
        q = self.surface
        if not (q.redesign and q.vacuum.reselection):
            raise ValueError("provide registered seat, redesign and cup reselection")
        if set(self.product_names.values()) != q.products.keys() or len(self.product_names) != len(q.products):
            raise ValueError("bind all pickup components one to one")
        if q.source.occurrence == q.destination.occurrence:
            raise ValueError("require two distinct pickup heads")
        return self


def _origin(m):
    return [r[3] for r in m[:3]]


def _mean(points):
    return [math.fsum(axis)/len(points) for axis in zip(*points, strict=True)]


def _rotate(m, v):
    return tuple(sum(a*b for a, b in zip(r[:3], v, strict=True)) for r in m[:3])


def _registration(head, site, landing, names, tolerance):
    target = translate(*site.origin_world_mm)
    for ref in (head.contact, *head.witnesses):
        key = names[ref.name]
        saved = matmul(target, site.saved_mm[key])
        if (math.dist(_origin(saved), _origin(ref.target_world_mm)) > tolerance or any(
                math.dist(a[:3], b[:3]) > 1e-7 for a, b in zip(saved, ref.target_world_mm))):
            raise ValueError("pickup target differs from saved landing pose")
    lip = [apply(c.cup_world_mm, c.lip_local_mm) for c in head.cups]
    pattern = [apply(head.contact.target_world_mm, c.product_local_mm) for c in head.cups]
    offset = [a-b for a, b in zip(_mean(lip), _mean(pattern), strict=True)]
    up = (0., 0., -1. if landing.down == "+Z" else 1.)
    if abs(offset[2]*up[2]-landing.lift_mm) > tolerance:
        raise ValueError("pickup lift differs from landing")
    for c in head.cups:
        if math.dist(_rotate(head.contact.held_world_mm, c.normal_local), up) > 1e-7:
            raise ValueError("cup normal differs from landing axis")
    return offset


def bind_pickup(pickup, landing):
    q = pickup.surface
    if landing is None or pickup.product_names.keys() != landing.products.keys():
        raise ValueError("require corresponding landing and pickup component sets")
    if pickup.discharge and pickup.discharge.release_above_mm > landing.lift_mm:
        raise ValueError("release above registered lift")
    names = {v: k for k, v in pickup.product_names.items()}
    for name, key in names.items():
        a, b = q.products[name], landing.products[key]
        if (a.sha256, a.native_sha256, a.configuration) != (b.sha256, b.native_sha256, b.configuration):
            raise ValueError("pickup and landing product fingerprints or configurations disagree")
    travel = [b-a for a, b in zip(landing.start.origin_world_mm, landing.finish.origin_world_mm)]
    tol = q.tolerance_mm
    if math.dist(travel, q.travel_world_mm) > tol:
        raise ValueError("pickup and landing travel differ")
    first = _registration(q.source, landing.start, landing, names, tol)
    last = _registration(q.destination, landing.finish, landing, names, tol)
    if math.dist(first, last) > tol:
        raise ValueError("heads lack common traverse and lift offsets")
    tangent = abs(first[0]*travel[1]-first[1]*travel[0])
    if tangent > tol*math.hypot(*travel):
        raise ValueError("saved pickup offset requires a lateral axis")
    return first, last


def _realign(head, site, frames, names, offset):
    # The product rotates upstream. The two tools, cup order and functional
    # station origin stay fixed. Recompute the actual landing spots in part space.
    def orient(ref):
        pose = matmul(translate(*site.origin_world_mm), frames[names[ref.name]])
        return ref.model_copy(update=dict(target_world_mm=tuple(map(tuple, pose)),
                                          held_world_mm=tuple(map(tuple, matmul(translate(*offset), pose)))))

    contact = orient(head.contact)
    local = invert_rigid(contact.held_world_mm)
    cups = []
    for c in head.cups:
        point = apply(local, apply(c.cup_world_mm, c.lip_local_mm))
        normal = _rotate(local, _rotate(head.contact.held_world_mm, c.normal_local))
        cups.append(c.model_copy(update=dict(product_local_mm=tuple(point), normal_local=normal, sampled_gaps_mm=[])))
    return head.model_copy(update=dict(contact=contact, witnesses=[orient(w) for w in head.witnesses], cups=cups))


def oriented_surface(pickup, landing, frames, offsets):
    names = {v: k for k, v in pickup.product_names.items()}
    q = pickup.surface.model_copy(deep=True)
    saved = q.source.contact.held_world_mm
    q.source = _realign(q.source, landing.start, frames, names, offsets[0])
    q.destination = _realign(q.destination, landing.finish, frames, names, offsets[1])
    ref = q.vacuum.total_reference
    if ref and ref.alternative:
        delta = matmul(q.source.contact.held_world_mm, invert_rigid(saved))
        ref.alternative.held_world_mm = tuple(map(tuple, matmul(delta, ref.alternative.held_world_mm)))
    return PickupSurface.model_validate(q.model_dump())
