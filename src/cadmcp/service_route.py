"""Screen routes for a rigid subassembly and check external working space at rest."""
from __future__ import annotations

from fractions import Fraction
from math import sqrt
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .approach import _pair, _vector, validate_boxes
from .ir.common import Strict
from .selection_order import screening_only
from .slot_layout import Allowance, Length, Position

Point = tuple[Position, Position, Position]
Box = tuple[Position, Position, Position, Position, Position, Position]
Label = Annotated[str, Field(min_length=1, pattern=r"^\S(?:.*\S)?$")]


class ServicePath(Strict):
    name: Label
    steps_mm: list[Point] = Field(min_length=1, max_length=32, description="每段的增量，逐段沿一个世界轴平移")
    cost: Allowance


class ServiceSpace(Strict):
    """Cylinder outside a work face. Its origin follows the named occurrence."""
    owner: Label
    origin_mm: Point
    outward: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
    radius_mm: Length = Field(description="工作段最大外包半径，含偏心、回转及要求的径向余量")
    reach_mm: Length = Field(description="工作时从起点向外的总投影长度")
    extra_mm: Allowance = Field(description="退出或跟随工件移动所需的额外投影长度")


class ServiceScene(Strict):
    basis: Label
    components: dict[Label, Box] = Field(min_length=2, max_length=256)
    moving: list[Label] = Field(min_length=1)
    spaces: list[ServiceSpace] = Field(min_length=1, max_length=32)
    unconfirmed: list[Label] = Field(description="未证实的解除连接、支承、工况或其它先决条件")

    @model_validator(mode="after")
    def consistent(self):
        if any(box[i] >= box[i+1] for box in self.components.values() for i in (0, 2, 4)):
            raise ValueError("each component must have strictly increasing bounds on all three axes")
        group = set(self.moving)
        if len(group) != len(self.moving) or not group < self.components.keys():
            raise ValueError("moving must be a distinct proper subset of the assembly")
        for space in self.spaces:
            box = self.components.get(space.owner)
            if not box or any(not box[2*i] <= x <= box[2*i+1] for i, x in enumerate(space.origin_mm)):
                raise ValueError("work point must belong to the stated owner's bounds")
        return self


class ServiceRoute(ServiceScene):
    paths: list[ServicePath] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def check_paths(self):
        if len({path.name for path in self.paths}) != len(self.paths):
            raise ValueError("each route needs a unique name")
        if any(sum(v != 0 for v in step) != 1 for path in self.paths for step in path.steps_mm):
            raise ValueError("each step must move along exactly one world axis")
        work = sum(len(p.steps_mm) for p in self.paths)*len(self.moving)*(len(self.components)-len(self.moving))
        if work > 100_000:
            raise ValueError("split the candidate set into batches of at most 100000 swept pairs")
        return self


def _shift(box, displacement):
    return tuple(x + displacement[i//2] for i, x in enumerate(box))


def _space(space, boxes):
    axis = "XYZ".index(space.outward[1])
    sign = 1 if space.outward[0] == "+" else -1
    origin = _vector(space.origin_mm, 3)
    radius, reach, extra = _vector([space.radius_mm, space.reach_mm, space.extra_mm], 3)
    hits = []
    for name, box in boxes.items():
        lo, hi = sorted(sign*(x-origin[axis]) for x in box[2*axis:2*axis+2])
        # Only the owner's flush end face may touch the start plane.
        if hi < 0 or (name == space.owner and hi == 0) or lo > reach + extra:
            continue
        squared = sum(max(0, box[2*i]-p, p-box[2*i+1])**2
                      for i, p in enumerate(origin) if i != axis)
        if squared <= radius**2:
            hits.append(dict(owner=name, interval_mm=[float(max(0, lo)), float(min(hi, reach+extra))],
                             radial_gap_mm=sqrt(squared)-float(radius), during_reach=lo <= reach))
    return dict(owner=space.owner, origin_mm=list(space.origin_mm), outward=space.outward,
                reach_clear=not any(h["during_reach"] for h in hits), withdrawal_clear=not hits, hits=hits)


def _trial(request, path, initial):
    boxes = initial.copy()
    stationary = sorted(initial.keys() - set(request.moving))
    position = (Fraction(0),)*3
    steps = []
    for delta in path.steps_mm:
        step = _vector(delta, 3)
        axis = next(i for i, d in enumerate(step) if d)
        position = tuple(a+b for a, b in zip(position, step))
        unresolved = []
        for part in request.moving:
            boxes[part] = _shift(boxes[part], step)
            # _pair goes from final+offset to final. A reverse offset from the
            # new box keeps the reported times in the actual direction of removal.
            for other in stationary:
                row = _pair(boxes[part], boxes[other], tuple(-x for x in step), axis)
                if row["status"] != "proven_separated":
                    unresolved.append(dict(moving=part, stationary=other, **row))
        steps.append(dict(at_mm=list(map(float, position)), unresolved=unresolved))
    spaces = []
    for space in request.spaces:
        # Shift the scene back into the original frame of this work point so
        # decimal tangencies are not lost to a float round trip.
        scene = boxes
        if space.owner in request.moving:
            inverse = tuple(-x for x in position)
            scene = {k: _shift(b, inverse) for k, b in boxes.items()}
        row = _space(space, scene)
        if space.owner in request.moving:
            row["origin_mm"] = [float(x+d) for x, d in zip(_vector(space.origin_mm, 3), position)]
        spaces.append(row)
    clear = not any(s["unresolved"] for s in steps) and all(s["withdrawal_clear"] for s in spaces)
    return dict(name=path.name, cost=path.cost, steps=steps, spaces=spaces, geometry_clear=clear)


@screening_only
def plan_service_route(request: ServiceRoute) -> dict:
    boxes = validate_boxes(request.components)
    initial = [_space(space, boxes) for space in request.spaces]
    candidates = [_trial(request, path, boxes) for path in request.paths]
    eligible = [i for i, c in enumerate(candidates) if c["geometry_clear"] and not request.unconfirmed]
    selected = min(eligible, key=lambda i: candidates[i]["cost"], default=None)
    return dict(ok=True, production_release=False, method="rigid_translation_aabb_and_external_cylinder",
                status="hold" if selected is None else "review_only", selected=selected, initial=initial,
                candidates=candidates, unconfirmed=request.unconfirmed, basis=request.basis)
