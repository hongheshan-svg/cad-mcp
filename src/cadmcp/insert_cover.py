"""Free-state overlap of a seated, round-ended cylinder and a centered U notch."""
import math


COVER_INPUTS = {"mouth_width_mm", "mouth_inset_mm", "lip_radius_mm", "end_round_mm",
                "cover_thickness_mm", "back_round_mm"}


def _arc(radius, y):
    """Integrals of 2 sqrt(R²-y²) and its first moment from 0 to y."""
    x = math.sqrt(max(0., (radius-y)*(radius+y)))
    return y*x + radius**2*math.atan2(y, x), 2/3 * (radius-x)*(radius**2+radius*x+x*x)


def _section(radius, half, inset, lip):
    """Area and signed first moment about the root, positive toward the opening."""
    if radius <= half:
        return 0., 0.
    # Behind the root the overlap is a half-annulus. In front, terminate
    # at the first intersection with a straight flank or its rounded lip.
    area = math.pi/2*(radius-half)*(radius+half)
    moment = -2/3*(radius-half)*(radius**2 + radius*half + half**2)
    y = min(inset, math.sqrt((radius-half)*(radius+half)))
    start = inset-lip
    if y > start and math.hypot(half+lip, inset) > radius:
        lo, hi = start, y
        for _ in range(52):
            mid = (lo+hi)/2
            width = half + lip - math.sqrt(max(0., lip**2-(mid-start)**2))
            if math.hypot(width, mid) < radius:
                lo = mid
            else:
                hi = mid
        y = (lo+hi)/2
    strip, first = _arc(radius, y)
    area += strip - 2*half*y
    moment += first - half*y*y
    if y > start:
        arc, first = _arc(lip, min(lip, y-start))
        area += arc - 2*lip*(y-start)
        moment += first + start*arc - lip*(y*y-start*start)
    return area, moment


def _overlap(radius, height, half, inset, lip, edge):
    """Integrate the end round by angle. The remaining cylinder is prismatic."""
    if height <= 0 or radius <= half:
        return 0., None
    area, moment = _section(radius, half, inset, lip)
    straight = max(0., height-edge)
    volume, my, mz = area*straight, moment*straight, area*straight**2/2
    if edge:
        # z = height - edge + edge sin(theta), measured from cover underside.
        lower = math.asin(max(0., 1-height/edge))
        upper = math.acos(max(0., 1-(radius-half)/edge))
        if lower < upper:
            previous = None
            for power in range(4, 14):
                n = 2**power
                delta = (upper-lower)/n
                sums = [0., 0., 0.]
                for i in range(n+1):
                    angle = lower + i*delta
                    c = math.cos(angle)
                    z = height-edge+edge*math.sin(angle)
                    a, m = _section(radius-edge+edge*c, half, inset, lip)
                    weight = (1 if i in (0, n) else 4 if i % 2 else 2)*edge*c*delta/3
                    sums[0] += a*weight
                    sums[1] += m*weight
                    sums[2] += z*a*weight
                if previous and all(math.isclose(u, v, rel_tol=1e-9, abs_tol=1e-11)
                                    for u, v in zip(previous, sums)):
                    break
                previous = sums
            else:
                raise ValueError("cover overlap integration did not converge")
            volume += sums[0]
            my += sums[1]
            mz += sums[2]
    if volume <= 0:
        return 0., None
    return volume, [0., my/volume, mz/volume]


def cover_overlap(values, limits, fit):
    if not COVER_INPUTS <= values.keys():
        raise ValueError("missing U-notch inputs: " + ", ".join(sorted(COVER_INPUTS-values.keys())))
    if fit["offset_bound_mm"] != 0:
        raise ValueError("cover overlap requires centered axes")
    half = float(values["mouth_width_mm"])/2
    inset = float(values["mouth_inset_mm"])
    lip = float(values["lip_radius_mm"])
    edge = float(values["end_round_mm"])
    land = float(values["cover_thickness_mm"] - values["back_round_mm"])
    radii = [float(d)/2 for d in (values["insert_mm"], *limits["insert"])]
    heights = [fit[k] for k in ("nominal_projection_mm", "projection_min_mm", "projection_max_mm")]
    if (not 0 < half or not 0 <= lip <= inset or not 0 <= edge < min(radii)
            or edge > float(min(values["depth_mm"], *limits["depth"]))
            or 2*edge > float(min(values["length_mm"], *limits["length"]))
            or values["back_round_mm"] < 0 or not 0 < land or max(heights) > land):
        raise ValueError("invalid U-notch dimensions or projection beyond straight cover land")
    if max(*radii, half, inset, land) > 1e6 or min(*radii, half, land) < 1e-6:
        raise ValueError("cover dimensions exceed numerical range")
    # With fixed rounds and cover geometry, increasing either free diameter
    # or projection nests the previous solid, so these two corners bound volume.
    nominal, low, high = [_overlap(r, h, half, inset, lip, edge) for r, h in zip(radii, heights)]
    return dict(cover_land_mm=land, cover_overlap_mm3=nominal[0], cover_overlap_min_mm3=low[0],
                cover_overlap_max_mm3=high[0], cover_centroid_local_mm=nominal[1],
                cover_opening_margin_mm=float((values["mouth_width_mm"]-values["insert_mm"])/2),
                cover_centered_only=True,
                production_release=False)
