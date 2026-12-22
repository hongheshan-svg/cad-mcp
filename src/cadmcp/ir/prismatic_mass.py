"""Volume of independent straight cuts through nonoverlapping height layers."""
from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import combinations

from .resolve import (Box, ResolvedHole, ResolvedProfile, _poly_area, _signed_poly_area, dist_to_outline, face_plane,
                      polygon_fillet_geometry)


type Range = tuple[float, float]
type Bounds = tuple[Range, Range, Range]


@dataclass(frozen=True)
class _CutRegion:
    bounds: Bounds
    vertical_bore: tuple[tuple[float, float], float] | None = None


def slot_overtravel(stock: ResolvedProfile, pocket: dict) -> float:
    """Area outside a square-cornered blank along a capsule's straight axis."""
    pr = pocket["profile"]
    if (stock.shape != "rect" or stock.data["corner_radius"] or pr.shape != "slot"
            or pocket["face"] not in ("top", "bottom") or pocket["at"] is not None
            or pr.data["angle"] % 90):
        return 0.
    axis = int(pr.data["angle"] % 180 == 90)
    x0, x1, y0, y1 = stock.bbox2d
    bounds = ((x0, x1), (y0, y1))
    center, across = pr.data["center"][axis], pr.data["center"][1-axis]
    radius = pr.data["width"]/2
    straight = pr.data["length"]/2-radius
    if radius <= 0 or straight < 0 or not bounds[1-axis][0]+radius <= across <= bounds[1-axis][1]-radius:
        return 0.

    def outside(distance):
        # Integrate a circular segment if the stock edge cuts through a cap.
        if distance >= straight+radius:
            return 0.
        if distance >= straight:
            x = min(radius, distance-straight)
            return radius**2*math.acos(x/radius)-x*math.sqrt(max(0., radius**2-x*x))
        if distance >= -straight:
            return math.pi*radius**2/2+2*radius*(straight-distance)
        return pr.area-outside(-distance)

    a, b = bounds[axis]
    return outside(center-a)+outside(b-center)


def _overlap(a: Range, b: Range) -> Range:
    return max(a[0], b[0]), min(a[1], b[1])


def _intersects(a: Bounds, b: Bounds) -> bool:
    return all(hi - lo > 1e-8 for lo, hi in (_overlap(x, y) for x, y in zip(a, b, strict=True)))


def _clipped_area(outline, x_range: Range, y_range: Range) -> float:
    vertices = outline
    for axis, limits in enumerate((x_range, y_range)):
        for boundary, sign in zip(limits, (1, -1), strict=True):
            clipped = []
            for start, end in zip(vertices, vertices[1:] + vertices[:1], strict=True):
                inside_start = sign * (start[axis] - boundary) >= 0
                inside_end = sign * (end[axis] - boundary) >= 0
                if inside_start != inside_end:
                    factor = (boundary - start[axis]) / (end[axis] - start[axis])
                    clipped.append(tuple(a + factor * (b - a) for a, b in zip(start, end, strict=True)))
                if inside_end:
                    clipped.append(end)
            vertices = clipped
    return _poly_area(vertices)


def _prism_bounds(profile: ResolvedProfile, height: Range) -> Bounds:
    x0, x1, y0, y1 = profile.bbox2d
    return (x0, x1), (y0, y1), height


def _disk_center_clearance(axis, axes, center, profile, bounds) -> float | None:
    if axis == 2:
        return dist_to_outline(center[:2], profile.outline)
    if profile.shape != "rect":
        return None
    (u0, u1), (v0, v1) = (bounds[i] for i in axes)
    rectangle = [(u0, v0), (u1, v0), (u1, v1), (u0, v1)]
    return dist_to_outline(tuple(center[i] for i in axes), rectangle)


def _round_through_cut(hole, layers, extents):
    radius = hole.drill / 2
    cut_regions = []
    length = 0.0
    for instance in hole.instances:
        axis = next(i for i, value in enumerate(instance.normal) if value)
        axes = [i for i in range(3) if i != axis]
        center = instance.xyz
        travel = _overlap(extents[axis], (extents[axis][0], center[axis]) if instance.normal[axis] > 0
                          else (center[axis], extents[axis][1]))
        cutter = tuple(travel if i == axis else (value - radius, value + radius) for i, value in enumerate(center))
        instance_length = 0.0
        for profile, bounds in layers:
            if not _intersects(cutter, bounds):
                continue
            distance = _disk_center_clearance(axis, axes, center, profile, bounds)
            if distance is None or -radius + 1e-8 < distance < radius - 1e-8:
                return None
            if distance <= -radius + 1e-8:
                continue
            clipped = tuple(_overlap(a, b) for a, b in zip(cutter, bounds, strict=True))
            lo, hi = clipped[axis]
            instance_length += hi - lo
            cut_regions.append(_CutRegion(clipped, (center[:2], radius) if axis == 2 else None))
        if instance_length <= 0:
            return None
        length += instance_length
    return math.pi * radius ** 2 * length, cut_regions


