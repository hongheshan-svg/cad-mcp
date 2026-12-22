"""Size a trial retainer from the backing plate and headed insert alone."""
from decimal import Decimal, ROUND_CEILING

from . import standards
from .captive_fit import required_openings, size_openings
from .ir.resolve import resolve_part
from .selection_order import screening_only
from .stepped_flange import FlangeDesign, _finish_trial, _job, _land_limits, part_for


def _d(value):
    return Decimal(str(value))


def _up(value, increment):
    grid = _d(increment)
    return float((value/grid).to_integral_value(rounding=ROUND_CEILING)*grid)


def _mount(pattern, specified):
    holes = pattern["holes"]
    matches = [k for k in standards.METRIC
               if all(abs(standards.tap_drill(k)-h["diameter_mm"]) <= 1e-5 for h in holes)]
    if len(matches) != 1:
        return None, "unsupported_pilot"
    size, = matches
    if specified and size != specified:
        return None, "mounting_requirement_mismatch"
    for h in holes:
        diameters = h["sheet_diameters_mm"]
        if not diameters and not specified:
            return None, "mounting_evidence_missing"
        if diameters and (len(diameters) != 1 or abs(diameters[0]-float(size[1:])) > 1e-5):
            return None, "conflicting_mounting_evidence"
    return size, None


def _candidate(q, pattern, pin):
    size, problem = _mount(pattern, q.mounting_thread)
    issues = []
    row = dict(pattern=pattern, thread_candidate=size, issues=issues)
    if problem:
        issues.append(problem)
        return row
    b = q.joint.fit
    cut = required_openings(q.joint, pin)
    diameter, depth = standards.counterbore(size)
    # Two independent ligaments constrain the blank. Neither is a strength calculation.
    central = (cut["SocketDepth"] + _d(b.seat_depth_pm_mm) + _d(b.minimum_bore_length_mm)
               + 2*(_d(q.chamfer_mm)+_d(b.chamfer_pm_mm)))
    mounting = _d(depth)+_d(q.mounting_depth_pm_mm)+_d(q.minimum_mount_web_mm)
    lower = max(central, mounting)+_d(b.plate_thickness_pm_mm)
    height = _up(lower, q.thickness_step_mm)
    x, y = pattern["pitch_mm"]
    p = dict(Height=height, PitchX=x, PitchY=y, EdgeC=q.chamfer_mm, Pilot=standards.clearance(size),
             Head=diameter, HeadDepth=depth, **{k: float(v) for k, v in cut.items()})
    inner, adjacent, outer = _land_limits(q, p)
    minimum = 2*(_d(outer)+_d(q.minimum_rim_mm))
    p["Outer"] = _up(minimum, q.outer_increment_mm)
    fit = size_openings(q.joint, p, pin, q.radial_loss_mm)["after"]
    issues.extend(fit["issues"])
    high = _d(height)+_d(b.plate_thickness_pm_mm)
    projection = _d(round(pin["overall_length_mm"], 6))-high-_d(b.closure_pm_mm)-_d(q.insert_length_pm_mm)
    checks = {
        "fixed_pattern_land": min(inner, adjacent) >= q.minimum_between_mm,
        "outer_envelope": _d(p["Outer"])+_d(q.outer_pm_mm) <= _d(q.outer_limit_mm),
        "thickness_envelope": high <= _d(q.thickness_limit_mm),
        "short_projection": projection >= _d(q.minimum_projection_mm),
        "outer_loss_budget": _d(q.radial_loss_mm) >= _d(q.outer_pm_mm)/2+_d(b.chamfer_pm_mm),
        "seat_depth": depth > q.mounting_depth_pm_mm and p["SocketDepth"]-b.seat_depth_pm_mm >
                      q.chamfer_mm+b.chamfer_pm_mm,
    }
    issues.extend(key for key, passed in checks.items() if not passed)
    row.update(parameters=p, fit=fit, minimum_height_mm=float(lower), minimum_outer_mm=float(minimum),
               inner_projected_land_mm=inner, adjacent_land_mm=adjacent, rim_mm=p["Outer"]/2-outer,
               projection_min_mm=float(projection),
               mount_web_min_mm=float(_d(height)-_d(b.plate_thickness_pm_mm)-_d(depth)-_d(q.mounting_depth_pm_mm)))
    return row


@screening_only
def design_flange(q: FlangeDesign, plate, insert, built=None):
    from .learn.captive_joint import insert_envelope, mounting_patterns, opening_sweep
    from .learn.stepped_flange import replay
    from .learn.step_pair import _volume

    backing = mounting_patterns(plate, q.joint.plate_inward, q.center_mm)
    pin = insert_envelope(insert, q.joint.head_to_stem)
    rows = [_candidate(q, pattern, pin) for pattern in backing.pop("patterns")]
    out = dict(status="hold", basis=q.basis, plate=backing, insert=pin,
               budget=q.joint.fit.model_dump(mode="json"), candidates=rows, trial=None, issues=[],
               strength_verified=False, thread_confirmed=False, motion_authorized=False)
    viable = [i for i, row in enumerate(rows) if not row["issues"]]
    if len(viable) != 1:
        out["issues"].append("ambiguous_mount" if viable else "no_feasible_mount")
        return out
    index, = viable
    row = rows[index]
    p = row["parameters"]
    model, trial = _job(q, p, True)
    if not trial["checks"]["passed"]:
        out["issues"].append("part_rules")
        out["checks"] = trial["checks"]
        return out
    b = q.joint.fit
    tight = dict(p, Socket=p["Socket"]-b.opening_diameter_pm_mm,
                 Bore=p["Bore"]-b.opening_diameter_pm_mm,
                 SocketDepth=p["SocketDepth"]-b.seat_depth_pm_mm)
    row["sweep"] = opening_sweep(q.joint, pin, resolve_part(part_for(q, tight, True)))
    if not row["sweep"]["clear"]:
        out["issues"].append("tight_opening_interference")
        return out
    body = replay(model)
    trial.update(volume_mm3=_volume(body), mounting_holes=4)
    out["trial_index"] = index
    _finish_trial(q, out, model, trial, body, built, plate, insert)
    if out["issues"]:
        out["trial"] = None
    return out
