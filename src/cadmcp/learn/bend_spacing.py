"""Check neighboring tangent-oriented copies crossing a circular-to-straight join."""
import math

from .step_pair import _common, _mounted, _require_solid
from .translation import _gap

_EPS = 1e-6
_MAX_PROJECTIONS = 72
_MAX_EXACT = 12


class _Budget(Exception):
    pass


def _pose(cy, cz, angle, dy=0., dz=0.):
    c, s = math.cos(angle), math.sin(angle)
    return [[1., 0., 0., 0.], [0., c, -s, cy*(1-c)+cz*s+dy],
            [0., s, c, cz*(1-c)-cy*s+dz]]


def _extents(shape):
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, True)
    if box.IsVoid() or box.IsOpen():
        raise ValueError("unbounded workpiece")
    lo, hi = box.CornerMin().Coord(), box.CornerMax().Coord()
    if any(not math.isfinite(v) or abs(v) > 1e7 for v in (*lo, *hi)):
        raise ValueError("invalid workpiece extents")
    return lo, hi


def inspect_bend_spacing(work, center_mm, radius_mm, pitches_mm, clearance_mm):
    """At lead s in [0,p], follower angle is (s-p)/R about X.

    Both on the arc or both on the line have constant relative pose. The two
    endpoints therefore also cover the uniform portions without resampling.
    """
    if (not isinstance(center_mm, (list, tuple)) or len(center_mm) != 3 or
            not isinstance(pitches_mm, (list, tuple)) or not 1 <= len(pitches_mm) <= 24 or
            any(type(x) not in (int, float) or not -1e6 <= x <= 1e6
                for x in (*center_mm, radius_mm, clearance_mm, *pitches_mm)) or
            min(radius_mm, *pitches_mm) <= _EPS or clearance_mm < 0 or
            max(pitches_mm) > math.pi*radius_mm or len(set(pitches_mm)) != len(pitches_mm)):
        raise ValueError("expected distinct positive pitches within a half circle and finite dimensions")
    work = _require_solid(work)
    _, cy, cz = center_mm
    r = radius_mm
    lo, hi = _extents(work)
    y_span = max(abs(lo[1]-cy), abs(hi[1]-cy))
    z_span = max(abs(lo[2]-cz), abs(hi[2]-cz))
    rho = math.hypot(y_span, z_span)
    projections = {0.: (lo[2]-cz, hi[2]-cz)}
    exact = 0

    def support(angle):
        # Extrema along (0,sin(angle),cos(angle)), relative to the reference.
        if angle not in projections:
            if len(projections) >= _MAX_PROJECTIONS:
                raise _Budget
            bounds = _extents(_mounted(work, _pose(cy, cz, angle), copy=False))
            projections[angle] = tuple(p[2]-cz for p in bounds)
        return projections[angle]

    def check(pitch):
        nonlocal exact
        start = exact
        trial = dict(pitch_mm=pitch, status="unresolved", arc=None, straight=None, witness=None,
                     gap_lower_mm=None, intervals=0, distance_checks=0)

        def separation(s, normal):
            angle = (s-pitch)/r
            return (support(normal)[0]-support(normal+angle)[1]
                    -r*(math.sin(normal+angle)-math.sin(normal))+s*math.cos(normal)-_EPS)

        def pose(s):
            nonlocal exact
            angle = (s-pitch)/r
            lower = separation(s, 0.)
            if angle and (s == 0 or lower <= clearance_mm):
                lower = max(lower, separation(s, -angle/2))
            record = dict(lead_mm=s, follower_angle_deg=math.degrees(angle), gap_mm=None,
                          gap_lower_mm=max(0., lower), overlap_mm3=0.)
            if lower <= clearance_mm:
                if exact >= _MAX_EXACT:
                    raise _Budget
                exact += 1
                follower = _mounted(work, _pose(cy, cz, angle, -2*r*math.sin(angle/2)**2,
                                                 r*math.sin(angle)-s), copy=False)
                volume = _common(work, follower)
                gap = 0. if volume else _gap(work, follower)
                record.update(gap_mm=gap, gap_lower_mm=max(0., gap-_EPS), overlap_mm3=volume)
                if gap <= clearance_mm:
                    trial.update(status="blocked", witness=record)
            return record

        def envelope(a, b, normal):
            # Each follower point projects as (R+y)sin(n+angle)+z cos(n+angle)
            # plus affine terms. Its maximum above the endpoint chord is at
            # most M*(b-a)^2/8 when its second derivative is bounded below by -M.
            max_sine = min(1., max(0., normal+(b-pitch)/r))
            radial = max((r+y_span)*max_sine, y_span-r)
            loss = (radial+z_span)*((b-a)/r)**2/8
            return min(separation(a, normal), separation(b, normal))-loss

        try:
            trial["straight"] = pose(pitch)
            trial["arc"] = pose(0.)
            if trial["witness"]:
                return trial
            pending = [(0., pitch)]
            worst = math.inf
            while pending:
                a, b = pending.pop()
                trial["intervals"] += 1
                lower = envelope(a, b, 0.)
                if lower <= clearance_mm:
                    lower = max(lower, envelope(a, b, (pitch-a)/(2*r)))
                if lower <= clearance_mm:
                    mid = (a+b)/2
                    probe = pose(mid)
                    if trial["witness"]:
                        return trial
                    # In the leader frame the relative center speed is at most
                    # 2 sin((p-a)/2R), plus the follower's point spin rho/R.
                    speed = 2*math.sin((pitch-a)/(2*r))+rho/r
                    lower = probe["gap_lower_mm"]-speed*(b-a)/2
                    if lower <= clearance_mm:
                        if b-a <= _EPS or trial["intervals"] >= 128:
                            trial.update(reason="subdivision", interval_mm=[a, b])
                            return trial
                        pending.extend(((mid, b), (a, mid)))
                        continue
                worst = min(worst, lower)
            lower = min(worst, trial["arc"]["gap_lower_mm"], trial["straight"]["gap_lower_mm"])
            if lower <= clearance_mm:
                trial["reason"] = "precision"
            else:
                trial.update(status="clear", gap_lower_mm=lower)
        except _Budget:
            if trial["witness"] is None:
                trial["reason"] = "budget"
        finally:
            trial["distance_checks"] = exact-start
        return trial

    return dict(status="hold", scope="adjacent_equal_speed_tangent_only", center_mm=list(center_mm),
                radius_mm=r, clearance_mm=clearance_mm, trials=[check(pitch) for pitch in pitches_mm],
                projections=len(projections), distance_checks=exact, motion_authorized=False,
                production_release=False, preferred=[])
