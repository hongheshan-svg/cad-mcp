"""Optional Open CASCADE check for a pair of two-rim STEP faces. No CAD session required."""
from __future__ import annotations

import io
import math
import threading

from .step_face_fit import compare_faces, measure_face


def _cross(a, b):
    return [a[i-2]*b[i-1] - a[i-1]*b[i-2] for i in range(3)]


def _basis(face, order, sense):
    span = [order * int(axis == face["axis"]) for axis in "xyz"]
    normal = [sense*x for x in face["outward"]]
    return span, normal, _cross(span, normal)


def placement(receiver, insert, sign):
    """Pair the first receiver rim with the chosen insert rim, facing the planes together."""
    if sign not in (-1, 1):
        raise ValueError("expected a rim order of -1 or 1")
    src = _basis(insert, 1, 1)
    dst = _basis(receiver, sign, -1)
    a = receiver["centers_mm"][0]
    b = insert["centers_mm"][0 if sign == 1 else 1]
    matrix = []
    for i in range(3):
        row = [sum(dst[k][i]*src[k][j] for k in range(3)) for j in range(3)]
        matrix.append(row + [a[i] - sum(x*y for x, y in zip(row, b, strict=True))])
    return matrix


def _require_solid(solid):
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


_writer_lock = threading.Lock()


def _write_step(shape):
    """Keep OCCT transfer statistics out of the MCP and CLI JSON stream."""
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message, Message_Gravity, Message_PrinterOStream
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    with _writer_lock:
        # OCCT's default messenger is process-wide. Preserve warnings,
        # stricter existing levels and non-stream diagnostic collectors.
        changed = []
        try:
            for printer in Message.DefaultMessenger_s().Printers():
                level = printer.GetTraceLevel()
                if isinstance(printer, Message_PrinterOStream) and level in (
                        Message_Gravity.Message_Trace, Message_Gravity.Message_Info):
                    changed.append((printer, level))
                    printer.SetTraceLevel(Message_Gravity.Message_Warning)
            writer, stream = STEPControl_Writer(), io.BytesIO()
            if (writer.Transfer(shape, STEPControl_AsIs) != IFSelect_RetDone
                    or writer.WriteStream(stream) != IFSelect_RetDone):
                raise ValueError("could not write STEP")
            return stream.getvalue()
        finally:
            for printer, level in changed:
                printer.SetTraceLevel(level)


def _read(data):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader

    reader = STEPControl_Reader()
    if reader.ReadStream("part.step", io.BytesIO(data)) != IFSelect_RetDone or reader.TransferRoots() != 1:
        raise ValueError("STEP transfer failed")
    return _require_solid(reader.OneShape())


def _volume(shape):
    return _volume_properties(shape).Mass()


def _volume_properties(shape):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props, True)
    v = props.Mass()
    if not math.isfinite(v) or v < 0:
        raise ValueError("invalid solid volume")
    return props


def _volume_center(shape):
    props = _volume_properties(shape)
    center = list(props.CentreOfMass().Coord())
    if not props.Mass() > 0 or not all(map(math.isfinite, center)):
        raise ValueError("expected a positive volume and finite centroid")
    return props.Mass(), center


class ConflictingZero(ValueError):
    """A volume cannot be trusted when a point lies strictly inside both inputs."""

    def __init__(self, witness):
        self.witness = witness
        super().__init__(f"zero STEP intersection conflicts with shared interior at {witness['point_mm']} mm")


def _boolean_overlap(a, b):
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
        volume = _volume(solids.Current())
        if volume <= 0:
            raise ValueError("degenerate intersection solid")
        volumes.append(volume)
        solids.Next()
    return sum(volumes), op.Shape()


def _overlap(a, b):
    volume, intersection = _boolean_overlap(a, b)
    if not volume:
        _check_empty_intersection(a, b)
    return volume, intersection


def _check_empty_intersection(a, b):
    """A zero may be a kernel failure even on valid solids. Check overlapping boxes only."""
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    margin = .001

    def solids(shape):
        it = TopExp_Explorer(shape, TopAbs_SOLID)
        while it.More():
            obj = it.Current()
            yield obj, _bounds(obj)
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
    bodies = [_require_solid(shape) for shape in (a, b)]
    bounds = [_bounds(shape) for shape in bodies]
    axes = [(max(box[0][i] for box in bounds), min(box[1][i] for box in bounds)) for i in range(3)]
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


def _common(a, b):
    return _overlap(a, b)[0]


def _bounds(shape):
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    return box.CornerMin().Coord(), box.CornerMax().Coord()


def _mounted(part, matrix, *, copy=True):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Trsf

    tr = gp_Trsf()
    tr.SetValues(*(v for row in matrix for v in row))
    return BRepBuilderAPI_Transform(part, tr, copy).Shape()


def _travel_box(mounted, withdrawal):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    low, high = _bounds(mounted)
    # With fixed orientation every intermediate position is inside the
    # combined bounds of the two endpoint boxes.
    start = [a + min(0., d) for a, d in zip(low, withdrawal, strict=True)]
    end = [b + max(0., d) for b, d in zip(high, withdrawal, strict=True)]
    return BRepPrimAPI_MakeBox(gp_Pnt(*start), gp_Pnt(*end)).Shape(), start, end


def _check_pose(base, part, matrix, normal, travel):
    mounted = _mounted(part, matrix)
    overlap = _common(base, mounted)
    envelope, start, end = _travel_box(mounted, [travel*d for d in normal])
    box_overlap = _common(base, envelope)
    status = "seated_interference" if overlap else "review" if box_overlap else "no_volume_overlap_detected"
    return dict(insert_to_receiver_mm=matrix, seated_common_mm3=overlap,
                travel_box_mm=[start, end], travel_box_common_mm3=box_overlap, path_status=status)


def check_pair(receiver_data, receiver_face, insert_data, insert_face, travel):
    if type(travel) not in (int, float) or not math.isfinite(travel) or travel <= 0:
        raise ValueError("expected a positive finite straight approach distance in mm")
    receiver = measure_face(receiver_data, receiver_face)
    insert = measure_face(insert_data, insert_face)
    report = compare_faces(receiver, insert)
    import OCP

    base, part = _read(receiver_data), _read(insert_data)
    volumes = [_volume(base), _volume(part)]
    if min(volumes) <= 0:
        raise ValueError("expected nonempty solids")
    for case in report["cases"]:
        matrix = placement(receiver, insert, case["sign"])
        case.update(_check_pose(base, part, matrix, receiver["outward"], travel))
    report.update(scope="two_nominal_solids_straight_approach", ocp_version=OCP.__version__,
                  volumes_mm3=volumes, approach_mm=travel)
    return report
