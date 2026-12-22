"""Find in-plane mounting poses from two datums, then check every required seat."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from .ir.common import Strict

_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)]
# Mapping keys must not collapse after whitespace normalization.
_Key = Annotated[str, StringConstraints(min_length=1, max_length=96)]
_Pos = Annotated[float, Field(strict=True, ge=-1e6, le=1e6)]
_XY = tuple[_Pos, _Pos]
_Length = Annotated[float, Field(strict=True, ge=1e-6, le=1e6)]


class MountAxis(Strict):
    id: _Name
    group: _Name = Field(description="配对组，例如销或具体螺纹规格。两侧必须同组")
    xy_mm: _XY
    diameter_mm: _Length = Field(description="定位销或穿过安装件的杆段包络直径，不是螺纹底孔径")


class MountSeat(Strict):
    id: _Name
    group: _Name
    xy_mm: _XY = Field(description="圆孔中心或槽的两端圆心中点")
    width_mm: _Length = Field(description="孔径或圆端槽宽度")
    slot_vector_mm: _XY | None = Field(None, description="一端圆心指向另一端的向量，省略表示圆孔")

    @model_validator(mode="after")
    def slot(self):
        if self.slot_vector_mm is not None and math.hypot(*self.slot_vector_mm) < 1e-6:
            raise ValueError("槽的两端圆心不能重合")
        return self


class MountSearch(Strict):
    basis: str = Field(min_length=1, max_length=1024)
    seats: list[MountSeat] = Field(min_length=2, max_length=16)
    axes: list[MountAxis] = Field(min_length=2, max_length=64)
    datums: tuple[_Name, _Name] = Field(description="安装件主圆孔和定向孔或槽的 ID，按此顺序")
    required_pairs: dict[_Key, _Name] = Field(default_factory=dict, description="独立确认的孔 ID 到轴 ID 对应关系")
    epsilon_mm: float = Field(strict=True, ge=1e-9, le=0.001, default=1e-7,
                              description="坐标计算分辨率，非制造公差")

    @model_validator(mode="after")
    def inputs(self):
        seats = {s.id: s for s in self.seats}
        axes = {a.id: a for a in self.axes}
        if not self.basis.strip():
            raise ValueError("需提供接口依据")
        for items in (self.seats, self.axes):
            if len({x.id for x in items}) != len(items) or any(
                math.dist(x.xy_mm, y.xy_mm) <= self.epsilon_mm
                for i, x in enumerate(items) for y in items[:i]
            ):
                raise ValueError("同一平面上的孔位和 ID 须各自唯一，先合并同轴台阶")
        first, second = self.datums
        if first not in seats or second not in seats or first == second or seats[first].slot_vector_mm:
            raise ValueError("主基准必须为圆孔，定向基准必须为另一个已知孔或槽")
        if len(set(self.required_pairs.values())) != len(self.required_pairs) or any(
            s not in seats or a not in axes or seats[s].group != axes[a].group
            for s, a in self.required_pairs.items()
        ):
            raise ValueError("指定配对须为已知、同组且一对一的孔和轴")
        return self


def _dot(a: complex, b: complex) -> float:
    return (a.conjugate() * b).real


def _orientations(offset, vector, delta, eps):
    """Intersect the direction seat's centerline with a circle about the round datum."""
    radius = abs(delta)
    if radius <= eps:
        return
    if vector is None:
        if abs(abs(offset) - radius) <= eps:
            yield (delta / radius) * (offset.conjugate() / abs(offset))
        return
    along = complex(*vector)
    half = abs(along) / 2
    unit = along / abs(along)
    normal = unit * 1j
    height = _dot(offset, normal)
    if abs(height) > radius + eps:
        return
    reach = math.sqrt(max(0., (radius - abs(height)) * (radius + abs(height))))
    for x in ([0.] if reach == 0 else [-reach, reach]):
        if abs(x - _dot(offset, unit)) <= half + eps:
            sight = unit * x + normal * height
            yield (delta / radius) * (sight.conjugate() / abs(sight))


