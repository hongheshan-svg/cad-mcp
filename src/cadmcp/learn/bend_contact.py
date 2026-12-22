"""Inner contact strips and outer material bounds through a tangent exit (+X up)."""
import math
from itertools import pairwise

from ..support_envelope import _hull, _point
from .bend_spacing import _extents, _pose
from .feed_advance import _rectangle
from .feed_bearing import _faces, _margin
from .locator_walls import _items
from .slot_bridge import _box
from .step_change import _cut_shape
from .step_pair import _bounds, _mounted
from .tripod import _centroid

_E = 1e-5


def rectangles(work):
    """Tile only the global bottom-facing contact plane. Reject cells spanning any hole."""
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE

    faces = [face for x, face in _faces(work, -1) if abs(x) <= 1e-9]
    limits = [p for f in faces for e in _items(f, TopAbs_EDGE, "Edge") for p in _bounds(e)]
    axes = [sorted({0., *(round(p[i], 7) for p in limits)}) for i in (1, 2)]
    if len(axes[0])*len(axes[1])*len(faces) > 2000:
        raise ValueError("reduce the number of shoulder boundaries")
    result = []
    for l, h in pairwise(axes[0]):
        if h-l <= 4*_E:
            continue
        for a, b in pairwise(axes[1]):
            if b-a <= 4*_E:
                continue
            cell = _rectangle(0., l+_E, h-_E, a+_E, b-_E)
            for face in faces:
                rest = _cut_shape(cell, face)
                if not any(True for _ in _items(rest, TopAbs_FACE, "Face")):
                    result.append((l+_E, h-_E, a+_E, b-_E))
                    break
    if not result:
        raise ValueError("no verified planar material at the specified shoulder height")
    return result


def _outer(parts, r, ey, ez):
    # The outward radial coordinate is a support function over directions.
    # Bound it using a finite fan and the worst cosine to the nearest ray.
    boxes = [_extents(s) for s in parts]
    ymin = min(b[0][1] for b in boxes)-ey
    span = max(abs(p[2]) for box in boxes for p in box)+ez
    if r+ymin <= span:
        raise ValueError("part spans the bend center or exceeds the quarter-turn domain")
    angle = math.atan2(span, r+ymin)
    n = max(2, math.ceil(2*angle/.006))
    upper = -math.inf
    for i in range(n+1):
        t = angle*(2*i/n-1)
        projection = max(_extents(_mounted(s, _pose(0., 0., -t), copy=False))[1][1] for s in parts)
        upper = max(upper, (r+ey)*math.cos(t)+ez*abs(math.sin(t))+projection)
    return dict(inner_mm=-ymin+_E, outer_mm=upper/math.cos(angle/n)-r+_E,
                span_mm=span, end_angle_rad=angle, projections=n+1)


def envelope(work, q):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.TopAbs import TopAbs_SOLID
    from .pad_support import _boolean

    lo, hi = _bounds(work)
    if not lo[0] < 0 < hi[0]:
        raise ValueError("workpiece must straddle the shoulder plane")
    clip = _box(lo[0]-1, 0., lo[1]-1, hi[1]+1, lo[2]-1, hi[2]+1)
    below = list(_items(_boolean(BRepAlgoAPI_Common(work, clip)), TopAbs_SOLID, "Solid"))
    if not below:
        raise ValueError("missing neck below the shoulders")
    whole = _outer([work], q.radius_mm, q.offset_mm, q.tangent_error_mm)
    neck = _outer(below, q.radius_mm, q.offset_mm, q.tangent_error_mm)
    return dict(body=whole, neck=neck, below_mm=-lo[0], center_mm=_centroid(work),
                cells_mm=rectangles(work))


def _bands(cells, radius, axial):
    # Split only for a tighter lower bound. No point sample is credited as area.
    step = max(.1, sum(b-a for _, _, a, b in cells)/3000)
    for low, high, a, b in cells:
        n = math.ceil((b-a)/step)
        for j in range(n):
            left, right = a+(b-a)*j/n, a+(b-a)*(j+1)/n
            near, far = max(0., left-axial, -right-axial), max(-left, right)+axial
            if far >= radius:
                raise ValueError("outside tangent domain")
            yield low, high, left, right, near, far


