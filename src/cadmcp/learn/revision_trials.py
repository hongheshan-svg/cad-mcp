"""Rigid, fixed-angle axial trials on the two actual solids, in the current part frame."""
import math

from ..hollow_insert import hollow_solid
from ..ir.assembly_resolve import invert_rigid, translate
from .insertion_neighbor import _swept_od
from .port_body import _cut, _turned
from .port_envelope import _placed_source
from .step_pair import _bounds, _common, _mounted


def _relieve(rod, path, diameter):
    left, right = path["zone_x_mm"]
    pilot = path["pilot_diameter_mm"]
    if not (right > left and 0 < pilot < diameter):
        raise ValueError("revision_invalid_pilot")
    tool = _turned((0, 0, 0), (1, 0, 0), [(left, diameter/2), (right, diameter/2)])
    relieved = _cut(rod, tool)
    expected = math.pi*(diameter**2-pilot**2)*(right-left)/4
    actual = _common(rod, tool)
    core = _turned((0, 0, 0), (1, 0, 0), [(left, pilot/2), (right, pilot/2)])
    if (not math.isclose(actual, expected, abs_tol=1e-7, rel_tol=1e-8)
            or _common(rod, core) > 1e-7 or _common(relieved, tool) > 1e-7):
        raise ValueError("revision_thread_zone_not_full_annulus")
    return relieved, actual


def _trials(host, rod, relieved, insert, path, side, steps, hollow=None):
    positive = side == "from_high_x"
    index = 0 if positive else 1
    datum = path["zone_x_mm"][index]
    if abs(_bounds(host)[index][0]-datum) > 1e-6:
        raise ValueError("revision_entry_face_mismatch")
    results = []
    for step in [0., *steps]:
        shift = -step if positive else step
        part = _mounted(host, translate(shift, 0, 0)[:3]) if shift else host
        outside = _common(part, relieved)
        fixed = _common(part, insert)
        results.append(dict(extra_travel_mm=step, shift_x_mm=shift,
                            depth_mm=round(path["axial_overlap_mm"]+step, 8),
                            outside_zone_mm3=outside, fixed_insert_od_overlap_mm3=fixed,
                            outside_zone_risk=outside > 1e-7, fixed_insert_od_risk=fixed > 1e-7))
        if hollow is not None:
            actual = _common(part, hollow)
            if actual > fixed + 1e-7:
                raise ValueError("insert_exceeds_envelope")
            results[-1].update(fixed_hollow_overlap_mm3=actual, fixed_hollow_risk=actual > 1e-7)
    return dict(raw_seated_mm3=_common(host, rod), samples=results)


def revision_trials(steps, neighbor, sheet, plan, old, new, profile, hollow_profiles=None):
    report = sheet["mating_fit"]["insertion"]["neighbor"]
    sides = [s for s in ("from_high_x", "from_low_x") if "host_path" in report[s]]
    if len(sides) != 1:
        raise ValueError("revision_requires_unique_entry")
    side, = sides
    path = report[side]["host_path"]
    rod, _, digest = _placed_source(*neighbor)
    if digest != report["sha256"]:
        raise ValueError("revision_neighbor_changed")
    diameter = report["thread_companion"]["diameter_mm"]
    relieved, removed = _relieve(rod, path, diameter)
    insert = _swept_od(profile, 0)
    frame = invert_rigid(plan["profiles"]["local_to_zero"])
    hollow = hollow_solid(hollow_profiles) if hollow_profiles else None
    trials = {}
    for name, solid in (("previous", old), ("current", new)):
        host = _mounted(solid, frame[:3])
        trials[name] = _trials(host, rod, relieved, insert, path, side, steps, hollow)
    if not math.isclose(trials["current"]["raw_seated_mm3"], path["final_solid_overlap_mm3"],
                        abs_tol=1e-6, rel_tol=1e-7):
        raise ValueError("revision_seated_overlap_mismatch")
    return dict(**trials, entry=side, neighbor_sha256=digest, zone_x_mm=path["zone_x_mm"],
                removed_annulus_mm3=removed, threshold_mm3=1e-7,
                scope="fixed_roll_discrete_poses_fixed_insert_solid_od",
                hollow_insert_checked=hollow is not None,
                thread_motion_verified=False, compression_verified=False, production_release=False)
