"""内核形体的公共几何函数：体积、交叠、包围盒、整圆孔壁、接触面片。

原先散在 learn/step_pair、traverse_trial、jaw_contact、learn/row_contact 等个案模块里，
迁到这里供长期保留的代码引用。入参是已载入内核的形体，OCP 在函数内延迟导入。
"""
from __future__ import annotations

import math

#: 长度比较容差，mm
EPS = 1e-5


def require_solid(solid):
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SHELL, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    if solid.IsNull():
        raise ValueError("empty imported STEP shape")
    if solid.ShapeType() != TopAbs_SOLID:
        def count(explorer):
            total = 0
            while explorer.More():
                total += 1
                explorer.Next()
            return total

        solids = count(TopExp_Explorer(solid, TopAbs_SOLID))
        shells = count(TopExp_Explorer(solid, TopAbs_SHELL, TopAbs_SOLID))
        raise ValueError(f"expected one solid, got {solid.ShapeType().name} "
                         f"(solids={solids}, shells outside solids={shells})")
    if not BRepCheck_Analyzer(solid).IsValid():
        raise ValueError("invalid imported STEP solid topology")
    return solid


def volume(shape):
    return volume_properties(shape).Mass()


def volume_properties(shape):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props, True)
    v = props.Mass()
    if not math.isfinite(v) or v < 0:
        raise ValueError("invalid solid volume")
    return props


def volume_center(shape):
    props = volume_properties(shape)
    center = list(props.CentreOfMass().Coord())
    if not props.Mass() > 0 or not all(map(math.isfinite, center)):
        raise ValueError("expected a positive volume and finite centroid")
    return props.Mass(), center


class ConflictingZero(ValueError):
    """A volume cannot be trusted when a point lies strictly inside both inputs."""

    def __init__(self, witness):
        self.witness = witness
        super().__init__(f"zero STEP intersection conflicts with shared interior at {witness['point_mm']} mm")


def boolean_overlap(a, b):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    op = BRepAlgoAPI_Common(a, b)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("invalid solid intersection")
    solids = TopExp_Explorer(op.Shape(), TopAbs_SOLID)
    volumes = []
    while solids.More():
        value = volume(solids.Current())
        if value <= 0:
            raise ValueError("degenerate intersection solid")
        volumes.append(value)
        solids.Next()
    return sum(volumes), op.Shape()


def overlap(a, b):
    value, intersection = boolean_overlap(a, b)
    if not value:
        check_empty_intersection(a, b)
    return value, intersection


def check_empty_intersection(a, b):
    """A zero may be a kernel failure even on valid solids. Check overlapping boxes only."""
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    margin = .001

    def solids(shape):
        it = TopExp_Explorer(shape, TopAbs_SOLID)
        while it.More():
            obj = it.Current()
            yield obj, bounds(obj)
            it.Next()

    right = list(solids(b))
    for left, (lo, hi) in solids(a):
        for other, (lower, upper) in right:
            if any(min(hi[i], upper[i])-max(lo[i], lower[i]) <= 2*margin for i in range(3)):
                continue
            witness = shared_interior(left, other, margin_mm=margin)
            if witness["status"] == "shared_interior":
                raise ConflictingZero(witness)


def shared_interior(a, b, *, margin_mm):
    """Seek a point strictly inside two mounted mm solids. No witness never means clear."""
    from itertools import product

    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.TopAbs import TopAbs_IN, TopAbs_SHELL
    from OCP.TopExp import TopExp_Explorer
    from OCP.gp import gp_Pnt

    if type(margin_mm) not in (float, int) or not math.isfinite(margin_mm) or margin_mm <= 1e-7:
        raise ValueError("positive margin above classifier tolerance required")
    bodies = [require_solid(shape) for shape in (a, b)]
    boxes = [bounds(shape) for shape in bodies]
    axes = [(max(box[0][i] for box in boxes), min(box[1][i] for box in boxes)) for i in range(3)]
    classifiers = [BRepClass3d_SolidClassifier(body) for body in bodies]
    fractions = (.5, .25, .75, .375, .625, .125, .875)
    samples = [[lo+(hi-lo)*f for f in fractions] if hi-lo > 2*margin_mm else [] for lo, hi in axes]
    for coords in product(*samples):
        point = gp_Pnt(*coords)
        for classifier in classifiers:
            classifier.Perform(point, 1e-7)
            if classifier.State() != TopAbs_IN:
                break
        else:
            vertex = BRepBuilderAPI_MakeVertex(point).Vertex()
            distances = []
            for body in bodies:
                shells = TopExp_Explorer(body, TopAbs_SHELL)
                values = []
                while shells.More():
                    check = BRepExtrema_DistShapeShape(vertex, shells.Current())
                    if not check.IsDone() or not math.isfinite(check.Value()):
                        raise ValueError("failed to measure interior point to shell")
                    values.append(check.Value())
                    shells.Next()
                distances.append(min(values))
            if min(distances) > margin_mm:
                return dict(status="shared_interior", point_mm=list(coords), distances_mm=distances,
                            volume_mm3=None, production_release=False)
    return dict(status="inconclusive", point_mm=None, volume_mm3=None, production_release=False)