def _edge(s, a, point, eps):
    offset = point - complex(*s.xy_mm)
    if s.slot_vector_mm:
        v = complex(*s.slot_vector_mm)
        offset -= v * max(-.5, min(.5, _dot(offset, v) / _dot(v, v)))
    distance = abs(offset)
    gap = (s.width_mm - a.diameter_mm) / 2 - distance
    if a.diameter_mm > s.width_mm or gap < -eps:
        return None
    return dict(seat=s.id, axis=a.id, offset_mm=distance, margin_mm=gap,
                at_limit=gap <= eps)


def _assign(options, skip=None):
    """One complete matching, using augmenting paths so a wide hole cannot steal a pin."""
    owners = {}

    def place(seat, seen):
        for edge in options[seat]:
            axis = edge["axis"]
            if axis in seen or (seat, axis) == skip:
                continue
            seen.add(axis)
            if axis not in owners or place(owners[axis]["seat"], seen):
                owners[axis] = edge
                return True
        return False

    if all(place(s, set()) for s in sorted(options, key=lambda s: len(options[s]))):
        return sorted(owners.values(), key=lambda e: e["seat"])
    return None


def _report(result):
    # A second orientation on the same physical axes is particularly easy to miss
    # in a repeated pattern. Do not equate disjoint stations with reversed parts.
    occupied = defaultdict(list)
    for i, candidate in enumerate(result["candidates"]):
        occupied[tuple(sorted(p["axis"] for p in candidate["pairs"]))].append(i)
    result["same_axes_alternatives"] = [group for group in occupied.values() if len(group) > 1]
    result["rejected"] = dict(result["rejected"])
    return result


def search_mounting_poses(request: MountSearch | dict) -> dict:
    req = MountSearch.model_validate(request)
    seats = {s.id: s for s in req.seats}
    first, second = (seats[key] for key in req.datums)
    pivot = complex(*first.xy_mm)
    offset = complex(*second.xy_mm) - pivot
    groups = {s.id: [a for a in req.axes if s.group == a.group and req.required_pairs.get(s.id, a.id) == a.id]
              for s in req.seats}
    candidates, misses = [], Counter()
    result = dict(basis=req.basis, geometry_only=True, epsilon_mm=req.epsilon_mm, complete=True,
                  candidates=candidates, rejected=misses)
    for a in groups[first.id]:
        for b in groups[second.id]:
            if a is b:
                continue
            delta = complex(*b.xy_mm) - complex(*a.xy_mm)
            rotations = list(_orientations(offset, second.slot_vector_mm, delta, req.epsilon_mm))
            if not rotations:
                misses["datum_pitch"] += 1
            for rot in rotations:
                translation = complex(*a.xy_mm) - rot * pivot
                fixed = {first.id: [a], second.id: [b]}
                options = {}
                for s in req.seats:
                    options[s.id] = [
                        edge for axis in fixed.get(s.id, groups[s.id])
                        if (edge := _edge(s, axis, (complex(*axis.xy_mm) - translation) * rot.conjugate(),
                                          req.epsilon_mm)) is not None
                    ]
                if not (pairs := _assign(options)):
                    misses["unmatched_pattern"] += 1
                    continue
                if len(candidates) == 256:
                    return _report(dict(result, complete=False, reason="candidate_limit"))
                ambiguous = any(len(options[e["seat"]]) > 1 and _assign(options, (e["seat"], e["axis"]))
                                for e in pairs)
                angle = math.degrees(math.atan2(rot.imag, rot.real))
                candidates.append(dict(angle_deg=angle, translation_mm=[translation.real, translation.imag],
                                       pairs=pairs, alternate_assignment=ambiguous,
                                       minimum_margin_mm=min(e["margin_mm"] for e in pairs)))
    if not candidates and not misses:
        misses["missing_datum_pair"] += 1
    return _report(result)
