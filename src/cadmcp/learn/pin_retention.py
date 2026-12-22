"""Straight axial access for hypothetical external rings on a measured solid X pin."""
import math

from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .locator_walls import _items
from .paired_span import _distance_bound
from .step_change import _difference
from .step_pair import _bounds, _overlap, _require_solid
from .translation import _gap

_EPS = 1e-6


def _pin_profile(pin, yz, walls, tips):
    """Revolve the measured five straight bands plus optional chamfered ends.

    The two directional differences also detect hollow, notched or enlarged
    areas that would be invisible in a list of full cylindrical faces.
    """
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeRevol
    from OCP.TopAbs import TopAbs_FACE
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt

    y, z = yz
    contour = [(x, diameter/2) for _, _, diameter, lo, hi in walls for x in (lo, hi)]
    for side, end in zip((0, -1), tips, strict=True):
        x, radius = contour[side]
        if abs(x-end) <= _EPS:
            continue
        caps = [(lo, hi) for lo, hi in (_bounds(f) for f in _items(pin, TopAbs_FACE, "Face"))
                if max(abs(lo[0]-end), abs(hi[0]-end)) < _EPS]
        if len(caps) != 1:
            raise ValueError("expected one flat pin end")
        lo, hi = caps[0]
        r = (hi[1]-lo[1])/2
        if (not _EPS < r < radius or math.dist(lo[1:], (y-r, z-r)) > _EPS
                or math.dist(hi[1:], (y+r, z+r)) > _EPS):
            raise ValueError("invalid pin end or non-coaxial chamfer")
        contour.insert(0 if side == 0 else len(contour), (end, r))
    polygon = BRepBuilderAPI_MakePolygon()
    for x, r in [(tips[0], 0.), *contour, (tips[1], 0.)]:
        polygon.Add(gp_Pnt(x, y+r, z))
    polygon.Close()
    profile = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
    axis = gp_Ax1(gp_Pnt(0., y, z), gp_Dir(1., 0., 0.))
    ideal = _require_solid(BRepPrimAPI_MakeRevol(profile, axis).Shape())
    if not _difference(pin, ideal)["same_solid"]:
        raise ValueError("pin differs from solid double-groove profile")


def _pin(pin, yz, span, width, root):
    walls = sorted(_walls(pin, 0, inner=False), key=lambda row: row[3])
    if (len(walls) != 5 or any(math.dist(row[:2], yz) > _EPS for row in walls)
            or any(abs(a[4]-b[3]) > _EPS for a, b in zip(walls, walls[1:]))):
        raise ValueError("expected exactly two complete coaxial pin grooves")
    left, right = walls[1], walls[3]
    diameter = walls[2][2]
    if (diameter <= root+_EPS or any(abs(row[2]-diameter) > _EPS for row in walls[::2])
            or abs(right[3]-left[4]-span) > _EPS
            or any(abs(row[2]-root) > _EPS or abs(row[4]-row[3]-width) > _EPS for row in (left, right))):
        raise ValueError("groove root, width, inner shoulder spacing or shaft diameter mismatch")
    tips = [p[0] for p in _bounds(pin)]
    _pin_profile(pin, yz, walls, tips)
    return diameter, left, right, tips


def _space(neighbors, yz, x_mm, radius):
    from .step_access import _cylinder

    limits = sorted(x_mm)
    tool = _cylinder((0., *yz), (1., 0., 0.), radius, *limits)
    bounds = _bounds(tool)
    nearest, minimum, hits = None, math.inf, []
    candidates = sorted((_distance_bound(bounds, box), key) for key, (_, box) in neighbors.items())
    for bound, key in candidates:
        if bound > minimum+_EPS:
            break
        other = neighbors[key][0]
        gap = _gap(tool, other)
        if gap < minimum:
            nearest, minimum = key, gap
        if gap <= _EPS:
            volume, common = _overlap(tool, other)
            hits.append(dict(member=key, gap_mm=gap, overlap_mm3=volume,
                             overlap_bounds_mm=_bounds(common) if volume else None))
    return dict(clear=not hits, radius_mm=radius, x_mm=limits, nearest=nearest, gap_mm=minimum, hits=hits)


def screen_retention(models, yz, *, shoulder_span_mm, groove_mm, root_diameter_mm, ring_mm,
                     envelope_radius_mm, opening_radius_mm, approach_mm):
    """Check each ring at the outer shoulder and its expanded axial sweep.

    approach_mm is the initial gap from the near face of the ring to the pin
    tip. The conservative solid cylinders test neighbors only. They cannot
    establish inner opening, elastic deformation, groove fit or retaining load.
    """
    _numbers(yz, 2)
    values = [shoulder_span_mm, groove_mm, root_diameter_mm, ring_mm, envelope_radius_mm,
              opening_radius_mm, approach_mm]
    _numbers(values, 7)
    if min(values) <= _EPS or ring_mm > groove_mm or opening_radius_mm < envelope_radius_mm:
        raise ValueError("invalid retaining ring, groove or approach dimensions")
    if (not isinstance(models, dict) or not {"anchor", "axle"} <= models.keys()
            or any(not isinstance(k, str) or not k.strip() for k in models)):
        raise ValueError("expected a registered axle, anchor and named surrounding solids")
    bodies = {k: _require_solid(v) for k, v in models.items()}
    diameter, left, right, tips = _pin(bodies.pop("axle"), yz, shoulder_span_mm, groove_mm, root_diameter_mm)
    if envelope_radius_mm <= diameter/2:
        raise ValueError("ring envelope must extend beyond the shaft")
    neighbors = {k: (v, _bounds(v)) for k, v in bodies.items()}
    sides, issues = [], []
    for sign, label, groove, tip in zip((-1, 1), ("-X", "+X"), (left, right), tips, strict=True):
        outer = groove[3] if sign < 0 else groove[4]
        inner = outer-sign*ring_mm
        start = tip+sign*approach_mm
        seated = _space(neighbors, yz, [inner, outer], envelope_radius_mm)
        approach = _space(neighbors, yz, [inner, start+sign*ring_mm], opening_radius_mm)
        for phase, check in (("seated", seated), ("approach", approach)):
            if not check["clear"]:
                issues.append(f"{label}:{phase}_envelope_unresolved")
        sides.append(dict(side=label, tip_x_mm=tip, groove_x_mm=list(groove[3:]),
                          groove_mm=groove[4]-groove[3], root_diameter_mm=groove[2],
                          ring_x_mm=seated["x_mm"], center_mm=[(outer+inner)/2, *yz],
                          stroke_mm=abs(inner-start), seated=seated, approach=approach))
    return dict(seated_clear=all(r["seated"]["clear"] for r in sides),
                approach_clear=all(r["approach"]["clear"] for r in sides), issues=issues, sides=sides,
                shaft_diameter_mm=diameter, shoulder_span_mm=right[3]-left[4],
                groove_mm=left[4]-left[3], root_diameter_mm=left[2], ring_mm=ring_mm,
                initial_tip_gap_mm=approach_mm, inner_opening_verified=False,
                retention_verified=False, production_release=False, motion_authorized=False)
