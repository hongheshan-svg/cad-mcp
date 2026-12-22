"""Screen vector thread symbols independently of the reference's tap flags."""
import ctypes
import math

from ..pdf_delivery import MM_PER_POINT

# Sheet mm, for quantized vector coordinates only. Never a manufacturing tolerance.
_TOL = .06


def _paths(page):
    import pypdfium2.raw as raw

    budget = 100_000
    for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_PATH], max_depth=1):
        n = raw.FPDFPath_CountSegments(obj)
        budget -= n+1
        if n < 0 or budget < 0:
            raise ValueError("excessive or invalid PDF paths")
        fill, stroke = ctypes.c_int(), ctypes.c_int()
        if not raw.FPDFPath_GetDrawMode(obj, fill, stroke) or not stroke.value or fill.value:
            continue
        matrix = obj.get_matrix()
        points = []
        for i in range(n):
            seg = raw.FPDFPath_GetPathSegment(obj, i)
            if not seg:
                raise ValueError("invalid PDF segment")
            kind = raw.FPDFPathSegment_GetType(seg)
            if kind == raw.FPDF_SEGMENT_MOVETO:
                if points:
                    yield points
                points = []
            elif kind != raw.FPDF_SEGMENT_LINETO or points is None:
                points = None
                continue
            x, y = ctypes.c_float(), ctypes.c_float()
            if not raw.FPDFPathSegment_GetPoint(seg, x, y):
                raise ValueError("missing PDF point")
            points.append(tuple(v*MM_PER_POINT for v in matrix.on_point(x.value, y.value)))
        if points:
            yield points


def _sweep(points, center):
    angles = [math.atan2(y-center[1], x-center[0]) for x, y in points]
    steps = [math.degrees(math.remainder(b-a, math.tau)) for a, b in zip(angles, angles[1:])]
    if not (0 < min(steps) <= max(steps) < 32 or -32 < min(steps) <= max(steps) < 0):
        return 0
    return abs(sum(steps))


def _center(pts):
    # Fit a circle in local coordinates. Polygon extrema need not be at
    # cardinal angles, so their midpoint can bias the concentricity check.
    x0, y0 = [sum(col)/len(pts) for col in zip(*pts)]
    xx = yy = xy = xr = yr = 0.
    for u, v in pts:
        x, y = u-x0, v-y0
        xx += x*x
        yy += y*y
        xy += x*y
        xr += x*(x*x+y*y)
        yr += y*(x*x+y*y)
    det = xx*yy-xy*xy
    if det <= 1e-9:
        return None
    return [x0+(yy*xr-xy*yr)/(2*det), y0+(xx*yr-xy*xr)/(2*det)]


def circles(paths):
    closed, arcs = [], []
    for pts in paths:
        if not 14 <= len(pts) <= 1024 or not all(math.isfinite(v) for p in pts for v in p):
            continue
        if math.dist(pts[0], pts[-1]) > _TOL:
            arcs.append(pts)
        else:
            center = _center(pts)
            if center is None:
                continue
            radii = [math.dist(p, center) for p in pts]
            radius = sum(radii)/len(radii)
            if (radius > .5 and max(radii)-min(radii) <= _TOL
                    and abs(_sweep(pts, center)-360) < 2):
                closed.append(dict(center_mm=center, diameter_mm=radius*2, outer_arcs_mm=[]))
        if len(closed)+len(arcs) > 256:
            return []
    for circle in closed:
        center = circle["center_mm"]
        for pts in arcs:
            radius = math.dist(pts[0], center)
            if radius <= circle["diameter_mm"]/2+2*_TOL:
                continue
            if not all(abs(math.dist(p, center)-radius) <= _TOL for p in pts):
                continue
            if 250 <= _sweep(pts, center) <= 310:
                circle["outer_arcs_mm"].append(2*sum(math.dist(p, center) for p in pts)/len(pts))
    return closed


def sheet_circles(page, anchors=()):
    if page.get_rotation():
        return []
    try:
        from .purchase_leaders import trace

        paths = list(_paths(page))
        if anchors:
            trace(paths, anchors)
        return circles(paths)
    except ValueError:
        return []


def _views(sites, rings):
    # The reference is transcribed in front-view axes. Locate by all drill
    # circles before inspecting any arc. Never use thread labels to break ties.
    anchor = max(sites, key=lambda s: s["drill_mm"])
    for scale in (.1, .2, .25, .5, 1., 2., 5.):
        for ring in rings:
            if abs(ring["diameter_mm"]-anchor["drill_mm"]*scale) > 2*_TOL:
                continue
            origin = [a-scale*b for a, b in zip(ring["center_mm"], anchor["xy_mm"])]
            matched = {}
            for site in sites:
                xy = [a+scale*b for a, b in zip(origin, site["xy_mm"])]
                hits = [i for i, c in enumerate(rings)
                        if abs(c["diameter_mm"]-scale*site["drill_mm"]) <= 2*_TOL
                        and math.dist(c["center_mm"], xy) <= _TOL]
                if len(hits) != 1 or hits[0] in matched:
                    break
                matched[hits[0]] = site
            else:
                yield scale, origin, matched


def unique_view(reference, review):
    """Use one registration for thread arcs, counterbores and leaders."""
    from ..plate_layout import _layout

    rings = review.get("sheet_circles", [])
    if not rings:
        return None
    _, sites, _ = _layout(reference)
    if not 3 <= len(sites) <= 128:
        return None
    views = _views(sites, rings)
    first = next(views, None)
    return first if next(views, None) is None else None


def compare_symbols(reference, review, view):

    result = dict(status="unresolved", placement_verified=False, production_release=False)
    threads = review["pdf_threads"]
    if len(threads) != 1 or "pilot_mm" not in threads[0]:
        return result
    t = threads[0]
    rings = review.get("sheet_circles", [])
    if view is None or any(h.type == "tapped" and abs(h.nominal-t["nominal_mm"]) > 1e-5
                           for h in reference.holes):
        return result
    scale, origin, matched = view
    sites = matched.values()
    if scale*(t["nominal_mm"]-t["pilot_mm"]) <= 4*_TOL:
        return result
    if any(i not in matched and abs(c["diameter_mm"]-scale*t["pilot_mm"]) <= 2*_TOL
           and c["outer_arcs_mm"] for i, c in enumerate(rings)):
        return result
    result.update(sheet_scale=scale, origin_mm=origin, sites=[])
    for i, site in matched.items():
        c = rings[i]
        arcs = c["outer_arcs_mm"]
        if abs(site["drill_mm"]-t["pilot_mm"]) > 1e-5:
            continue
        if arcs and (len(arcs) != 1 or abs(arcs[0]-t["nominal_mm"]*scale) > 2*_TOL):
            return result
        result["sites"].append(dict(xy_mm=site["xy_mm"], sheet_xy_mm=c["center_mm"],
                                    expected=bool(site["thread"]), symbol=bool(arcs)))
    rows = result["sites"]
    if (sum(r["symbol"] for r in rows) == t["count"] == sum(r["expected"] for r in rows)
            and sum(bool(s["thread"]) for s in sites) == t["count"]):
        result["status"] = ("candidate_match" if all(r["symbol"] == r["expected"] for r in rows)
                            else "position_conflict")
    return result
