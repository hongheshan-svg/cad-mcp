"""Local STEP material probes for direct counterbore seating, in assembly mm."""
import math

from .step_pair import _common


def probe_head_seat(plate, site, head_diameter_mm, thickness_mm=.05):
    """Compare the nominal bearing annulus and adjacent voids. No load inference."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    if (site.hole_type != "counterbore" or site.clearance_groove or site.drill_profile
            or not site.clearance_diameter_mm < head_diameter_mm < site.seat_diameter_mm
            or not 0 < thickness_mm < min(site.web_mm, site.seat_depth_mm)):
        raise ValueError("expected a direct seat with a positive bearing annulus and thin probe")
    n = site.inward
    pos = [x-y*site.web_mm for x, y in zip(site.entry_mm, n)]
    outer, inner = head_diameter_mm/2, site.clearance_diameter_mm/2
    expected = math.pi * (outer**2-inner**2) * thickness_mm
    if expected <= 1e-5 or not math.isfinite(expected) or abs(math.hypot(*n)-1) > 1e-7:
        raise ValueError("invalid direction or unresolved probe volume")

    def volume(z, radius, angle):
        axis = gp_Ax2(gp_Pnt(*[x+y*z for x, y in zip(pos, n)]), gp_Dir(*n))
        axis.Rotate(axis.Axis(), angle)
        return _common(plate, BRepPrimAPI_MakeCylinder(axis, radius, thickness_mm).Shape())

    samples = []
    for angle in (0., .73):
        core = volume(0, inner, angle)
        samples.append(dict(core_mm3=core, support_mm3=volume(0, outer, angle)-core,
                            above_mm3=volume(-thickness_mm, outer, angle)))
    tol = max(1e-7, expected*1e-6)
    matched = all(abs(row["support_mm3"]-expected) <= tol and row["core_mm3"] <= tol
                  and row["above_mm3"] <= tol for row in samples)
    return dict(plate=site.plate, seat_mm=pos, thickness_mm=thickness_mm, expected_mm3=expected,
                tolerance_mm3=tol, samples=samples, sample_match=matched, production_release=False)
