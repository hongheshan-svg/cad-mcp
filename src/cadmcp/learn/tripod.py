"""Geometric three-pad screening on aligned product variants. No welding or force model."""
import hashlib
import itertools
import math
from typing import Annotated

from pydantic import Field

from ..drawing_delivery import Digest, Label
from ..ir.common import Strict
from .step_pair import _bounds, _mounted, _read
from .step_shoulders import _LIMIT, _millimetre_binding, _parse

Distance = Annotated[float, Field(strict=True, gt=0, le=10000, allow_inf_nan=False)]
Coordinate = Annotated[float, Field(strict=True, ge=-1e6, le=1e6, allow_inf_nan=False)]


class GridLimit(ValueError):
    """Search would exceed the bounded grid."""


class SupportVariant(Strict):
    file: Label
    sha256: Digest
    # SW component Transform2.ArrayData. Translation in metres.
    transform: list[Coordinate] = Field(min_length=16, max_length=16)


class TripodGrid(Strict):
    origin_xy_mm: tuple[Coordinate, Coordinate]
    pad_diameter_mm: Distance
    edge_allowance_mm: Distance
    minimum_depth_mm: Distance
    minimum_margin_mm: Distance
    pitch_mm: Distance
    x_pitch_mm: Distance | None = Field(None, description="横向独立步距，默认沿用 pitch_mm")


class TripodStudy(TripodGrid):
    variants: list[SupportVariant] = Field(min_length=1, max_length=8)


def _matrix(t):
    axes = [t[i:i+3] for i in (0, 3, 6)]
    cross = [axes[0][i-2]*axes[1][i-1]-axes[0][i-1]*axes[1][i-2] for i in range(3)]
    if (abs(t[12]-1) > 1e-9 or any(abs(math.hypot(*axis)-1) > 1e-9 for axis in axes)
            or math.dist(cross, axes[2]) > 1e-9 or abs(sum(x*y for x, y in zip(*axes[:2]))) > 1e-9):
        raise ValueError("expected a proper unit-scale rigid SW transform")
    return [[t[j*3+i] for j in range(3)]+[1000*t[9+i]] for i in range(3)]


def _top(body):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_EDGE
    from OCP.TopoDS import TopoDS
    from .step_wall_distance import _items, _compound

    top = _bounds(body)[1][2]
    faces = []
    for face in _items(body, TopAbs_FACE, TopoDS.Face):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        if abs(plane.Location().Z()-top) > 1e-5 or abs(plane.Axis().Direction().Z()) < 1-1e-12:
            continue
        lo, hi = _bounds(face)
        if hi[2]-lo[2] <= 1e-6:
            edges = list(_items(face, TopAbs_EDGE, TopoDS.Edge))
            if edges:
                faces.append((face, _compound(edges), plane.Location().Z()))
    if not faces:
        raise ValueError("no planar support face on the positive Z extreme")
    return faces, _centroid(body), faces[0][2]


def _centroid(body):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(body, props, True)
    center = list(props.CentreOfMass().Coord())
    if not props.Mass() > 0 or not all(map(math.isfinite, center)):
        raise ValueError("invalid geometric centroid")
    return center


def _radius(faces, x, y):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.gp import gp_Pnt

    for face, edges, z in faces:
        point = BRepBuilderAPI_MakeVertex(gp_Pnt(x, y, z)).Vertex()
        distance = BRepExtrema_DistShapeShape(point, face)
        if distance.IsDone() and distance.Value() < 1e-7:
            rim = BRepExtrema_DistShapeShape(point, edges)
            if rim.IsDone() and math.isfinite(rim.Value()):
                return rim.Value()
    return 0.


def _backed(body, x, y, z, radius, depth):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from .step_pair import _common

    axis = gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, -1))
    core = BRepPrimAPI_MakeCylinder(axis, radius, depth).Shape()
    return math.isclose(_common(body, core), math.pi*radius**2*depth, rel_tol=1e-7, abs_tol=0)


