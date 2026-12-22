"""Rigid handling tools on a horizontal plate transfer followed by vertical seating."""
from itertools import combinations
import math

from .configuration_pairs import _inspect
from .step_pair import _bounds, _require_solid, _volume_center
from .translation import check_translation

_BUDGET = 2048


def _member(name, solid):
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_VERTEX

    _require_solid(solid)
    volume, _ = _volume_center(solid)
    box = _bounds(solid)
    tolerance = max(BRep_Tool.MaxTolerance_s(solid, k) for k in (TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX))
    if (not math.isfinite(tolerance) or tolerance < 0 or
            any(not (math.isfinite(a) and math.isfinite(b) and a < b) for a, b in zip(*box, strict=True))):
        raise ValueError("invalid handling solid bounds or tolerance: "+name)
    return solid, dict(instance=name, volume_mm3=volume, bounds_mm=box, tolerance_mm=tolerance)


def _path(centers, clearance):
    def number(v):
        return type(v) in (int, float) and math.isfinite(v) and math.ulp(v) <= 1e-6

    if (not number(clearance) or clearance <= 0 or not isinstance(centers, (list, tuple))
            or len(centers) != 3 or any(not isinstance(p, (list, tuple)) or len(p) != 3
                                        or not all(map(number, p)) for p in centers)):
        raise ValueError("expected three finite XYZ centers and positive handling clearance")
    start, turn, end = map(tuple, centers)
    if (start[2] != turn[2] or math.dist(start, turn) <= 1e-6
            or turn[:2] != end[:2] or turn[2]-end[2] <= 1e-6):
        raise ValueError("expected horizontal feed followed by downward seating")
    return [start, turn, end]


def check_handling(plate, fixed, tools, centers, clearance_mm):
    """Screen registered tools only. The caller checks plate travel and intentional seating.

    Tools are already placed in the centered plate frame, obstacles in world coordinates.
    No positive contact area, grip force, pickup, release or return motion is inferred.
    """
    path = _path(centers, clearance_mm)
    if (not isinstance(tools, dict) or not tools or not isinstance(fixed, dict) or not fixed
            or any(not isinstance(k, str) or not k or k.strip() != k for k in (*tools, *fixed))
            or len({k.casefold() for k in (*tools, "plate")}) != len(tools)+1):
        raise ValueError("expected named solids, distinct tools and fixed obstacles")
    group = [_member("plate", plate), *(_member(k, v) for k, v in tools.items())]
    lo, hi = group[0][1]["bounds_mm"]
    if max(abs(lo[2]), abs(lo[0]+hi[0])/2, abs(lo[1]+hi[1])/2) > 1e-6:
        raise ValueError("expected centered plate with bottom at local Z=0")
    obstacles = [_member(k, v) for k, v in fixed.items()]
    # Relative poses never change. Two independent Boolean orders distinguish
    # intentional touching from penetration, including a fully enclosed tool.
    pairs = [_inspect(a, b) for a, b in combinations(group, 2)]
    issues = ["penetration:"+row["a"]+":"+row["b"] for row in pairs if row["status"] == "overlap"]
    detached = [row["b"] for row in pairs if row["a"] == "plate" and row["status"] == "separated"]
    # A single common distance budget covers both legs and all tool/fixed pairs.
    guard = (max(m["tolerance_mm"] for _, m in group[1:]) +
             max(m["tolerance_mm"] for _, m in obstacles))
    travel = check_translation(tools, fixed, path, clearance_mm+guard, _BUDGET)
    status = "blocked" if issues else travel["status"]
    if travel["status"] != "clear":
        issues.append("travel:"+travel.get("reason", "clearance"))
    return dict(status=status, passed=status == "clear", issues=issues, pairs=pairs, travel=travel,
                clearance_mm=clearance_mm, tolerance_guard_mm=guard, distance_budget=_BUDGET,
                detached_from_plate=detached, scope="tool_pairs_plate_contact_and_tool_travel",
                grip_verified=False, motion_authorized=False, production_release=False)
