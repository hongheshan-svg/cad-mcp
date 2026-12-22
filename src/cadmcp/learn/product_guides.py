"""Check vertical drop-in and challenge in-plane guide clearances on aligned STEP solids."""
import itertools
import math

from pydantic import Field, model_validator

from ..ir.common import Strict
from .guide_motion import PoseLimit, seated_boundary
from .step_pair import _bounds, _common, _mounted
from .tripod import Distance, TripodStudy, _radius, _top, load_variants, screen_tripod


class GuidePattern(Strict):
    guide_diameter_mm: Distance
    radial_float_mm: float = Field(strict=True, ge=0, le=10000, allow_inf_nan=False)
    projection_above_support_mm: Distance
    minimum_gap_mm: Distance
    maximum_gap_mm: Distance
    x_range_mm: tuple[Distance, Distance]
    y_range_mm: tuple[Distance, Distance]
    pitch_mm: Distance
    offset_probe_mm: tuple[Distance, Distance]
    yaw_probe_deg: float = Field(strict=True, gt=0, le=30, allow_inf_nan=False)

    @model_validator(mode="after")
    def limits(self):
        if self.guide_diameter_mm/2 - self.radial_float_mm < .001:
            raise ValueError("no common guide core under radial float")
        if self.maximum_gap_mm < self.minimum_gap_mm:
            raise ValueError("unordered clearance band")
        if min(self.guide_diameter_mm, self.projection_above_support_mm, self.minimum_gap_mm, self.pitch_mm) < .001:
            raise ValueError("trial dimensions too small")
        if any(lo > hi for lo, hi in (self.x_range_mm, self.y_range_mm)):
            raise ValueError("unordered grid")
        if math.prod(self.grid_counts()) > 512:
            raise ValueError("increase guide pitch or narrow the search")
        return self

    def grid_counts(self):
        return [1 + math.floor((hi-lo)/self.pitch_mm + 1e-9) for lo, hi in (self.x_range_mm, self.y_range_mm)]


class GuideGrid(GuidePattern):
    plate_size_mm: tuple[Distance, Distance]
    minimum_edge_mm: Distance
    minimum_spacing_mm: Distance


class GuideStudy(GuideGrid):
    support: TripodStudy
    pose_limit: PoseLimit | None = None

    @model_validator(mode="after")
    def variant_budget(self):
        if len(self.support.variants) * math.prod(self.grid_counts()) > 512:
            raise ValueError("increase guide pitch or narrow the search")
        return self


def _post(x, y, radius, height):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    # Relative to the product, a fixed post sweeps from below to the final height.
    # The product support plane is Z=0 and no material lies below it.
    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, -1.), gp_Dir(0, 0, 1)), radius, height+1).Shape()


def _distance(post, body):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    result = BRepExtrema_DistShapeShape(post, body)
    if not result.IsDone() or not math.isfinite(result.Value()):
        raise ValueError("inconclusive solid distance")
    return result.Value()


def _probes(req):
    for sign in (-1, 1):
        for i, axis in enumerate(("x", "y", "yaw")):
            a = math.radians(sign*req.yaw_probe_deg) if i == 2 else 0.
            c, s = math.cos(a), math.sin(a)
            dx = sign*req.offset_probe_mm[0] if i == 0 else 0.
            dy = sign*req.offset_probe_mm[1] if i == 1 else 0.
            yield axis + ("-" if sign < 0 else "+"), [[c, -s, 0, dx], [s, c, 0, dy], [0, 0, 1, 0]]


def _challenge(posts, bodies, req):
    """A witness of obstruction per separate displacement, not a combined motion bound."""
    rows = []
    for body in bodies:
        hits = {}
        for name, matrix in _probes(req):
            moved = _mounted(body, matrix)
            for index, post in enumerate(posts):
                if _distance(post, moved) <= 1e-7:
                    volume = _common(post, moved)
                    if volume > 1e-7:
                        hits[name] = dict(guide_index=index, overlap_mm3=volume)
                        break
            else:
                return None
        rows.append(hits)
    return rows


