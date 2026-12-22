"""Nominal planar support of a single row. Never grants load capacity."""
import hashlib
import math

from ..ir.assembly_resolve import invert_rigid, matmul
from ..joint_loads import _cross
from ..stepped_joint import _dot
from .step_pair import _bounds, _mounted, _overlap, _read


def _faces(solid, sign):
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
        if math.dist(normal, (0, 0, direction)) <= 1e-9 and max(abs(pt[2]) for pt in _bounds(face)) <= 1e-7:
            yield face


def _patch(tap, plate, *, pieces=None, allow_empty=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    top, bottom = list(_faces(tap, 1)), list(_faces(plate, -1))
    if len(top)*len(bottom) > 128:
        raise ValueError("too many contact face pairs")
    if _overlap(tap, plate)[0] > 0:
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
                limits.extend(pt[0] for pt in _bounds(op.Shape()))
    if not areas or math.fsum(areas) <= 1e-8:
        if allow_empty:
            return 0., None
        raise ValueError("no measurable opposing patches at row plane")
    return math.fsum(areas), (min(limits), max(limits))


def _bound(case, row, limits):
    # The plate receives +Z compression. Its moment along Y is -x*C.
    # Nonnegative pressure places the resultant within the support interval.
    moment = _dot(case["unresolved_moment_Nmm"], row)
    result = dict(case=case["case"], row_moment_Nmm=moment)
    if not case["additional_support_required"]:
        return dict(result, status="no_resolved_demand")
    arm = limits[1] if moment > 0 else -limits[0]
    if arm <= 1e-7:
        return dict(result, status="no_opposing_arm")
    return dict(result, status="necessary_only", extreme_arm_mm=arm,
                compression_lower_bound_N=abs(moment)/arm)


def row_contact(response, pair, tap_step, plate_step):
    """Both STEP solids are in part coordinates, with assembly poses in mm."""
    row, normal, center = (response[k] for k in ("row_axis", "outward", "center_mm"))
    transverse = _cross(row, normal)
    frame = [[transverse[i], row[i], normal[i], center[i]] for i in range(3)]
    local = invert_rigid([*frame, [0., 0., 0., 1.]])
    tap = _mounted(_read(tap_step), matmul(local, pair.mate.pose)[:3])
    plate = _mounted(_read(plate_step), matmul(local, pair.base.pose)[:3])
    area, limits = _patch(tap, plate)
    return dict(status="nominal_only", transverse_axis=transverse, area_mm2=area,
                transverse_limits_mm=limits, preload_screened=False, production_release=False,
                step_sha256=dict(tap=hashlib.sha256(tap_step).hexdigest(),
                                 plate=hashlib.sha256(plate_step).hexdigest()),
                cases=[_bound(case, row, limits) for case in response["cases"]])