def _contact(bands, r, inner, outer, center, errors, d0, d1, before):
    # In the transition frame the effective Y of each point is between
    # y+d and hypot(R+y+d,z+e)-R. For a trailing point still on the arc
    # the latter is exact. A leading point already on the line uses y+d.
    area = [0., 0.]
    bounds = {}
    for lo, hi, a, b, near, far in bands:
        if hi <= 0.:
            z = 0. if not before and a >= 0. and near > 0. else far
            if z >= r-inner:
                continue
            hi = min(hi, math.sqrt((r-inner)**2-z*z)-r-d1-_E)
            side = 0
        else:
            z = near if before and b <= 0. else 0.
            lo = max(lo, math.sqrt((r+outer)**2-z*z)-r-d0+_E)
            side = 1
        if hi-lo <= _E:
            continue
        area[side] += (hi-lo)*(b-a)
        # Keep actual extreme vertices in each quadrant. Dropping other
        # vertices can only shrink this conservative stability polygon.
        key = side, a >= 0.
        row = bounds.setdefault(key, {})
        for point in ((lo, a), (lo, b), (hi, a), (hi, b)):
            for axis in (0, 1):
                for sign in (-1, 1):
                    old = row.get((axis, sign))
                    if old is None or sign*point[axis] > sign*old[axis]:
                        row[axis, sign] = point
    hull = _hull({p: _point(p) for row in bounds.values() for p in row.values()})
    margin = _margin(hull, center, errors)[0] if len(hull) >= 3 else None
    return dict(offset_mm=[d0, d1], phase="arc_center" if before else "straight_center",
                area_lower_mm2=max(0., sum(area)-_E), side_areas_mm2=area, margin_mm=margin,
                hull_yz_mm=hull)


def inspect_profile(q, option, evidence):
    hi, ho, tol = option.inner_mm, option.outer_mm, q.edge_error_mm
    r = q.radius_mm
    whole, neck = evidence["body"], evidence["neck"]
    gaps = dict(inner=hi-tol-neck["inner_mm"], outer=ho-tol-neck["outer_mm"],
                guide=q.side_mm-tol-max(whole["inner_mm"], whole["outer_mm"]),
                bottom=q.depth_mm-q.depth_error_mm-evidence["below_mm"])
    issues = []
    for k, gap in gaps.items():
        if gap <= q.min_clearance_mm+_E:
            issues.append(k+"_clearance")
    if q.before_mm/r+whole["end_angle_rad"] >= math.radians(q.angle_deg)-_E:
        issues.append("arc_length")
    if q.after_mm+whole["span_mm"] >= q.length_mm-_E:
        issues.append("entry_length")
    # The side-wall clearance above also keeps every credited contact strip
    # inside both outer edges. Without it, do not report a bearing bound.
    result = dict(profile=option.model_dump(mode="json"), clearance_lower_mm=gaps, issues=issues)
    if min(gaps.values()) <= _E or any(s.endswith("_length") for s in issues):
        return result
    bands = list(_bands(evidence["cells_mm"], r, q.tangent_error_mm))
    n = 40
    offsets = [q.offset_mm*(2*j/n-1) for j in range(n+1)]
    rows = [_contact(bands, r, hi+tol, ho+tol, evidence["center_mm"][1:], q.center_error_yz_mm,
                     a, b, before) for a, b in pairwise(offsets) for before in (True, False)]
    limiting = min(rows, key=lambda t: t["area_lower_mm2"])
    if limiting["area_lower_mm2"] < q.min_area_mm2:
        issues.append("insufficient_area_bound")
    if any(t["margin_mm"] is None or t["margin_mm"] <= _E or min(t["side_areas_mm2"]) <= _E for t in rows):
        issues.append("stability")
    result.update(min_area_mm2=limiting["area_lower_mm2"], limiting=limiting, intervals=len(rows),
                  min_margin_mm=min((t["margin_mm"] for t in rows if t["margin_mm"] is not None), default=None),
                  conditional_bounds_met=not issues)
    return result
