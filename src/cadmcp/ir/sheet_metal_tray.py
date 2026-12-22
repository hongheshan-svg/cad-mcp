"""Resolve a three-sided sheet-metal tray in the part's XY coordinate system."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
import math
from typing import Any

from ..errors import CadError, SPEC_INVALID


Point = tuple[float, float, float]


@dataclass
class TrayPlan:
    section: list[Point]
    section_box: tuple[float, ...]
    side_angle: float
    side_length: float
    side_profiles: list[list[Point]]
    folded_box: tuple[float, ...]
    flat_box: tuple[float, float, float, float]
    bends: list[dict[str, Any]]
    hole_centers: list[Point]
    flat_hole_centers: list[Point]
    hole_positions: list[tuple[float, float]]
    hole_normal: Point
    hole_diameter: float
    end_bend_setback: float
    fillets: list[tuple[str, float, list[Point]]]
    edge_break: tuple[float, list[Point]]
    volume: float


def plan_tray(base, profile, ev, thickness: float, radius: float) -> TrayPlan:
    tray = base.open_tray
    if base.flanges or profile.shape != "rect" or profile.data["corner_radius"]:
        raise CadError(SPEC_INVALID, "open_tray needs a square-cornered rectangular base and no separate flanges")
    if min(thickness, radius) <= 0 or not 0 <= base.k_factor <= 1:
        raise CadError(SPEC_INVALID, "open_tray needs positive thickness and radius and a K factor between 0 and 1")
    end_length, side_length = ev(tray.end_length), ev(tray.side_length)
    end_angle, side_angle = ev(tray.end_angle), ev(tray.side_angle)
    if not all(0 < angle <= 90 for angle in (end_angle, side_angle)):
        raise CadError(SPEC_INVALID, "open_tray bend angles must be greater than 0° and at most 90°")
    near, far, edge_break = ev(tray.near_corner_radius), ev(tray.far_corner_radius), ev(tray.edge_break)
    if min(near, far, edge_break) < 0 or 2 * edge_break >= thickness:
        raise CadError(SPEC_INVALID, "open_tray corner radii cannot be negative and the edge break must be less than half the thickness")

    x0, x1, y0, y1 = profile.bbox2d
    end, side = math.radians(end_angle), math.radians(side_angle)
    end_sin, end_cos, side_sin, side_cos = math.sin(end), math.cos(end), math.sin(side), math.cos(side)
    end_setback, side_setback = (radius * math.tan(angle / 2) for angle in (end, side))
    side_leg = side_length - thickness * math.tan(side / 2)
    start = x0 + end_setback
    width = y1 - y0
    if (end_length <= end_setback + near or side_leg <= side_setback + max(near, far)
            or x1 - start <= near + far or width <= 2 * max(near, side_setback)):
        raise CadError(SPEC_INVALID, "open_tray bend setbacks or corner radii exceed the available flange and base lengths")

    end_tip = (x0 - end_length * end_cos, y0, thickness + end_length * end_sin)
    min_x = end_tip[0] - thickness * end_sin
    section = [end_tip, (x0, y0, thickness), (x1, y0, thickness)]
    section_box = (min_x, y0, 0., x1, y1, end_tip[2])
    side_projects = side_leg * side_cos
    side_rise = side_leg * side_sin
    side_tip_z = thickness + side_rise
    side_ext = side_projects + thickness * side_sin
    # The edge break replaces a right-angle lip corner with a tangent arc.
    # Its reduction in the two projection axes follows the same rotated corner.
    lip_reduction = edge_break * (side_cos + side_sin - 1.)
    formed_box = (min_x, y0 - side_ext + lip_reduction, 0., x1, y1 + side_ext - lip_reduction,
                  max(end_tip[2], side_tip_z - lip_reduction))

    profiles = []
    near_edges = []
    far_edges = []
    edge_break_points = []
    lip_mid_x = (start + near + x1 - far) / 2
    for sign, limits in ((-1, y0), (1, y1)):
        tip_y = limits + sign * side_projects
        profiles.append([(start, limits, thickness), (x1, limits, thickness),
                         (x1, tip_y, side_tip_z), (start, tip_y, side_tip_z)])
        outer_y, outer_z = tip_y + sign * thickness * side_sin, side_tip_z - thickness * side_cos
        mid_y, mid_z = (tip_y + outer_y) / 2, (side_tip_z + outer_z) / 2
        near_edges.append((start, mid_y, mid_z))
        far_edges.append((x1, mid_y, mid_z))
        edge_break_points.extend([(lip_mid_x, tip_y, side_tip_z), (lip_mid_x, outer_y, outer_z)])
    near_edges.extend((end_tip[0] - thickness * end_sin / 2, y, end_tip[2] - thickness * end_cos / 2) for y in (y0, y1))
    edge_break_points.append((end_tip[0], (y0 + y1) / 2, end_tip[2]))
    side_mid_leg = (side_setback + side_leg - near) / 2
    edge_break_points.append((start, y1 + side_mid_leg * side_cos, thickness + side_mid_leg * side_sin))

    end_allowance, side_allowance = ((radius + thickness * base.k_factor) * angle for angle in (end, side))
    end_shift, side_shift = end_allowance / 2 - end_setback, side_allowance / 2 - side_setback
    end_extension, side_extension = end_length + 2 * end_shift, side_leg + 2 * side_shift
    flat_box = (x0 - end_extension, x1, y0 - side_extension, y1 + side_extension)
    bends = [dict(edge=edge, angle=deg, length=length, radius=radius, direction="up", flat_axis=axis,
                  flat_pos=offset, bend_allowance=allowance, k_factor=base.k_factor, expect_z=None)
             for edge, deg, length, axis, offset, allowance in (
                 ("left", end_angle, end_length, "u", x0 - end_shift, end_allowance),
                 ("front", side_angle, side_length, "v", y0 - side_shift, side_allowance),
                 ("back", side_angle, side_length, "v", y1 + side_shift, side_allowance))]
    hole_centers: list[Point] = []
    positions: list[tuple[float, float]] = []
    diameter = 0.
    if holes := tray.end_holes:
        diameter = ev(holes.diameter)
        positions = [(ev(y), ev(distance)) for y, distance in holes.positions]
        # Allow for the rounded lip by staying within its straight portion.
        clearance = diameter / 2
        if diameter <= 0 or any(not (y0 + near + clearance < y < y1 - near - clearance
                                    and end_setback + clearance < distance < end_length - clearance)
                               for y, distance in positions):
            raise CadError(SPEC_INVALID, "open_tray end holes intersect the bend, a rounded corner or an edge")
        if any(math.dist(a, b) <= diameter for a, b in combinations(positions, 2)):
            raise CadError(SPEC_INVALID, "open_tray end holes overlap or touch")
        hole_centers = [(x0 - distance * end_cos, y, thickness + distance * end_sin) for y, distance in positions]
    area = (x1 - x0 + end_extension) * width + 2 * (x1 - start) * side_extension
    area -= (2 * far**2 + 4 * near**2) * (1 - math.pi / 4) + len(hole_centers) * math.pi * (diameter / 2)**2
    flat_holes = [(x0 - distance - 2 * end_shift, y, 0.) for y, distance in positions]
    return TrayPlan(section=section, section_box=section_box, side_angle=side_angle, side_length=side_length,
                    side_profiles=profiles, folded_box=formed_box, flat_box=flat_box, bends=bends,
                    hole_centers=hole_centers, flat_hole_centers=flat_holes,
                    hole_positions=positions, hole_normal=(end_sin, 0., end_cos),
                    hole_diameter=diameter, end_bend_setback=end_setback,
                    fillets=[("OpenCornerRounds", far, far_edges), ("EndCornerRounds", near, near_edges)],
                    edge_break=(edge_break, edge_break_points), volume=area * thickness)
