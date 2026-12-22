"""End projections for equal-leg chamfers and leaders on stepped plates."""
from __future__ import annotations

import math
from collections.abc import Mapping, Set
from typing import Any

from .ir.resolve import ResolvedPart


def rect_chamfer_leader(
    part: ResolvedPart,
    finish: dict[str, Any],
    views: Set[str],
    view_axes: Mapping[str, tuple[str, str]],
) -> tuple[str, str, tuple[float, float], dict[str, Any]] | None:
    """Group distinct parallel edges in a view looking along their length.

    A picked point is on the original edge. In the end view the new diagonal
    lies half a chamfer size inward from each stock limit at its midpoint.
    """
    profile = part.profile
    if (finish["type"] != "chamfer" or finish["edges"] != "points"
            or part.base_type != "extrude" or not profile or profile.shape != "rect"
            or profile.data["corner_radius"] or part.bosses or part.pockets):
        return None

    box = part.bbox
    bounds = ((box.xmin, box.xmax), (box.ymin, box.ymax), (box.zmin, box.zmax))
    return _parallel_leader(finish, views, view_axes, bounds)


def _parallel_leader(finish, views, view_axes, bounds):
    size = finish["size"]
    corners = []
    direction = None
    for point in finish["edge_points"]:
        corner = {}
        for axis, value, (low, high) in zip("xyz", point, bounds, strict=True):
            if math.isclose(value, low, rel_tol=0, abs_tol=1e-7):
                corner[axis] = low + size / 2
            elif math.isclose(value, high, rel_tol=0, abs_tol=1e-7):
                corner[axis] = high - size / 2
            elif not low < value < high:
                return None
            if axis in corner and size >= high - low:
                return None
        # A vertex has three possible edges. A face point has none.
        if len(corner) != 2 or corner in corners:
            return None
        edge_axis, = set("xyz") - corner.keys()
        if direction is not None and direction != edge_axis:
            return None
        direction = edge_axis
        corners.append(corner)

    for view in ("front", "top", "left", "back", "bottom", "right"):
        if view not in views or not corners:
            continue
        horizontal, vertical = view_axes[view]
        if direction in (horizontal[-1], vertical[-1]):
            continue
        anchors = [(c[horizontal[-1]] * (-1 if horizontal.startswith("-") else 1),
                    c[vertical[-1]] * (-1 if vertical.startswith("-") else 1)) for c in corners]
        count = f"{len(anchors)}×" if len(anchors) > 1 else ""
        return view, f"{count}C{size:g}", anchors[0], {
            "outside_view": True, "alternate_anchors": anchors[1:],
        }
    return None


def _plate_chamfers(part):
    """Return the local stock bounds for verified parallel edge breaks."""
    if part.profile.shape != "polygon":
        return None
    if part.bosses and not part.pockets:
        from .ir.raised_plate import raised_geometry

        if raised_geometry(part.profile, part.thickness, part.bosses, part.holes, part.finishes):
            x0, x1, y0, y1 = part.bosses[0]["profile"].bbox2d
            return ((x0, x1), (y0, y1), (0., part.bbox.zmax))
    if part.pockets and not part.bosses:
        from .ir.arm_plate import arm_geometry

        try:
            arm_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes)
        except ValueError:
            return None
        pk, = part.pockets
        x0, x1, y0, y1 = pk["profile"].bbox2d
        return ((x0, x1), (y0, y1), (0., part.thickness-pk["depth"]))
    return None


