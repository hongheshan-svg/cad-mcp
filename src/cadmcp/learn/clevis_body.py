"""Nominal clevis in a mounting-face frame. Ears extend along +Z, axle along X."""
import hashlib
import math

from ..stepped_joint import _numbers, _rigid_matrix
from .channel_export import _finish, _solid
from .slot_bridge import _box
from .step_access import _cylinder
from .step_change import _cut_shape, _difference
from .step_leaf import _measure
from .step_pair import _bounds, _mounted, _volume, _write_step


def _chamfer(shape, size, points):
    if not size:
        return shape
    return _finish(shape, dict(type="chamfer", size=size, edge_points=points))


def make_clevis(*, length_mm, width_mm, base_mm, corner_mm, web_mm, ear_width_mm,
                ear_thickness_mm, gap_mm, height_mm, tip_chamfer_mm, axle_z_mm,
                axle_bore_mm, pitch_mm, clearance_bore_mm, head_bore_mm, recess_mm):
    """Build one solid, leaving web_mm below a slot through the *full* Y width."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    _numbers([length_mm, width_mm, base_mm, corner_mm, web_mm, ear_width_mm,
              ear_thickness_mm, gap_mm, height_mm, tip_chamfer_mm, axle_z_mm,
              axle_bore_mm, pitch_mm, clearance_bore_mm, head_bore_mm, recess_mm], 16)
    x, y = length_mm/2, width_mm/2
    inside, half = gap_mm/2, ear_width_mm/2
    outside = inside+ear_thickness_mm
    rise = height_mm-base_mm
    center, radius, pin = pitch_mm/2, head_bore_mm/2, axle_bore_mm/2
    if (not 0 < web_mm < base_mm < height_mm or not 0 < half <= y
            or not 0 < inside < outside < x or not 0 <= corner_mm < min(x, y)
            or outside+half > x+y-corner_mm or not 0 <= tip_chamfer_mm < min(half, rise)):
        raise ValueError("invalid clevis base, slot or ear limits")
    if (not 0 < clearance_bore_mm < head_bore_mm or not 0 < recess_mm < base_mm
            or radius >= min(center-outside, x-center, y, (x+y-corner_mm-center)/math.sqrt(2))):
        raise ValueError("counterbore exceeds mounting land or enters an ear")
    if not 0 < pin < min(half, axle_z_mm-base_mm, height_mm-axle_z_mm,
                         (height_mm-axle_z_mm+half-tip_chamfer_mm)/math.sqrt(2)):
        raise ValueError("axle bore breaks the ear profile")

    base = _box(-x, x, -y, y, 0., base_mm)
    base = _chamfer(base, corner_mm, [(u, v, base_mm/2) for u in (-x, x) for v in (-y, y)])
    part = _solid(_cut_shape(base, _box(-inside, inside, -y-1, y+1, web_mm, base_mm+1)))
    for sign in (-1, 1):
        lo, hi = sorted((sign*inside, sign*outside))
        ear = _box(lo, hi, -half, half, base_mm, height_mm)
        ear = _chamfer(ear, tip_chamfer_mm, [((lo+hi)/2, v, height_mm) for v in (-half, half)])
        op = BRepAlgoAPI_Fuse(part, ear)
        if not op.IsDone():
            raise ValueError("cannot join ear to base")
        op.SimplifyResult()
        part = _solid(op.Shape())
        for diameter, start in ((clearance_bore_mm, -1.), (head_bore_mm, base_mm-recess_mm)):
            tool = _cylinder((sign*center, 0., 0.), (0., 0., 1.), diameter/2, start, base_mm+1)
            part = _solid(_cut_shape(part, tool))
    axle = _cylinder((0., 0., axle_z_mm), (1., 0., 0.), pin, -outside-1, outside+1)
    part = _solid(_cut_shape(part, axle))
    expected = ((length_mm*width_mm-2*corner_mm**2)*base_mm
                - gap_mm*width_mm*(base_mm-web_mm)
                + 2*ear_thickness_mm*(rise*ear_width_mm-tip_chamfer_mm**2-math.pi*pin**2)
                - math.pi/2*(clearance_bore_mm**2*(base_mm-recess_mm)+head_bore_mm**2*recess_mm))
    if not math.isclose(_volume(part), expected, rel_tol=1e-9, abs_tol=1e-6):
        raise ValueError("clevis cutting volume does not balance")
    return part


def _compare(source, source_to_local, expected):
    if not isinstance(source, bytes) or not 0 < len(source) <= 8 << 20:
        raise ValueError("expected up to 8 MiB of clevis STEP data")
    if not isinstance(source_to_local, (list, tuple)) or len(source_to_local) not in (3, 4):
        raise ValueError("expected a 3x4 or 4x4 rigid placement")
    matrix = list(source_to_local)
    if len(matrix) == 3:
        matrix.append([0., 0., 0., 1.])
    _rigid_matrix(matrix)
    solids = []
    _measure(1, source, _capture=solids, max_count=1)
    local = _mounted(solids[0], matrix[:3], copy=False)
    difference = _difference(local, expected)
    if not difference["same_solid"]:
        raise ValueError("clevis shape or placement differs from the registered STEP")
    return dict(passed=True, readback=True, sha256=hashlib.sha256(source).hexdigest(),
                volume_mm3=_volume(local), bounds_mm=_bounds(local), solid_count=1,
                source_to_local=matrix, same_solid=True, difference=difference,
                production_release=False)


def verify_clevis(source: bytes, *, source_to_local, **params):
    """Require full solid equality after a caller-registered rigid placement."""
    return _compare(source, source_to_local, make_clevis(**params))


def export_clevis(**params):
    """Return the local part STEP and a bidirectional comparison after reopening."""
    body = make_clevis(**params)
    raw = _write_step(body)
    identity = [[1., 0., 0., 0.], [0., 1., 0., 0.], [0., 0., 1., 0.]]
    return raw, _compare(raw, identity, body)
