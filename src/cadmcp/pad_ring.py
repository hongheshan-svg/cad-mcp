"""Full-turn screening of radial wear pads against a fixed crown point and obstacle boxes."""
import math
from typing import Annotated

from pydantic import Field

from .drawing_scope import spec_digest
from .ir import PartSpec
from .ir.bevel_mass import _bevel
from .ir.resolve import resolve_part
from .rotary_clearance import _Box, _Name, _Number, _Record

_Pos = Annotated[float, Field(gt=0, le=1e6)]
_EPS = 1e-8


class PadRing(_Record):
    basis: _Name
    part: PartSpec
    axis_xy_mm: list[_Number] = Field(min_length=2, max_length=2)
    mounting_z_mm: _Number
    outer_support_radius_mm: _Pos
    pitch_radius_mm: _Pos
    phases_deg: dict[_Name, Annotated[float, Field(ge=-360, le=360)]] = Field(min_length=1, max_length=128)
    crown_xyz_mm: list[_Number] = Field(min_length=3, max_length=3)
    stationary: dict[_Name, _Box] = Field(min_length=1, max_length=128)
    clearance_mm: _Pos


def _roots(a, b, limit):
    """Angles in [0, 2*pi) at which a*cos(t)+b*sin(t)=limit."""
    radius = math.hypot(a, b)
    if not radius or abs(limit) > radius:
        return []
    center = math.atan2(b, a)
    offset = math.acos(limit/radius)
    return [(center-delta) % math.tau for delta in (offset, -offset)]


def _windows(radius, rect, bores):
    # Inverse trajectory of the stationary crown at increasing pad phase.
    # The second coordinate is along the negative world tangent.
    events = {0., math.tau}
    for x in rect[:2]:
        events.update(_roots(radius, 0, x))
    for y in rect[2:]:
        events.update(_roots(0, radius, y))
    for x, y, r in bores:
        events.update(_roots(x, y, (radius**2+x*x+y*y-r*r)/(2*radius)))
    events = sorted(events)
    spans = []
    for start, end in zip(events, events[1:]):
        t = (start+end)/2
        a, b = radius*math.cos(t), radius*math.sin(t)
        if (rect[0] < a < rect[1] and rect[2] < b < rect[3]
                and all(math.hypot(a-x, b-y) > r for x, y, r in bores)):
            if spans and spans[-1][1] == start:
                spans[-1][1] = end
            else:
                spans.append([start, end])
    if len(spans) > 1 and spans[0][0] == 0 and spans[-1][1] == math.tau:
        spans[0][0] = spans.pop()[0]-math.tau
    return spans


def _obstacle(box, axis, inner, outer, bottom, top):
    if any(box[i] >= box[i+1] for i in (0, 2, 4)):
        raise ValueError("expected ordered obstacle bounds")
    near, far = [], []
    for i, origin in enumerate(axis):
        a, b = box[2*i]-origin, box[2*i+1]-origin
        near.append(max(0., a, -b))
        far.append(max(abs(a), abs(b)))
    radial = max(0., math.hypot(*near)-outer, inner-math.hypot(*far))
    axial = max(0., box[4]-top, bottom-box[5])
    return dict(radial_mm=radial, axial_mm=axial, gap_lower_mm=math.hypot(radial, axial))


def plan_pad_ring(request):
    req = PadRing.model_validate(request)
    part = resolve_part(req.part)
    if (not part.bevel_finish_losses_mm3 or len(part.pockets) != 2
            or any(h.face != "front" or h.slot for h in part.holes)):
        raise ValueError("expected two finished end bevels and only front circular openings")
    runs = {}
    for pk in part.pockets:
        end, _, _, run, opposite = _bevel(pk, part.bbox)
        if opposite <= part.bbox.ymin + _EPS:
            raise ValueError("both bevels must face the crown")
        runs[end] = run
    if req.stationary.keys() & req.phases_deg.keys():
        raise ValueError("moving and stationary identities overlap")
    length, thick, height = part.bbox.size
    pitch = req.pitch_radius_mm
    inner = pitch-length/2
    if inner <= 0:
        raise ValueError("pad crosses the rotation axis")
    outer = math.hypot(pitch+length/2, height/2)
    phases = sorted(v % 360 for v in req.phases_deg.values())
    spacing = min(b-a for a, b in zip(phases, phases[1:]+[phases[0]+360]))
    sector = 2*math.degrees(math.atan2(height/2, inner))
    top = req.mounting_z_mm
    bottom = top-thick
    dx, dy = (req.crown_xyz_mm[i]-req.axis_xy_mm[i] for i in (0, 1))
    radius = math.hypot(dx, dy)
    if radius <= _EPS:
        raise ValueError("crown must be off axis")
    azimuth = math.degrees(math.atan2(dy, dx))
    z0 = (part.bbox.zmin+part.bbox.zmax)/2
    x0 = (part.bbox.xmin+part.bbox.xmax)/2
    rect = [inner, pitch+length/2, runs[part.bbox.zmin]-height/2, height/2-runs[part.bbox.zmax]]
    bores = [(pitch+inst.xyz[0]-x0, inst.xyz[2]-z0, hole.max_dia/2)
             for hole in part.holes for inst in hole.instances]
    spans = _windows(radius, rect, bores)
    pads = []
    for name, phase in req.phases_deg.items():
        windows = []
        for a, b in spans:
            start = (math.degrees(a)+azimuth-phase) % 360
            windows.append([start, start+math.degrees(b-a)])
        pads.append(dict(instance=name, phase_deg=phase, projected_flat_deg=sorted(windows)))
    checks = {name: _obstacle(box, req.axis_xy_mm, inner, outer, bottom, top)
              for name, box in req.stationary.items()}
    gap = bottom-req.crown_xyz_mm[2]
    issues = []
    if abs(gap) > _EPS:
        issues.append("crown_below_face" if gap > 0 else "crown_above_face")
    if not spans:
        issues.append("no_projected_flat_span")
    if spacing <= sector+_EPS:
        issues.append("pad_sectors_not_separated")
    if outer >= req.outer_support_radius_mm-_EPS:
        issues.append("outer_rim_review")
    if any(v["gap_lower_mm"] <= req.clearance_mm+_EPS for v in checks.values()):
        issues.append("obstacle_clearance_review")
    return dict(request_sha256=spec_digest(req.model_dump(mode="json")), basis=req.basis,
                production_release=False, native_executed=False, status="review", issues=issues,
                swept_radius_mm=[inner, outer], swept_z_mm=[bottom, top], crown_gap_mm=gap,
                outer_rim_margin_mm=req.outer_support_radius_mm-outer, sector_margin_deg=spacing-sector,
                projected_flat_total_deg_per_pad=sum(math.degrees(b-a) for a, b in spans),
                ring_mass_kg=len(pads)*part.mass_kg, pads=pads, obstacles=checks,
                unverified=["finite_roller_contact", "support_cutouts", "loaded_motion", "unlisted_obstacles"])