def screen_tripod(bodies, request, *, shift_mm=0., yaw_deg=0., accept=None, extra_centers=()):
    """Search mirrored isosceles layouts with independent base and apex offsets."""
    if not bodies or len(bodies) != len(request.variants):
        raise ValueError("one aligned body per variant required")
    groups, centers, levels = zip(*map(_top, bodies))
    centers = (*centers, *extra_centers)
    if max(levels)-min(levels) > 1e-5:
        raise ValueError("variants have different support heights")
    x0, y0 = request.origin_xy_mm
    pitch = request.pitch_mm
    x_pitch = request.x_pitch_mm or pitch
    radius = request.pad_diameter_mm/2 + request.edge_allowance_mm
    if min(request.minimum_depth_mm, x_pitch, pitch, radius) < 1e-3:
        raise ValueError("trial dimensions too small")
    boxes = [_bounds(body) for body in bodies]
    nx = math.floor(min(min(x0-lo[0], hi[0]-x0) for lo, hi in boxes)/x_pitch)
    ny = math.floor(min(min(y0-lo[1], hi[1]-y0) for lo, hi in boxes)/pitch)
    if nx < 0 or ny < 0:
        raise ValueError("grid origin outside product bounds")
    if nx > 80 or ny > 40 or nx*ny > 1500:
        raise GridLimit("increase grid pitch for this envelope")
    cache = {}
    if not (0 <= shift_mm <= 10000 and 0 <= yaw_deg <= 180):
        raise ValueError("invalid planar pose bounds")

    def sweep(x, y):
        return shift_mm + 2*math.hypot(x, y)*math.sin(math.radians(yaw_deg)/2)

    def room(x, y):
        if (x, y) not in cache:
            cache[x, y] = min(_radius(faces, x+x0, y+y0) for faces in groups) - sweep(x, y)
        return cache[x, y]

    candidates = []
    for sign in (1, -1):
        tops = [i*pitch for i in range(1, ny+1) if room(0, sign*i*pitch) >= radius]
        for ix, iy in itertools.product(range(1, nx+1), range(1, ny+1)):
            a, b = ix*x_pitch, iy*pitch
            if a < radius or not tops or min(room(-a, -sign*b), room(a, -sign*b)) < radius:
                continue
            for c in tops:
                if math.hypot(a, b+c) < 2*radius:
                    continue
                # Signed inward distances to all three triangle edges.
                margin = min(
                    min(b + sign*(y-y0), (a*(c-sign*(y-y0)) - (b+c)*abs(x-x0)) / math.hypot(a, b+c))
                    - sweep(x-x0, y-y0)
                    for x, y, _ in centers
                )
                if margin >= request.minimum_margin_mm:
                    candidates.append((margin, a*(b+c), a, b, c, sign))
    result = dict(status="hold", production_release=False, native_verified=False,
                  geometric_centers_mm=centers, plane_z_mm=levels, grid_points_checked=len(cache),
                  triangle_candidates=len(candidates), radius_with_allowance_mm=radius,
                  load_verified=False, configurations_verified=False)
    tested = {}
    candidates.sort(reverse=True)
    for margin, area, a, b, c, sign in candidates:
        pads = [(-a, -sign*b), (a, -sign*b), (0., sign*c)]
        if accept is not None and not accept([[x, -y] for x, y in pads]):
            continue
        for x, y in pads:
            if (x, y) not in tested:
                if len(tested) >= 48:
                    return dict(result, reason="depth_check_budget")
                tested[x, y] = all(_backed(body, x+x0, y+y0, z, radius+sweep(x, y), request.minimum_depth_mm)
                                   for body, z in zip(bodies, levels, strict=True))
            if not tested[x, y]:
                break
        else:
            if shift_mm or yaw_deg:
                result["pad_sweep_mm"] = [sweep(x, y) for x, y in pads]
            return dict(result, reason="geometric_candidate", margin_mm=margin, triangle_area_mm2=area,
                        support_xy_mm=[[x0+x, y0+y] for x, y in pads], plate_xy_mm=[[x, -y] for x, y in pads],
                        edge_residual_mm=[room(x, y)-radius for x, y in pads], depth_checks=len(tested))
    return dict(result, reason="no_valid_grid_layout")


def load_variants(paths, request):
    return load_registered_parts(paths, request.variants)


def load_registered_parts(paths, parts):
    bodies, bindings = [], []
    matrices = [_matrix(v.transform) for v in parts]
    for path, variant, matrix in zip(paths, parts, matrices, strict=True):
        with path.open("rb") as stream:
            data = stream.read(_LIMIT+1)
        if len(data) > _LIMIT or hashlib.sha256(data).hexdigest() != variant.sha256:
            raise ValueError("oversized or changed STEP source")
        rows, solids = _parse(data)
        if len(solids) != 1:
            raise ValueError("expected one STEP solid per variant")
        reps = [(k, refs[-1]) for k, (kind, refs, _) in rows.items()
                if kind == b"ADVANCED_BREP_SHAPE_REPRESENTATION" and solids[0] in refs[:-1]]
        bindings.append(_millimetre_binding(rows, reps))
        bodies.append(_mounted(_read(data), matrix))
    return bodies, bindings


def review_tripod(paths, request):
    bodies, bindings = load_variants(paths, request)
    return dict(**screen_tripod(bodies, request), unit_bindings=bindings, request=request.model_dump(mode="json"))
