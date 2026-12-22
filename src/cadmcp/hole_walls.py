"""Compare finished round bores and straight counterbored slots against explicit sites."""
from __future__ import annotations

import math
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

# Numerical matching thresholds in mm and mm², not manufacturing tolerances.
_EPS = 1e-5
_Point = Annotated[list[Annotated[float, Field(strict=True, allow_inf_nan=False)]], Field(min_length=3, max_length=3)]


def _add(a, b):
    return [x + y for x, y in zip(a, b, strict=True)]


def _delta(a, b):
    return [x - y for x, y in zip(a, b, strict=True)]


def _scale(v, factor):
    return [x * factor for x in v]


def _unit(v):
    return _scale(v, 1 / math.hypot(*v))


class WallSite(BaseModel):
    """Part coordinates, in mm. One pair of rim centers for each circular wall."""

    model_config = ConfigDict(extra="forbid")
    start_mm: _Point = Field(description="圆孔一端圆心，长圆沉孔为窄槽外端面第一端圆心 XYZ")
    end_mm: _Point = Field(description="同轴另一端圆心，长圆沉孔取沉槽外端面对应圆心 XYZ")
    other_mm: _Point | None = Field(default=None, description="仅长圆沉孔，窄槽同一端面另一端圆心 XYZ")

    def validate_shape(self, width, length, depth):
        span = math.dist(self.start_mm, self.end_mm)
        if not math.isfinite(span) or span <= _EPS:
            raise ValueError("孔壁两端必须是不同的有效坐标")
        if width is None:
            if self.other_mm is not None:
                raise ValueError("圆孔不应填写 other_mm")
            return
        if self.other_mm is None or depth >= span - _EPS:
            raise ValueError("长圆沉孔需另一端圆心，且沉槽深度必须小于总跨度")
        across = _delta(self.other_mm, self.start_mm)
        pitch = math.hypot(*across)
        if not math.isfinite(pitch) or pitch <= _EPS or abs(pitch - (length - width)) > _EPS:
            raise ValueError("端圆心距应等于窄槽总长减窄槽宽")
        axis = _unit(_delta(self.end_mm, self.start_mm))
        if abs(sum(a * b for a, b in zip(axis, across, strict=True))) > _EPS:
            raise ValueError("端圆心连线必须垂直于孔轴")


def _same_line(a, b):
    return len(a) == 2 and any(math.dist(a[0], p) <= _EPS and math.dist(a[1], q) <= _EPS
                               for p, q in (b, b[::-1]))


def _same_arc(a, b):
    return (abs(a["diameter_mm"] - b[1]) <= _EPS and math.dist(a["center_mm"], b[0]) <= _EPS)


def _same_set(actual, expected, compare):
    if len(actual) != len(expected):
        return False
    remaining = list(actual)
    for item in expected:
        hits = [i for i, value in enumerate(remaining) if compare(value, item)]
        if len(hits) != 1:
            return False
        remaining.pop(hits[0])
    return True


def _matches(face, target):
    kind, diameter, area, arcs, lines = target
    if face["kind"] != kind or not math.isclose(face["area_mm2"], area, abs_tol=1e-5, rel_tol=1e-6):
        return False
    if kind == "cylinder" and (not face["reversed"] or abs(face["diameter_mm"] - diameter) > _EPS):
        return False
    return (_same_set(face["arcs"], arcs, _same_arc)
            and _same_set(face["lines"], lines, _same_line))


def _slot_layer(a, b, across, normal, width):
    """Two semicircular ends plus the two tangent walls between them."""
    span, pitch = math.dist(a, b), math.hypot(*across)
    offsets = [_scale(normal, side * width / 2) for side in (-1, 1)]
    for start, end in ((a, b), (_add(a, across), _add(b, across))):
        lines = [(_add(start, v), _add(end, v)) for v in offsets]
        yield "cylinder", width, math.pi * width * span / 2, [(start, width), (end, width)], lines
    for v in offsets:
        p, q = _add(a, v), _add(b, v)
        r, s = _add(p, across), _add(q, across)
        yield "plane", None, span * pitch, [], [(p, q), (r, s), (p, r), (q, s)]


def _targets(site, hole):
    a, b = site.start_mm, site.end_mm
    span = math.dist(a, b)
    if hole.type == "simple":
        d = hole.diameter_mm
        yield "cylinder", d, math.pi * d * span, [(a, d), (b, d)], []
        return
    yield from slot_targets(site, hole.slot_width_mm, hole.counterbore_width_mm, hole.counterbore_depth_mm)


def slot_targets(site, small, large, depth):
    """Two layers of tangent and end walls plus the annular floor."""
    a, b = site.start_mm, site.end_mm
    axis = _unit(_delta(b, a))
    across = _delta(site.other_mm, a)
    x, y, z = axis
    u, v, w = _unit(across)
    normal = [y*w - z*v, z*u - x*w, x*v - y*u]
    shoulder = _add(b, _scale(axis, -depth))
    yield from _slot_layer(a, shoulder, across, normal, small)
    yield from _slot_layer(shoulder, b, across, normal, large)
    pitch = math.hypot(*across)
    area = (large - small) * pitch + math.pi * (large**2 - small**2) / 4
    arcs, lines = [], []
    for d in (small, large):
        arcs.extend([(shoulder, d), (_add(shoulder, across), d)])
        for side in (-1, 1):
            p = _add(shoulder, _scale(normal, side * d / 2))
            lines.append((p, _add(p, across)))
    yield "plane", None, area, arcs, lines


def check_walls(evidence, hole):
    """Require unique matches, including material removed by subsequent features."""
    if not evidence or evidence.get("status") != "read":
        return {"ok": False, "status": "unavailable"}
    faces = evidence["faces"]
    rows = []
    claimed = set()
    for index, site in enumerate(hole.wall_sites, 1):
        found, missing = [], []
        for target in _targets(site, hole):
            hits = [i for i, f in enumerate(faces) if _matches(f, target)]
            if len(hits) != 1 or hits[0] in claimed:
                missing.append(target[0])
            else:
                found.append(hits[0])
                claimed.add(hits[0])
        rows.append({"site": index, "matched_faces": found, "unmatched_surfaces": missing})
    extra = sorted(set(range(len(faces))) - claimed)
    ok = not extra and all(not row["unmatched_surfaces"] for row in rows)
    return {"ok": ok, "status": "matched" if ok else "mismatch", "sites": rows, "unclaimed_faces": extra}
