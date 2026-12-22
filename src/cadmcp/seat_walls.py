"""Verify the saved bore and two trimmed quarter cylinders of an open +X seat."""
import math

from .hole_walls import _matches
from .rules import _check_cylinder_seat
from .seat_fit import seat_fit


def _targets(part, params):
    hole, = [h for h in part.holes if h.name == part.cylinder_seat["bore"]]
    x, y, floor = hole.instances[0].xyz
    d = hole.drill
    yield "bore", ("cylinder", d, math.pi * d * floor, [((x, y, z), d) for z in (0, floor)], [])
    r = params["root_radius_mm"]
    left, _, front, back = part.pockets[0]["profile"].bbox2d
    top = part.thickness
    for name, side, sign in (("front", front, 1), ("back", back, -1)):
        cx, cy = left + r, side + sign*r
        arcs = [((cx, cy, z), 2*r) for z in (floor, top)]
        lines = [((u, v, floor), (u, v, top)) for u, v in ((left, cy), (cx, side))]
        yield name, ("cylinder", 2*r, math.pi*r*(top-floor)/2, arcs, lines)


def dimensions(walls):
    """Recover the seat dimensions from paired circular edges in part coordinates."""
    def span(key):
        low, high = sorted((arc["center_mm"] for arc in walls[key]["arcs"]), key=lambda p: p[2])
        return low, high[2] - low[2]

    bore, thickness = span("bore")
    front, depth = span("front")
    back, other_depth = span("back")
    radius = walls["front"]["diameter_mm"] / 2
    if abs(2*radius - walls["back"]["diameter_mm"]) > 1e-6 or abs(depth-other_depth) > 1e-6:
        raise ValueError("asymmetric cylinder seat roots")
    return dict(bore_diameter_mm=walls["bore"]["diameter_mm"], bore_length_mm=thickness,
                channel_width_mm=back[1]-front[1]+2*radius, channel_depth_mm=depth,
                root_radius_mm=radius, end_distance_mm=bore[0]-front[0]+radius)


def verify_seat_walls(part, faces):
    finding = _check_cylinder_seat(part)
    if finding["severity"] == "error":
        raise ValueError(finding["message"])
    params = finding["inputs"]
    walls = {}
    for role, target in _targets(part, params):
        hits = [face for face in faces if _matches(face, target)]
        if len(hits) != 1 or hits[0].get("closed") is not (role == "bore"):
            raise ValueError(f"missing, altered or ambiguous cylinder seat wall: {role}")
        walls[role] = hits[0]
    measured = dimensions(walls)
    if any(abs(value - params[key]) > 1e-5 for key, value in measured.items()):
        raise ValueError("saved cylinder seat dimensions differ from planned dimensions")
    result = seat_fit({**params, **measured})
    if (not result.get("width_check", {}).get("met", True)
            or result["remaining_mm"] <= 0 or result["flat_reach_margin_mm"] < -1e-8
            or abs(result.get("clamp_slack_mm", 0.)) > 1e-8):
        raise ValueError("saved cylinder seat fails the declared fit")
    return dict(status="matched", dimensions=measured, result=result, walls=walls, geometry_only=True)
