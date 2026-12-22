"""Reposition straight trial pins using independently measured endpoints."""
import math

from pydantic import Field

from .ir import AssemblySpec
from .ir.assembly_resolve import rotate_xyz
from .ir.common import Strict
from .joint_loads import Vector
from .joint_preload import Positive, Source
from .pin_span import PinSpan, plan_pin_span


class PinBinding(Strict):
    component: Source
    station: Source
    rear_mm: Vector = Field(description="贯穿件背面孔口中心，装配坐标")
    tail_mm: Vector = Field(description="复开后读回的试验棒尾面中心，装配坐标")
    tip_mm: Vector = Field(description="复开后读回的试验棒前端面中心，装配坐标")


class PinReset(Strict):
    assembly: AssemblySpec
    study: PinSpan
    candidate: Source
    source: Source = Field(description="同一平端试验棒的 part: 来源，尾面圆心为原点，沿局部正 Z 延伸")
    increment_mm: Positive = Field(description="工装从零开始可设置的内缩步距")
    bindings: list[PinBinding] = Field(min_length=1, max_length=2048)
    trial_name: Source
    trial_part_no: Source
    trial_title: Source | None = None


def plan_pin_reset(req: PinReset) -> dict:
    a = req.assembly.model_copy(deep=True)
    if (a.name.casefold() == req.trial_name.casefold()
            or (a.part_no or "").casefold() == req.trial_part_no.casefold()):
        raise ValueError("use a separate trial assembly and part number")
    if not req.source.startswith("part:") or not req.source[5:].strip():
        raise ValueError("expected a registered pin part")
    if a.parameter_links or a.insert_sites or any(c.array for c in a.components):
        raise ValueError("resolve array, link or insert constraints separately")
    pins = {c.id: c for c in a.components if c.source == req.source}
    stations = {s.name for s in req.study.stations}
    if (len(req.bindings) != len(pins) or len(pins) != len(stations)
            or len({b.rear_mm for b in req.bindings}) != len(pins)
            or {b.component for b in req.bindings} != pins.keys()
            or {b.station for b in req.bindings} != stations):
        raise ValueError("bind every pin and station exactly once")
    if any(c.place and c.place.to.partition(".")[0] in pins for c in a.components):
        raise ValueError("dependent placement requires separate review")
    if any(s.tap in pins or s.plate in pins for s in a.mounting_sites):
        raise ValueError("pin involved in a coupled mounting site")
    idx = next((i for i, pin in enumerate(req.study.candidates) if pin.name == req.candidate), None)
    if idx is None:
        raise ValueError("unknown pin candidate")
    if req.study.increment_mm is not None and req.study.increment_mm != req.increment_mm:
        raise ValueError("tool increment differs from pin study")
    study = req.study.model_copy(update={"increment_mm": req.increment_mm})
    prior = plan_pin_span(study)["candidates"][idx]
    if not prior["common_inset_mm"]:
        raise ValueError("no common stop across stations")
    if not prior["grid_trial"]:
        raise ValueError("no tool increment inside common interval")
    stop = prior["grid_trial"]["inset_mm"]
    updated = study.model_copy(update={"inset_mm": stop})
    after = plan_pin_span(updated)["candidates"][idx]
    if after["status"] != "trial_only":
        raise ValueError("rounded setting violates station constraints")
    short, long = req.study.candidates[idx].length_mm
    moves = []
    for b in req.bindings:
        p = pins[b.component].place
        if (not p or p.to != "ASM.CS_Origin" or p.align != "CS_Origin"
                or any(isinstance(v, str) or not math.isfinite(v) for v in (*p.offset, *p.rotate))):
            raise ValueError("use explicit numeric origin placements")
        matrix = rotate_xyz(*p.rotate)
        axis = [row[2] for row in matrix[:3]]
        length = math.dist(b.tail_mm, b.tip_mm)
        if length <= 0 or not short-1e-7 <= length <= long+1e-7:
            raise ValueError("measured pin length outside candidate interval")
        tail = [x+n*req.study.inset_mm for x, n in zip(b.rear_mm, axis)]
        tip = [x+n*length for x, n in zip(b.tail_mm, axis)]
        if max(math.dist(p.offset, b.tail_mm), math.dist(tail, b.tail_mm),
               math.dist(tip, b.tip_mm)) > 1e-7:
            raise ValueError("saved pose, rear center or pin axis mismatch")
        p.offset = tuple(x+n*stop for x, n in zip(b.rear_mm, axis))
        moves.append(dict(component=b.component, station=b.station, before_mm=list(b.tail_mm),
                          after_mm=list(p.offset), tip_mm=[x+n*length for x, n in zip(p.offset, axis)]))
    a.name, a.part_no = req.trial_name, req.trial_part_no
    if req.trial_title is not None:
        a.title = req.trial_title
    spec = AssemblySpec.model_validate(a.model_dump())
    return dict(status="trial_only", production_release=False, basis=req.study.basis,
                inset_mm=stop, prior=prior, adjusted=after, moves=moves,
                assembly=spec.model_dump(mode="json"),
                pending=["native_pose_readback", "native_interference", "drawing_revision",
                         "fit_and_retention", "load_and_deformation"])