def _intersects_round(bounds, center, radius, cut: _CutRegion) -> bool:
    if not _intersects(bounds, cut.bounds):
        return False
    if cut.vertical_bore is None:
        return True
    bore_center, bore_radius = cut.vertical_bore
    return math.dist(center, bore_center) + bore_radius > radius + 1e-8


def _vertical_fillet_adjustment(profile, thickness, finishes, cut_regions):
    """Signed removal for isolated rounds of identified vertical base edges."""
    winding = _signed_poly_area(profile.outline)
    rounds = []
    for finish in finishes:
        if finish["type"] != "fillet" or finish["edges"] != "points":
            continue
        radius = finish["size"]
        for x, y, z in finish["edge_points"]:
            if abs(z - thickness / 2) > 1e-7:
                continue
            corner = x, y
            geometry = polygon_fillet_geometry(profile.outline, corner, radius)
            if geometry is None:
                continue
            midpoint, (first, second) = geometry
            a, b = (first[0] - x, first[1] - y), (second[0] - x, second[1] - y)
            cross = a[0] * b[1] - a[1] * b[0]
            theta = math.atan2(abs(cross), a[0] * b[0] + a[1] * b[1])
            area = radius * math.hypot(*a) - radius ** 2 * (math.pi - theta) / 2
            bounds = tuple((min(values), max(values)) for values in zip(corner, first, second, strict=True))
            region = (*bounds, (0, thickness))
            shift = radius / math.dist(corner, midpoint)
            center = tuple(p + shift * (p - q) for p, q in zip(midpoint, corner, strict=True))
            amount = math.copysign(area * thickness, -cross * winding)
            rounds.append((region, center, radius, amount))
    return sum(amount for index, (region, center, radius, amount) in enumerate(rounds)
               if not any(_intersects_round(region, center, radius, cut) for cut in cut_regions)
               and not any(index != other and _intersects(region, rect) for other, (rect, *_) in enumerate(rounds)))


def estimate_prismatic_cuts(profile: ResolvedProfile, thickness: float, box: Box, bosses: list[dict],
                            holes: list[ResolvedHole], pockets: list[dict], finishes: list[dict]) -> float | None:
    """Clip round through bores and vertical rectangular pockets to the stock layers."""
    if profile.shape not in {"rect", "polygon"} or profile.data.get("corner_radius"):
        return None
    if any(not h.through or h.slot or h.cbore or h.csink for h in holes):
        return None
    if any(b["profile"].shape != "rect" or b["profile"].data["corner_radius"] or b["height"] <= 0 for b in bosses):
        return None
    layers = [(profile, _prism_bounds(profile, (0, thickness)))]
    layers.extend((b["profile"], _prism_bounds(b["profile"], (b["z0"], b["z0"] + b["height"]))) for b in bosses)
    if any(_intersects(a[1], b[1]) for a, b in combinations(layers, 2)):
        return None
    extents = (box.xmin, box.xmax), (box.ymin, box.ymax), (box.zmin, box.zmax)
    cut_regions = []
    removed = 0.0
    for pocket in pockets:
        cut, face, depth = pocket["profile"], pocket["face"], pocket["depth"]
        if face not in {"top", "bottom"} or cut.shape != "rect" or cut.data["corner_radius"] or depth <= 0:
            return None
        plane = face_plane(face, box, pocket["at"])
        pocket_range = (plane - depth, plane) if face == "top" else (plane, plane + depth)
        cutter = _prism_bounds(cut, pocket_range)
        for stock, bounds in layers:
            if not _intersects(cutter, bounds):
                continue
            x, y, height = (_overlap(a, b) for a, b in zip(cutter, bounds, strict=True))
            area = _clipped_area(stock.outline, x, y)
            if area > 0:
                removed += area * (height[1] - height[0])
                cut_regions.append(_CutRegion((x, y, height)))
    for hole in holes:
        cut = _round_through_cut(hole, layers, extents)
        if cut is None:
            return None
        volume, regions = cut
        removed += volume
        cut_regions.extend(regions)
    if any(_intersects(a.bounds, b.bounds) for a, b in combinations(cut_regions, 2)):
        return None
    return removed + _vertical_fillet_adjustment(profile, thickness, finishes, cut_regions)
