"""Saved geometry checks for equal-pitch, concentric two-level slots."""
import math

from .hole_walls import WallSite, _matches, _same_arc, _same_set, slot_targets
from .locator_pair import _seats


def slot_wall_plan(part):
    if part.base_type != "extrude" or not part.pockets:
        return []
    rows = []
    for group in part.holes:
        if not (group.slot and group.through and group.face == "top" and group.at is not None):
            continue
        for inst, seat in zip(group.instances, _seats(part, group), strict=True):
            if not seat or abs(seat[2]-group.slot["length"]) > 1e-7:
                continue
            a, b, radius = group.capsule(inst)
            rows.append(dict(group=group.name, index=inst.index, recess=seat[0],
                             start_mm=[*a, part.bbox.zmin], other_mm=[*b, part.bbox.zmin],
                             end_mm=[*a, part.bbox.zmax], width_mm=radius*2,
                             recess_width_mm=seat[1], depth_mm=seat[3]))
    return rows


def _walls(row):
    site = WallSite(**{key: row[key] for key in ("start_mm", "end_mm", "other_mm")})
    return slot_targets(site, row["width_mm"], row["recess_width_mm"], row["depth_mm"])


def _oriented(face, target, row):
    """Top slots expose an upward ledge and inward-facing straight walls."""
    if target[0] != "plane":
        return True
    normal = face.get("normal") or ()
    if len(normal) != 3:
        return False
    expected = (0., 0., 1.)
    if not target[3]:  # Rectangle. Project its center towards the slot centerline.
        points = [p for edge in target[4] for p in edge]
        dx, dy = ((row["start_mm"][i] + row["other_mm"][i]) / 2
                  - math.fsum(p[i] for p in points) / len(points) for i in (0, 1))
        radius = math.hypot(dx, dy)
        if not radius:
            return False
        expected = (dx / radius, dy / radius, 0.)
    return math.dist(normal, expected) <= 1e-7


def match_slot_walls(plan, faces, *, rims_only=False):
    """Unrelated faces are expected. Each target must have exactly one distinct match."""
    if not plan:
        raise ValueError("no two-level slots planned")
    used, checks = set(), []
    for row in plan:
        indices = []
        for i, target in enumerate(_walls(row)):
            if rims_only:
                if target[0] != "cylinder":
                    continue
                hits = [j for j, face in enumerate(faces)
                        if _same_set(face["circular_rims"], target[3],
                                     lambda rim, arc: _same_arc(dict(center_mm=rim["center_mm"],
                                                                    diameter_mm=2*rim["radius_mm"]), arc))
                        and math.isclose(2*face["radius_mm"], target[1], abs_tol=1e-5, rel_tol=0)
                        and math.isclose(abs(face["axis"][2]), 1, abs_tol=1e-7, rel_tol=0)]
            else:
                hits = [j for j, face in enumerate(faces) if _matches(face, target) and _oriented(face, target, row)]
            if len(hits) != 1 or hits[0] in used:
                raise ValueError(f"{row['group']}[{row['index']}] {row['recess']}: "
                                 f"expected one distinct face for surface {i}, depth {row['depth_mm']:g} mm")
            indices.append(hits[0])
            used.add(hits[0])
        checks.append(dict(**row, matched_indices=indices))
    return dict(status="rims_only" if rims_only else "matched", slots=checks, matched_faces=len(used),
                production_release=False)
