"""Rigid cover first contact and vertical cup travel in a shared process frame."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.tripod import Distance
from .model_payload import Magnitude
from .product_closure import ClosureStudy, _approach, _shift


class PickupClosure(Strict):
    basis: Label = Field(description="固定各款主体，吸取的共用件从上方向下合件。注明姿态、压缩范围和高度误差依据")
    join_anchor: Label = Field(description="工艺文件中对应合件操作的段落，独立于取料操作")
    resolution_mm: float = Field(strict=True, ge=.0001, le=1, allow_inf_nan=False)
    offsets_mm: list[Distance] = Field(default_factory=list, max_length=8,
        description="相对登记位置将共用件沿工艺 +Z 平移的独立试算点，升序。零位自动计入")
    compression_mm: tuple[Magnitude, Distance] = Field(description="试算吸盘允许压缩量下限、上限")
    z_error_mm: Magnitude = Field(description="工件、工装及执行端相对高度的单侧总误差")

    @model_validator(mode="after")
    def limits(self):
        if self.compression_mm[0] >= self.compression_mm[1]:
            raise ValueError("expected increasing cup compression limits")
        if self.offsets_mm != sorted(set(self.offsets_mm)):
            raise ValueError("use strictly increasing cover offsets")
        return self


def _window(study, heights):
    # Compression = surface Z minus free lip Z. Bound both ends of the travel.
    low, high = min(h[0] for h in heights), max(h[1] for h in heights)
    required = high-low+2*study.z_error_mm
    lo = high+study.z_error_mm-study.compression_mm[1]
    hi = low-study.z_error_mm-study.compression_mm[0]
    return dict(surface_z_mm=[low, high], required_compression_span_mm=required,
                free_lip_z_mm=[lo, hi] if lo <= hi else None,
                window_width_mm=max(0., hi-lo), span_deficit_mm=max(0., lo-hi))


def overlap_record(moving, fixed, guard):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    from .learn.overlap_regions import describe_overlap
    from .learn.step_pair import _overlap

    volume, shape = _overlap(moving, fixed)
    check = describe_overlap(moving, fixed, volume, shape)
    check["relation"] = "unresolved"
    if not check["matched"]:
        return check
    if volume:
        check["relation"] = "overlap"
        return check
    # A zero-volume Boolean can still mean contact at an edge or face.
    query = BRepExtrema_DistShapeShape(moving, fixed)
    if query.IsDone() and query.NbSolution() and not query.InnerSolution():
        gap = query.Value()
        if math.isfinite(gap) and gap >= 0:
            check.update(distance_mm=gap, relation="separated" if gap > guard else "within_guard")
    return check


def diagnose_closure(request, report, bodies, cover):
    from .learn.step_pair import _bounds
    from .product_family import _candidates

    pickup = report["pickup"]
    duty = request.pickup_plate.duty
    study = duty.closure
    anchor = study.join_anchor
    paragraphs = report["paragraphs"]
    if (anchor not in paragraphs or anchor == request.operation_anchor
            or any(anchor in choices for choices in _candidates(paragraphs).values())):
        raise ValueError("bind the join study to a distinct process paragraph")
    path = ClosureStudy(basis=study.basis, operation_anchor=anchor,
                        separation_axis="+Z", resolution_mm=study.resolution_mm)
    result = dict(status="hold", join=paragraphs[anchor], join_anchor=anchor, process_sha256=request.process_sha256,
                  pickup_anchor=request.operation_anchor, pickup=paragraphs[request.operation_anchor],
                  moving=duty.contact_part, moving_sha256=duty.common_parts[0].sha256,
                  variants={}, process_state_verified=False, machine_setting_verified=False,
                  production_release=False)
    saved, first = [], []
    for part, body, top in zip(request.variants, bodies, pickup["top_z_mm"], strict=True):
        samples = []
        base_z = _bounds(body)[0][2]
        touch = _approach(cover, body, path)
        case = result["variants"][part.name] = dict(sha256=part.sha256, base_z_mm=base_z, samples=samples,
                                                   first_contact=touch, registered_height_mm=top-base_z)
        for dz in (0., *study.offsets_mm):
            check = overlap_record(_shift(cover, 2, dz) if dz else cover, body, touch["numerical_guard_mm"])
            samples.append(dict(offset_mm=dz, surface_z_mm=top+dz, **check))
        saved.append([top, top])
        if any(s["relation"] == "unresolved" for s in samples):
            case["issue"] = "inconsistent_intersection"
        elif touch["status"] != "bracketed":
            case["issue"] = "first_contact_unresolved"
        else:
            inner, outer = touch["first_contact_offset_mm"]
            if any(s["offset_mm"] >= outer and s["volume_mm3"] > 0 for s in samples):
                case["issue"] = "contradicts_clear_approach"
                continue
            height = [top+inner, top+outer]
            first.append(height)
            case.update(first_surface_z_mm=height, first_height_mm=[h-base_z for h in height])
    result["registered"] = _window(study, saved)
    if len(first) == len(saved):
        result["first_contact"] = _window(study, first)
        result["both_states"] = _window(study, first+saved)
    return result
