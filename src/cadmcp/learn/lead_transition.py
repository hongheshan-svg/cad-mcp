"""Fixed-depth lateral correction of a tilted conical pin at a circular throat."""
import math

from ..stepped_joint import _numbers
from .channel_export import _solid
from .step_change import _cut_shape
from .step_pair import _common, _require_solid
from .translation import _gap


_EPS = 1e-6


def _extreme(r, tip, length, depth, offset, throat, sine, cosine):
    """Physical witness. The ring starts at Z=0 and the tip centre is at Z=depth."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    # Keep both seams in the adverse meridian so even near tangency is measurable.
    axis = gp_Ax2(gp_Pnt(offset, 0., depth), gp_Dir(sine, 0., -cosine), gp_Dir(cosine, 0., sine))
    cone = _require_solid(BRepPrimAPI_MakeCone(axis, tip, r, length).Shape())
    thickness = min(.25, length/4)
    outer = max(throat, offset+length*sine+r)+1.
    blank = BRepPrimAPI_MakeCylinder(outer, thickness).Shape()
    tool = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0., 0., -1.), gp_Dir(0., 0., 1.)),
                                   throat, thickness+2.).Shape()
    ring = _solid(_cut_shape(blank, tool))
    return dict(measured_gap_mm=_gap(cone, ring), overlap_mm3=_common(cone, ring),
                ring_thickness_mm=thickness, tip_center_mm=[offset, 0., depth],
                axis_to_shaft=[sine, 0., -cosine])


def verify_transition(*, shaft_radius_mm, tip_radius_mm, lead_mm, tilt_deg, depth_mm,
                      initial_offset_mm, final_offset_mm, throat_mm) -> dict:
    """Check straight lateral travel at fixed depth, for arbitrary endpoint azimuths.

    Offsets bound the tip-face centre. The usable throat radius must already
    account for hole registration errors. No credit for passive self-alignment.
    """
    args = [shaft_radius_mm, tip_radius_mm, lead_mm, tilt_deg, depth_mm,
            initial_offset_mm, final_offset_mm, throat_mm]
    _numbers(args, 8)
    r, tip = shaft_radius_mm, tip_radius_mm
    if (min(tip, r-tip, lead_mm, throat_mm) <= _EPS or not 0 <= tilt_deg < 90
            or min(depth_mm, initial_offset_mm, final_offset_mm) < 0):
        raise ValueError("expected a reducing cone, usable radius and nonnegative insertion bounds")

    angle = math.radians(tilt_deg)
    sn, cs = math.sin(angle), math.cos(angle)
    k = (r-tip)/lead_mm
    # The norm of any linear interpolation is bounded by the larger endpoint norm.
    offset = max(initial_offset_mm, final_offset_mm)
    issues = []
    result = dict(passed=False, continuous_clear=False, issues=issues, max_offset_mm=offset,
                  throat_mm=throat_mm, depth_mm=depth_mm, tilt_deg=tilt_deg,
                  envelope_radius_mm=None, clearance_mm=None, measured_gap_mm=None, overlap_mm3=None,
                  scope="fixed_depth_straight_lateral_translation_cone_only",
                  self_centering_verified=False, motion_authorized=False, production_release=False)
    # The full-radius shoulder must remain entirely outside the entrance plane.
    setback = lead_mm*cs-r*sn-depth_mm
    result["shoulder_setback_mm"] = setback
    if setback <= _EPS:
        issues.append("outside_conical_lead")
        return result

    # At axial station s from the tip, the furthest +Z point is
    # depth - s*cos + (tip+k*s)*sin. Thus all material inside has s <= station.
    # For any radial direction n the unit vector cos*n + sin*Z is perpendicular
    # to or points away from the shaft axis. Its projection on a cone point,
    # relative to the tip centre, is at most tip+k*s. At Z >= 0 this gives
    # radial reach <= (tip+k*station + depth*sin)/cos, attained at the rim.
    station = (depth_mm+tip*sn)/(cs-k*sn)
    radius = station*sn+(tip+k*station)*cs
    margin = throat_mm-offset-radius
    result.update(lead_station_mm=station, cone_radius_at_plane_mm=radius,
                  envelope_radius_mm=offset+radius, clearance_mm=margin)
    if margin <= _EPS:
        issues.append("insufficient_radial_clearance")

    # The nearest 3D distance can be smaller than the radial margin at Z=0.
    # Project the rim onto the adverse generator, clipping at the shoulder.
    dr, dz = sn+k*cs, cs-k*sn
    ds = min(lead_mm-station, max(0., margin)*dr/(dr*dr+dz*dz))
    expected = math.hypot(max(0., margin)-ds*dr, ds*dz)
    result["extreme_gap_mm"] = expected
    try:
        witness = _extreme(r, tip, lead_mm, depth_mm, offset, throat_mm, sn, cs)
    except (ValueError, RuntimeError, ArithmeticError):
        issues.append("indeterminate_throat_geometry")
        return result
    result.update(witness)
    gap = result["measured_gap_mm"]
    if not math.isclose(gap, expected, abs_tol=2*_EPS, rel_tol=1e-7):
        issues.append("inconsistent_throat_measurement")
    if result["overlap_mm3"] > 0:
        issues.append("throat_interference")
    elif min(expected, gap) <= _EPS:
        issues.append("insufficient_surface_clearance")
    result.update(passed=not issues, continuous_clear=not issues)
    return result