def common(a, b):
    return overlap(a, b)[0]


def bounds(shape):
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    return box.CornerMin().Coord(), box.CornerMax().Coord()


def mounted(part, matrix, *, copy=True):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Trsf

    tr = gp_Trsf()
    tr.SetValues(*(v for row in matrix for v in row))
    return BRepBuilderAPI_Transform(part, tr, copy).Shape()


def each(shape, kind):
    from OCP.TopExp import TopExp_Explorer

    it = TopExp_Explorer(shape, kind)
    while it.More():
        yield it.Current()
        it.Next()


def face_area(face):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(face, props)
    area = props.Mass()
    if not math.isfinite(area) or area <= 0:
        raise ValueError("invalid product support face area")
    return area


def full_walls(shape, axis, *, inner=True):
    """Full circular walls only. Group the two half faces often exported by SW."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    groups = {}
    for obj in each(shape, TopAbs_FACE):
        face = TopoDS.Face(obj)
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Cylinder:
            continue
        cyl = surface.Cylinder()
        if (face.Orientation() == TopAbs_REVERSED) != (inner == cyl.Direct()):
            continue
        if abs(cyl.Axis().Direction().Coord()[axis]) < 1-1e-12:
            continue
        center = [v for i, v in enumerate(cyl.Location().Coord()) if i != axis]
        key = tuple(round(v, 6) for v in (*center, 2*cyl.Radius(), *(p[axis] for p in bounds(face))))
        groups[key] = groups.get(key, 0.) + face_area(face)
    return [k for k, area in groups.items() if k[4] > k[3]+EPS and
            math.isclose(area, math.pi*k[2]*(k[4]-k[3]), rel_tol=1e-6, abs_tol=1e-6)]


def difference(a, b):
    shared = common(a, b)
    va, vb = volume(a), volume(b)
    if min(va, vb) <= 0:
        raise ValueError("empty contact witness")
    return max(abs(va-shared), abs(vb-shared))


def contact_patch(faces, pads):
    """Sum areas and first moments over all coplanar islands on one side."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    pieces = []
    for face in faces:
        for pad in pads:
            op = BRepAlgoAPI_Common(face, pad)
            if not op.IsDone() or op.Shape().IsNull():
                raise ValueError("cannot measure contact patch")
            props = GProp_GProps()
            BRepGProp.SurfaceProperties_s(op.Shape(), props)
            area = props.Mass()
            if not math.isfinite(area) or area < 0:
                raise ValueError("invalid contact patch")
            if area:
                pieces.append((area, props.CentreOfMass().Coord(), bounds(op.Shape())))
    area = sum(a for a, _, _ in pieces)
    if not area:
        return dict(area_mm2=0.)
    center = [sum(a*c[i] for a, c, _ in pieces)/area for i in range(3)]
    radius = max(math.hypot(max(abs(p[0]-center[0]) for p in ends),
                            max(abs(p[2]-center[2]) for p in ends)) for _, _, ends in pieces)
    return dict(area_mm2=area, center_mm=center, outer_radius_mm=radius,
                x_range_mm=[min(lo[0] for _, _, (lo, hi) in pieces),
                            max(hi[0] for _, _, (lo, hi) in pieces)])


def row_faces(solid, sign):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    explorer = TopExp_Explorer(solid, TopAbs_FACE)
    count = 0
    while explorer.More():
        count += 1
        if count > 2000:
            raise ValueError("part exceeds planar contact face budget")
        face = (getattr(TopoDS, "Face_s", None) or TopoDS.Face)(explorer.Current())
        explorer.Next()
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        normal = surface.Plane().Axis().Direction().Coord()
        direction = -sign if face.Orientation() == TopAbs_REVERSED else sign
        if math.dist(normal, (0, 0, direction)) <= 1e-9 and max(abs(pt[2]) for pt in bounds(face)) <= 1e-7:
            yield face


def row_patch(tap, plate, *, pieces=None, allow_empty=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    top, bottom = list(row_faces(tap, 1)), list(row_faces(plate, -1))
    if len(top)*len(bottom) > 128:
        raise ValueError("too many contact face pairs")
    if overlap(tap, plate)[0] > 0:
        raise ValueError("mounted solids intersect")
    areas, limits = [], []
    for a in top:
        for b in bottom:
            op = BRepAlgoAPI_Common(a, b)
            if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
                raise ValueError("invalid planar intersection")
            props = GProp_GProps()
            BRepGProp.SurfaceProperties_s(op.Shape(), props)
            area = props.Mass()
            if not math.isfinite(area) or area < 0:
                raise ValueError("invalid contact area")
            if area > 0:
                if pieces is not None:
                    pieces.append(op.Shape())
                areas.append(area)
                limits.extend(pt[0] for pt in bounds(op.Shape()))
    if not areas or math.fsum(areas) <= 1e-8:
        if allow_empty:
            return 0., None
        raise ValueError("no measurable opposing patches at row plane")
    return math.fsum(areas), (min(limits), max(limits))
