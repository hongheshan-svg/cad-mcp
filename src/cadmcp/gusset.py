"""Derive a review-only M5 gusset from two orthogonal rows of measured clearance holes."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Annotated

from pydantic import Field, model_validator

from .ir import PartSpec
from .ir.assembly import ComponentSpec, MountingSite
from .ir.assembly_resolve import euler_xyz
from .ir.common import Strict
from .ir.resolve import resolve_part
from .ir.side_drills import side_drill_clearances
from .rules import check_part
from .stepped_joint import _dot, _faces

_Length = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
_Count = Annotated[int, Field(strict=True, ge=2, le=64)]
_EPS = 1e-5  # Numerical coincidence in the nominal CAD model, not a machining tolerance.


class GussetRequest(Strict):
    """M5 family with Ø5.5 clearance and Ø10 counterbores. All lengths in mm."""
    name: str = Field(min_length=1, description="New review part name and instance ID")
    front_plate: str = Field(min_length=1, description="Long leg mate, counterbored")
    left_plate: str = Field(min_length=1, description="End mate, counterbored unless plain_thickness_mm supplied")
    front_count: _Count
    left_count: _Count
    plain_thickness_mm: _Length | None = Field(None, description="Confirmed full thickness of plain end mate only")
    thickness_mm: _Length
    max_length_mm: _Length
    max_height_mm: _Length
    end_margin_mm: _Length = Field(description="Minimum last centre to end distance on both legs")
    foot_mm: _Length = Field(description="Full-height length before taper")
    min_tip_height_mm: int = Field(strict=True, ge=1)
    min_drill_wall_mm: _Length
    front_thread_mm: _Length
    left_thread_mm: _Length
    drill_allowance_mm: _Length
    drill_angle_deg: float = Field(strict=True, gt=0, lt=180, allow_inf_nan=False)
    material: str = Field(min_length=1)
    density_kg_m3: _Length
    surface_treatment: str = Field(min_length=1)

    @model_validator(mode="after")
    def _distinct(self):
        if len({self.name, self.front_plate, self.left_plate}) != 3:
            raise ValueError("expected two distinct mates and a new gusset")
        return self


@dataclass(frozen=True)
class _Bore:
    point: tuple
    inward: tuple
    web: float
    seat: float | None


def _openings(part, plain):
    """Enumerate both senses of a plain bore. A shoulder fixes the sense otherwise."""
    walls = list(_faces(part))
    for i, axes, diameters, ends in walls:
        if any(abs(d - 5.5) > _EPS for d in diameters):
            continue
        for outer, joint in (ends, ends[::-1]):
            web = math.dist(outer, joint)
            if web <= .02:
                continue
            axis = tuple(round((b - a) / web) for a, b in zip(outer, joint))
            if (sum(abs(x) for x in axis) != 1 or any(abs(abs(_dot(v, axis))-1) > 1e-8 for v in axes)
                    or math.dist(joint, [x + web*u for x, u in zip(outer, axis)]) > _EPS):
                continue
            shoulders = []
            stepped_joint = False
            for j, directions, sizes, rims in walls:
                if j == i:
                    continue
                for start, stop in (rims, rims[::-1]):
                    if math.dist(start, joint) <= _EPS and all(
                            abs(abs(_dot(v, axis)) - 1) <= 1e-8 for v in directions):
                        stepped_joint = True
                    if math.dist(start, outer) > _EPS:
                        continue
                    depth = math.dist(start, stop)
                    if math.dist(stop, [x - depth*u for x, u in zip(start, axis)]) <= _EPS:
                        shoulders.append((sizes, directions, depth))
            if stepped_joint:
                continue
            if plain is not None:
                if not shoulders and abs(web - plain) <= _EPS:
                    yield _Bore(tuple(joint), axis, web, None)
            elif len(shoulders) == 1:
                sizes, directions, depth = shoulders[0]
                if (depth > .02 and all(abs(d - 10) <= _EPS for d in sizes)
                        and all(abs(abs(_dot(v, axis))-1) <= 1e-8 for v in directions)):
                    yield _Bore(tuple(joint), axis, web, depth)


def _row(bore, holes, z):
    return [h for h in holes if h.inward == bore.inward
            and abs(_dot(h.point, z) - _dot(bore.point, z)) <= _EPS]


def _layout(front, left, req):
    # Two joint planes and the common midplane define the origin. Never pick a subset
    # of a row to make a requested count, or use a known gusset to align the mates.
    candidates = {}
    for a in front:
        for b in left:
            x, y = b.inward, a.inward
            if _dot(x, y):
                continue
            z = tuple(x[i-2]*y[i-1] - x[i-1]*y[i-2] for i in range(3))
            if abs(_dot(a.point, z) - _dot(b.point, z)) > _EPS:
                continue
            rows = _row(a, front, z), _row(b, left, z)
            if tuple(map(len, rows)) != (req.front_count, req.left_count):
                continue
            coords = _dot(b.point, x), _dot(a.point, y), _dot(a.point, z) - req.thickness_mm/2
            origin = tuple(round(_dot(v, coords), 6) for v in zip(x, y, z))
            if any(abs(_dot(h.point, axis) - _dot(origin, axis)) > _EPS
                   for holes, axis in zip(rows, (y, x)) for h in holes):
                continue
            positions = []
            for holes, axis in zip(rows, (x, y)):
                pos = sorted(round(_dot(h.point, axis) - _dot(origin, axis), 6) for h in holes)
                if pos[0] <= 0 or len(set(pos)) != len(pos):
                    break
                positions.append(pos)
            if len(positions) == 2:
                matrix = [[*r, t] for r, t in zip(zip(x, y, z), origin)] + [[0, 0, 0, 1]]
                candidates[origin, x, y] = matrix, rows, positions
    if len(candidates) != 1:
        raise ValueError(f"expected one orthogonal, coplanar pair of complete bore rows, found {len(candidates)}")
    return next(iter(candidates.values()))


def _part(req, positions, length, height, tip):
    return PartSpec(
        name=req.name, title="加强件试算复核", part_no=f"{req.name}-REVIEW",
        material=req.material, material_density_kg_m3=req.density_kg_m3, surface_treatment=req.surface_treatment,
        parameters=dict(Length=length, Height=height, Foot=req.foot_mm, EndHeight=tip, Thickness=req.thickness_mm),
        base=dict(type="extrude", thickness="Thickness", profile=dict(shape="polygon", points=[
            [0, 1], [1, 0], ["Length", 0], ["Length", "EndHeight"], ["Foot", "Height"], [0, "Height"]])),
        features=[dict(feature="hole", name=name, face=face, type="tapped", size="M5",
                       depth=thread + req.drill_allowance_mm, thread_depth=thread, drill_point_angle=req.drill_angle_deg,
                       positions=[[p, "Thickness/2"] for p in row])
                  for name, face, thread, row in (("TopTap", "front", req.front_thread_mm, positions[0]),
                                                  ("EndTap", "left", req.left_thread_mm, positions[1]))])


def derive_gusset(parts, req: GussetRequest):
    """Return new specifications only. The measured mates remain independent of the proposal."""
    front = list(_openings(parts[req.front_plate], None))
    left = list(_openings(parts[req.left_plate], req.plain_thickness_mm))
    matrix, rows, positions = _layout(front, left, req)
    length, height = [5 * math.ceil((max(row) + req.end_margin_mm) / 5) for row in positions]
    if (length > req.max_length_mm or height > req.max_height_mm or req.foot_mm >= length
            or req.min_tip_height_mm >= height):
        raise ValueError("required rounded stock exceeds envelope or cannot accommodate the specified taper")
    if height - req.min_tip_height_mm > 200:
        raise ValueError("taper search limited to 200 one-millimetre steps")
    for tip in range(req.min_tip_height_mm, height):
        spec = _part(req, positions, length, height, tip)
        part = resolve_part(spec)
        checks = check_part(part)
        gaps = side_drill_clearances(part)
        if not gaps or any(row["status"] != "separate" for row in gaps):
            continue
        walls = [r["wall_mm"] for r in gaps]
        for h in part.holes:
            walls.append((req.thickness_mm - h.drill) / 2)
            centers = sorted(i.uv[0] for i in h.instances)
            walls.extend(b - a - h.drill for a, b in zip(centers, centers[1:]))
        if min(walls) >= req.min_drill_wall_mm and not any(i["severity"] == "error" for i in checks):
            break
    else:
        raise ValueError("no taper meets the nominal drill wall and geometry rules within the specified envelope")

    component = ComponentSpec(id=req.name, source=f"part:{req.name}", place=dict(
        mode="fixed", offset=[r[3] for r in matrix[:3]], rotate=euler_xyz(matrix)))
    sites = []
    for plate, row, feature in zip((req.front_plate, req.left_plate), rows, part.holes):
        for h in sorted(row, key=lambda v: v.point):
            site = MountingSite(tap=req.name, plate=plate, entry_mm=h.point, inward=h.inward,
                                drill_diameter_mm=feature.drill, drill_depth_mm=feature.depth,
                                clearance_diameter_mm=5.5, web_mm=h.web,
                                hole_type="plain" if h.seat is None else "counterbore",
                                seat_diameter_mm=None if h.seat is None else 10, seat_depth_mm=h.seat)
            sites.append(site.model_dump(mode="json", exclude_none=True))
    return dict(part=spec.model_dump(mode="json", exclude_none=True), component=component.model_dump(mode="json"),
                mounting_sites=sites, positions_mm=dict(front=positions[0], left=positions[1]),
                min_drill_wall_mm=min(walls), mass_kg=part.mass_kg, findings=checks,
                review_only=True, limitations="未验证承载、螺纹包络、配合公差、紧固件及工具空间。须复装核孔和精确查干涉。")
