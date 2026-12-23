"""Optional Open CASCADE check for a pair of two-rim STEP faces. No CAD session required."""
from __future__ import annotations

import io
import math
import threading

from .step_face_fit import compare_faces, measure_face
from ..geom.brep import (  # noqa: F401  (旧位置继续导出)
    ConflictingZero,
    boolean_overlap as _boolean_overlap,
    bounds as _bounds,
    common as _common,
    mounted as _mounted,
    overlap as _overlap,
    require_solid as _require_solid,
    shared_interior,
    volume as _volume,
    volume_center as _volume_center,
)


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