def _box_group(part, finish, views, bounds):
    """Only group mixed directions when all edges or all but one are proven."""
    from itertools import combinations, product
    from .ir.box_chamfers import box_chamfers, edge_keys

    if ("top" not in views or len(part.finishes) != 1 or finish.get("arc_count")
            or len(finish["edge_points"]) not in (11, 12)):
        return None
    try:
        keys = edge_keys(bounds, finish["edge_points"])
        box_chamfers(bounds, keys, finish["size"])
    except ValueError:
        return None
    edges = {((i, a), (j, b)) for i, j in combinations(range(3), 2) for a, b in product(range(2), repeat=2)}
    text = f"{len(keys)}×C{finish['size']:g}"
    if missing := edges-keys:
        names = (("左", "右"), ("前", "后"), ("下", "上"))
        omitted, = missing
        text += "（除" + "".join(names[i][s] for i, s in omitted) + "棱）"
    anchors = [tuple(bounds[i][s]+(1-2*s)*finish["size"]/2 for i, s in edge)
               for edge in sorted(keys) if edge[1][0] == 1]
    return "top", text, anchors[0], {"outside_view": True, "alternate_anchors": anchors[1:]}


def plate_feature_leader(part, finish, views, view_axes):
    """Keep disk rims, raised pads and arms distinct in their end projections."""
    from .ir.resolve import disk_rims

    if (part.base_type != "extrude" or not part.profile or finish["type"] != "chamfer"
            or finish["edges"] != "points"):
        return None
    profile = part.profile
    size = finish["size"]
    if profile.shape == "circle" and part.bosses and "front" in views:
        from .ir.flange import resolved_flange

        if flange := resolved_flange(part):
            cx, cy = flange["center"]
            x, y, z = finish["edge_points"][0]
            radius = math.hypot(x-cx, y-cy)
            bore = flange["bore"] is not None and abs(radius-flange["bore"]) < 1e-6
            label = "内孔" if bore else ("止口" if z > part.thickness else "盘缘")
            text = label+("上" if z else "下")+f"C{size:g}"
            offset = radius+(size/2 if bore else -size/2)
            at = z-size/2 if z else size/2
            return "front", text, (cx+offset, at), {
                "outside_view": True, "alternate_anchors": [(cx-offset, at)]}
    if profile.shape == "circle" and not (part.bosses or part.pockets):
        if not disk_rims(profile, part.thickness, part.finishes, part.holes):
            return None
        cx, cy = profile.data["center"]
        radius = profile.data["diameter"]/2
        upper = finish["edge_points"][0][2] > part.thickness/2
        text = ("上端" if upper else "下端")+f"C{size:g}"
        for view in ("front", "back", "left", "right"):
            if view in views:
                axis = view_axes[view][0]
                center = (cx if axis[-1] == "x" else cy)*(-1 if axis.startswith("-") else 1)
                z = part.thickness-size/2 if upper else size/2
                return view, text, (center+radius-size/2, z), {
                    "outside_view": True, "alternate_anchors": [(center-radius+size/2, z)]}
        if "top" in views:
            return "top", text, (cx+(radius-size if upper else -radius), cy), {"outside_view": True}
    if profile.shape == "rect" and not (profile.data["corner_radius"] or part.pockets or part.bosses):
        b = part.bbox
        return _box_group(part, finish, views, ((b.xmin, b.xmax), (b.ymin, b.ymax), (b.zmin, b.zmax)))
    if part.thickness and (bounds := _plate_chamfers(part)):
        return _parallel_leader(finish, views, view_axes, bounds)
    return None


def end_step_leader(part, pocket):
    """Size a full-width step normal to its shoulder and point at the shoulder."""
    if (part.base_type != "extrude" or not part.profile or part.profile.shape != "polygon"
            or len(part.pockets) != 1 or pocket["profile"].shape != "polygon"):
        return None
    from .ir.end_step import resolved_step

    try:
        faces, _ = resolved_step(part)
    except ValueError:
        return None
    a, b = faces[3][:2]
    axis = int(a[0] != b[0])
    width = max(abs(p[axis]-a[axis]) for p in faces[1])
    anchor = ((a[0]+b[0])/2, (a[1]+b[1])/2)
    return f"台阶 宽{width:g} 深{pocket['depth']:g}", anchor
