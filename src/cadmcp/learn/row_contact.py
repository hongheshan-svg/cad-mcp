"""Nominal planar support of a single row. Never grants load capacity."""
import hashlib

from ..ir.assembly_resolve import invert_rigid, matmul
from ..joint_loads import _cross
from ..stepped_joint import _dot
from .step_pair import _mounted, _read
from ..geom.brep import (  # noqa: F401  (旧位置继续导出)
    row_faces as _faces,
    row_patch as _patch,
)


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
