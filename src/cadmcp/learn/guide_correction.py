"""Can a lateral/vertical registration correction clear a rigid guide pair?"""
import math

from pydantic import model_validator

from ..drawing_delivery import Label
from ..ir.common import Strict
from .step_pair import _bounds
from .tripod import Coordinate, Distance

_EPS = 1e-5


def match_regions(expected, detected):
    """Require an unambiguous bijection. Equal volumes on opposite sides are common."""
    def matches(region, hit):
        location = hit.get("location")
        if not isinstance(location, dict):
            return False
        for key, coords in (("body_box_mm", [*region["low_mm"], *region["high_mm"]]),
                            ("centroid_mm", region["centroid_mm"])):
            row = location.get(key)
            if (not isinstance(row, list) or len(row) != len(coords)
                    or not all(type(x) in (float, int) and math.isfinite(x) for x in row)
                    or math.dist(row, coords) > .001):
                return False
        return math.isclose(hit["volume_mm3"], region["volume_mm3"], abs_tol=1e-6, rel_tol=1e-5)

    candidates = [[i for i, hit in enumerate(detected) if matches(region, hit)] for region in expected]
    unique = (len(candidates) == len(detected) and all(len(v) == 1 for v in candidates)
              and len({v[0] for v in candidates}) == len(detected))
    return dict(consistent=unique, native_indices=candidates, native_count=len(detected))


class GuideCorrection(Strict):
    basis: Label
    lateral_mm: Distance
    vertical_mm: Distance
    probe_xy_mm: tuple[Coordinate, Coordinate] | None = None

    @model_validator(mode="after")
    def within_window(self):
        if self.probe_xy_mm is not None:
            x, y = self.probe_xy_mm
            if abs(x) > self.lateral_mm or abs(y) > self.vertical_mm:
                raise ValueError("probe outside correction window")
        return self


def _inside(shape, patch, point):
    """A connected patch is internal if one point is IN and it misses ALL shells."""
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.TopAbs import TopAbs_IN, TopAbs_SHELL
    from OCP.gp import gp_Pnt
    from ..jaw_fit import _each

    if BRepClass3d_SolidClassifier(shape, gp_Pnt(*point), 1e-7).State() != TopAbs_IN:
        return None
    distances = []
    for shell in _each(shape, TopAbs_SHELL):
        query = BRepExtrema_DistShapeShape(patch, shell)
        if not query.IsDone() or not query.NbSolution():
            return None
        gap = query.Value()
        if not math.isfinite(gap) or gap <= _EPS:
            return None
        distances.append(gap)
    return min(distances, default=None)


def _witness(block, rail, start, stop, q, side, x, y, z):
    """Intersect a block segment and a rail rectangle throughout one half-window.

    For dx opposite the sign of x relative to the rail centre, x-dx
    sweeps a segment into that flank of the block. The translated material
    point (x,y+dy,z+dz) stays inside the rail for all dy and dz.
    """
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace
    from OCP.gp import gp_Ax3, gp_Dir, gp_Pln, gp_Pnt

    segment = [[x, y, z], [x+side*q.lateral_mm, y, z]]
    edge = BRepBuilderAPI_MakeEdge(*(gp_Pnt(*p) for p in segment)).Edge()
    db = _inside(block, edge, segment[0])
    if db is None:
        return None
    frame = gp_Ax3(gp_Pnt(x, y, z), gp_Dir(1, 0, 0), gp_Dir(0, 1, 0))
    a, b = sorted([start, stop])
    face = BRepBuilderAPI_MakeFace(gp_Pln(frame), -q.vertical_mm, q.vertical_mm, a, b).Face()
    dr = _inside(rail, face, [x, y, z+(a+b)/2])
    if dr is None:
        return None
    return dict(dx_mm=sorted([0., -side*q.lateral_mm]), block_segment_mm=segment,
                rail_x_mm=x, rail_y_mm=[y-q.vertical_mm, y+q.vertical_mm], rail_z_mm=[z+a, z+b],
                block_shell_distance_mm=db, rail_shell_distance_mm=dr)


def correction_window(block, rail, start, stop, q):
    """Rays only seed candidates. No inference of clearance from missing evidence."""
    from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from OCP.gp import gp_Dir, gp_Lin, gp_Pnt

    lo, hi = _bounds(block)
    a, b = _bounds(rail)
    y0, y1 = max(lo[1], a[1]), min(hi[1], b[1])
    z = (lo[2]+hi[2])/2
    center = (a[0]+b[0])/2
    bounds = [min(lo[0], a[0])-1, max(hi[0], b[0])+1]
    if min(q.lateral_mm, q.vertical_mm, abs(stop-start)) <= _EPS:
        raise ValueError("correction window or travel below numerical resolution")
    queries = []
    for shape in (block, rail):
        query = IntCurvesFace_ShapeIntersector()
        query.Load(shape, 1e-7)
        queries.append(query)

    def hits(query, y, level):
        line = gp_Lin(gp_Pnt(0, y, level), gp_Dir(1, 0, 0))
        query.Perform(line, *bounds)
        if not query.IsDone():
            raise ValueError("guide wall intersection unresolved")
        return [query.WParameter(i+1) for i in range(query.NbPnt())]

    proofs, rows = {}, []
    if y1-y0 > _EPS:
        for i in (2, 11, 4, 8, 6, 13, 1, 3, 5, 7, 9, 10, 12, 14, 15):
            y = y0+(y1-y0)*i/16
            bx = hits(queries[0], y, z)
            rx = hits(queries[1], y, z+(start+stop)/2)
            for side, name in ((-1, "left"), (1, "right")):
                inner = [side*(v-center) for v in bx if side*(v-center) > _EPS]
                outer = [side*(v-center) for v in rx if side*(v-center) > _EPS]
                if not inner or not outer:
                    continue
                first, last = min(inner), max(outer)
                rows.append(dict(side=name, y_mm=y, block_x_mm=center+side*first,
                                 rail_x_mm=center+side*last, projected_difference_mm=last-first))
                if name in proofs or last-first <= 2*_EPS:
                    continue
                proof = _witness(block, rail, start, stop, q, side, center+side*(first+last)/2, y, z)
                if proof:
                    proofs[name] = proof
            if len(proofs) == 2:
                break
    return dict(request=q.model_dump(mode="json"), block_z_mm=z, rail_z_mm=z+(start+stop)/2,
                samples=rows, witnesses=proofs, entire_window_penetrates=len(proofs) == 2,
                status="registration_excluded" if len(proofs) == 2 else "inconclusive",
                rigid_translation_only=True, physical_fit_verified=False, motion_authorized=False,
                production_release=False)
