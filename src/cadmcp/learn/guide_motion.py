"""Bound continuous planar drift of a seated rigid product using material points."""
from __future__ import annotations

import math

from pydantic import Field

from ..ir.common import Strict
from .tripod import Distance


class PoseLimit(Strict):
    shift_mm: Distance
    yaw_deg: float = Field(strict=True, gt=0, le=30, allow_inf_nan=False)


def _material_point(body, post, pin, height):
    """Find an interior point close to this guide, strictly within its axial span."""
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.TopAbs import TopAbs_IN
    from OCP.gp import gp_Pnt

    near = BRepExtrema_DistShapeShape(post, body)
    if not near.IsDone() or not near.NbSolution():
        return None
    classifier = BRepClass3d_SolidClassifier(body)
    for i in range(1, min(near.NbSolution(), 8)+1):
        x, y, z = near.PointOnShape2(i).Coord()
        dx, dy = x-pin[0], y-pin[1]
        norm = math.hypot(dx, dy)
        if norm < 1e-6:
            continue
        for step in (.0005, .005, .05):
            for level in (z, z-step, z+step, min(z, height)-step):
                if not 1e-6 < level < height-1e-6:
                    continue
                p = gp_Pnt(x+step*dx/norm, y+step*dy/norm, level)
                classifier.Perform(p, 1e-7)
                if classifier.State() == TopAbs_IN:
                    return list(p.Coord())
    return None


def cover_boundary(points, pins, core, limit, *, budget=8192, void=0.):
    """Cover the cylinder boundary in (tx, ty, yaw), including both angular end disks.

    Each cell is excluded by one material point inside a guaranteed guide core for
    the entire cell. Along any continuous path out of the cylinder the product must
    cross this boundary. No conclusions about disconnected poses or lifted parts.
    """
    radius, angle = limit.shift_mm, math.radians(limit.yaw_deg)
    probes = [(x, y, math.hypot(x, y), pin) for point, pin in zip(points, pins, strict=True)
              if point is not None for x, y in [point[:2]]]
    if not probes:
        return dict(covered=False, reason="no_material_points")
    reach = max(p[2] for p in probes)
    # Centre and half widths in polar translation coordinates and product yaw.
    todo = [(radius, 0., 0., 0., math.pi, angle)]
    todo.extend((radius/2, 0., a, radius/2, math.pi, 0.) for a in (-angle, angle))
    tested, covered, reserve = 0, 0, math.inf
    while todo:
        if tested >= budget:
            return dict(covered=False, tested=tested, reason="boundary_budget")
        tested += 1
        r, phi, a, dr, dp, da = todo.pop()
        tx, ty = r*math.cos(phi), r*math.sin(phi)
        c, s = math.cos(a), math.sin(a)
        # Translation error <= radial change + chord at the central radius.
        arc = 2*r*math.sin(dp/2)
        turn = 2*math.sin(da/2)
        distances = [(math.hypot(tx+c*x-s*y-u, ty+s*x+c*y-v), rho)
                     for x, y, rho, (u, v) in probes]
        depths = [(min(core-d, d-void) if void else core-d, rho) for d, rho in distances]
        margin = max(depth-turn*rho for depth, rho in depths)-dr-arc
        if margin > 1e-6:
            covered += 1
            reserve = min(reserve, margin)
            continue
        if max(d for d, _ in depths) <= 1e-6:
            return dict(covered=False, tested=tested, reason="insufficient_witness",
                        unresolved_pose=[tx, ty, math.degrees(a)])
        widths = [dr, dp, da]
        axis = max(range(3), key=[dr, arc, reach*turn].__getitem__)
        widths[axis] /= 2
        for sign in (-1, 1):
            center = [r, phi, a]
            center[axis] += sign*widths[axis]
            todo.append((*center, *widths))
    return dict(covered=True, tested=tested, excluded_cells=covered, minimum_witness_margin_mm=reserve)


def seated_boundary(body, posts, pins, height, core, limit, *, void=0.):
    points = [_material_point(body, post, pin, height) for post, pin in zip(posts, pins, strict=True)]
    return dict(cover_boundary(points, pins, core, limit, void=void), material_points_mm=points)
