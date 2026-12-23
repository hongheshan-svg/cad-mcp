"""Geometric three-pad screening on aligned product variants. No welding or force model."""
import hashlib
import math
from typing import Annotated

from pydantic import Field

from ..drawing_delivery import Digest, Label
from ..ir.common import Strict
from .step_pair import _bounds, _mounted, _read
from .step_shoulders import _LIMIT, _millimetre_binding, _parse

Distance = Annotated[float, Field(strict=True, gt=0, le=10000, allow_inf_nan=False)]
Coordinate = Annotated[float, Field(strict=True, ge=-1e6, le=1e6, allow_inf_nan=False)]


class SupportVariant(Strict):
    file: Label
    sha256: Digest
    # SW component Transform2.ArrayData. Translation in metres.
    transform: list[Coordinate] = Field(min_length=16, max_length=16)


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