def _pad_area(faces, x, y, z, radius):
    """Intersect a nominal circular pad with the trimmed coplanar support faces."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopoDS import TopoDS
    from .step_wall_distance import _items

    disk = _mounted(_post(x, y, radius, 1), [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, z-1]])
    cap, = [f for f in _items(disk, TopAbs_FACE, TopoDS.Face) if abs(_bounds(f)[0][2]-z) < 1e-6]
    area = 0.
    for face, _, level in faces:
        if abs(z-level) > 1e-7:
            continue
        op = BRepAlgoAPI_Common(cap, face)
        if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
            raise ValueError("inconclusive reversed pad intersection")
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(op.Shape(), props)
        area += props.Mass()
    if not 0 <= area <= math.pi*radius**2 + 1e-6:
        raise ValueError("invalid reversed pad area")
    return area


def _reversal(bodies, turned, support, xy, req):
    """A symmetric post pattern alone cannot distinguish a centred half-turn."""
    x0, y0 = req.support.origin_xy_mm
    posts = [_post(x, y, req.guide_diameter_mm/2, req.projection_above_support_mm) for x, y in xy]
    radius = req.support.pad_diameter_mm/2
    records = []
    for body, placed in zip(bodies, turned, strict=True):
        reverse = _mounted(placed, [[-1, 0, 0, 0], [0, -1, 0, 0], [0, 0, 1, 0]])
        gaps = [_distance(post, reverse) for post in posts]
        faces, _, z = _top(body)
        # Inverse of the half-turn followed by the support-frame transform.
        room = [_radius(faces, x0-x, y0+y) for x, y in support["plate_xy_mm"]]
        areas = [_pad_area(faces, x0-x, y0+y, z, radius) for x, y in support["plate_xy_mm"]]
        records.append(dict(guide_gaps_mm=gaps, nominal_pad_radii_available_mm=room, pad_areas_mm2=areas,
                            full_pad_faces_possible=min(room) >= radius,
                            orientation_verified=False))
    return records


def _annulus(x, y, radius, height, void):
    post = _post(x, y, radius, height)
    if not void:
        return post
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    cut = BRepAlgoAPI_Cut(post, _post(x, y, void, height+1))
    if not cut.IsDone() or cut.Shape().IsNull():
        raise ValueError("cannot establish annular guide material")
    return cut.Shape()


def screen_guides(bodies, req, *, support=None, keepouts=(), fit=None, retainer=None, other_solids=()):
    if support is None:
        envelope = dict(shift_mm=req.pose_limit.shift_mm, yaw_deg=req.pose_limit.yaw_deg) if req.pose_limit else {}
        support = screen_tripod(bodies, req.support, **envelope)
    result = dict(status="hold", production_release=False, native_verified=False, clamping_verified=False,
                  combined_motion_verified=False, tolerance_verified=False, support=support)
    if support["reason"] != "geometric_candidate":
        return dict(result, reason="support_unresolved")
    x0, y0 = req.support.origin_xy_mm
    turned = [_mounted(body, [[1, 0, 0, -x0], [0, -1, 0, y0], [0, 0, -1, z]])
              for body, z in zip(bodies, support["plane_z_mm"], strict=True)]
    if any(abs(_bounds(body)[0][2]) > 1e-5 for body in turned):
        raise ValueError("support must be the lowest point after inversion")
    radius = req.guide_diameter_mm / 2
    outer = radius + req.radial_float_mm
    core = radius - req.radial_float_mm
    height = req.projection_above_support_mm
    if fit is not None:
        result["fit"] = fit
        if fit["rejected_by"]:
            return dict(result, reason="fit_unresolved")
        outer = fit["outer_radius_mm"]
        core = fit["core_radius_mm"]
        height = fit["minimum_height_mm"]
    void = 0.
    if retainer:
        from .guide_retainer import strip_clear

        result["retainer"] = retainer
        if retainer["rejected_by"]:
            return dict(result, reason="retainer_unresolved")
        void = retainer["void_radius_mm"]
    pads = support["plate_xy_mm"]
    pad_radius = req.support.pad_diameter_mm / 2
    half_x, half_y = (v/2 for v in req.plate_size_mm)
    if any(min(half_x-abs(x), half_y-abs(y)) < pad_radius+req.minimum_edge_mm for x, y in pads):
        return dict(result, reason="plate_too_small")
    if any(math.dist(a, b) < 2*pad_radius+req.minimum_spacing_mm for a, b in itertools.combinations(pads, 2)):
        return dict(result, reason="support_spacing")
    candidates = []
    nx, ny = req.grid_counts()
    for ix, iy in itertools.product(range(nx), range(ny)):
        x = req.x_range_mm[0] + ix*req.pitch_mm
        y = req.y_range_mm[0] + iy*req.pitch_mm
        edge = min(half_x-x, half_y-y)-outer
        if edge < req.minimum_edge_mm or 2*min(x, y) < 2*outer+req.minimum_spacing_mm:
            continue
        xy = list(itertools.product((x, -x), (y, -y)))
        if retainer and not strip_clear(x, half_x, half_y, keepouts, req.minimum_spacing_mm, retainer):
            continue
        if min(math.dist(a, b) for a in xy for b in pads) < outer+pad_radius+req.minimum_spacing_mm:
            continue
        if any(math.dist(a, b) < outer+r+req.minimum_spacing_mm for a in xy for b, r in keepouts):
            continue
        gaps, bounds = [], []
        for u, v in xy:
            post = _post(u, v, radius, req.projection_above_support_mm)
            values = [_distance(post, body) for body in turned]
            # Translation-only studies can use the distance inequality directly.
            lower = min(values)-req.radial_float_mm
            upper = max(values)+req.radial_float_mm
            if fit is not None:
                if min(values) < req.minimum_gap_mm or max(values) > req.maximum_gap_mm:
                    break
                cover = _post(u, v, outer, fit["maximum_height_mm"])
                inner = _annulus(u, v, core, height, void)
                lower = min(_distance(cover, body) for body in turned)
                if retainer:
                    head = _post(u, v, retainer["head_radius_mm"], retainer["entry_height_mm"])
                    lower = min(lower, min(_distance(head, body) for body in turned))
                upper = max(_distance(inner, body) for body in turned)
            if lower < req.minimum_gap_mm or upper > req.maximum_gap_mm:
                break
            bounds.append((lower, upper))
            gaps.append(values)
        else:
            candidates.append((max(b[1] for b in bounds), -edge, xy, gaps, min(b[0] for b in bounds)))

    result.update(grid_layouts=nx*ny, clearance_candidates=len(candidates))
    if req.pose_limit:
        result.update(seated_boundary_covered=False, pose_limit=req.pose_limit.model_dump(), unresolved=[])
    for k, (high, neg_edge, xy, gaps, low) in enumerate(sorted(candidates), 1):
        if k > 8:
            return dict(result, reason="probe_budget")
        # Every displaced guide contains the coaxial radius (r-f) core.
        # Witnessing overlap with that core is sufficient, never necessary.
        posts = [_annulus(x, y, core, height, void) for x, y in xy]
        hits = _challenge(posts, turned, req)
        if hits:
            if other_solids:
                # Extra workpiece solids travel with the contact part. They must
                # clear the posts during a straight drop, not locate against them.
                maximum = fit["maximum_height_mm"] if fit else height
                clearance = [[_distance(_post(x, y, outer, maximum), body)
                              for body in other_solids] for x, y in xy]
                if min(map(min, clearance)) < req.minimum_gap_mm:
                    result["blocked_by_other_solids"] = result.get("blocked_by_other_solids", 0) + 1
                    continue
            if req.pose_limit:
                nominal = [_post(x, y, radius, height) for x, y in xy]
                tests = [seated_boundary(body, nominal, xy, height,
                                         core, req.pose_limit, void=void) for body in turned]
                if not all(t["covered"] for t in tests):
                    result["unresolved"].append(dict(guide_xy_mm=xy, boundaries=tests))
                    continue
                result.update(seated_boundary_covered=True, boundaries=tests,
                              motion_scope="continuous_from_nominal_seated_rigid_xy_yaw")
            if other_solids:
                result["other_gaps_by_guide_mm"] = clearance
            return dict(result, reason="guide_candidate", guide_xy_mm=xy, guide_edge_mm=-neg_edge,
                        gaps_by_guide_mm=gaps, isolated_probes_by_variant=hits, layouts_probed=k,
                        minimum_gap_bound_mm=low, maximum_gap_bound_mm=high,
                        half_turn_by_variant=_reversal(bodies, turned, support, xy, req),
                        common_core_radius_mm=core)
    return dict(result, reason="no_valid_grid_layout")


def review_guides(paths, req):
    bodies, bindings = load_variants(paths, req.support)
    return dict(**screen_guides(bodies, req), unit_bindings=bindings, request=req.model_dump(mode="json"))
