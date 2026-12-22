"""Check the approach and the steering dwell before the first full-diameter passage."""
import math

from ..pin_lead import APERTURE_GUARD_MM as _LIP
from ..pin_transition import command
from .lead_transition import verify_transition
from .paired_span import _distance_bound
from .slot_bridge import _box
from .step_access import _cylinder
from .step_pair import _bounds, _common
from .translation import _gap


def _obstacles(models, probes):
    hits = {}
    boxes = {k: _bounds(body) for k, body in models.items() if k != "axle"}
    for label, probe in probes.items():
        box = _bounds(probe)
        for name, extent in boxes.items():
            if _distance_bound(box, extent) > 1e-5:
                continue
            if _common(probe, models[name]) or _gap(probe, models[name]) <= 1e-6:
                hits.setdefault(label, []).append(name)
    return hits


def _approach(spec, models, access, tool, row, path, entry, req, trial, proof):
    """Enclose the transverse and initial axial stroke up to the steering stop.

    Outside the ear use a swept cylinder. Inside the ear the entry aperture
    is checked separately, including the stop depth tolerance. Split the
    cantilever at its earliest possible step and pad both halves for travel.
    """
    side, direction = path["side"], path["from_y"]
    axis = spec.pin_entry
    cut = spec.pin_lead
    search = spec.finger_search
    y, z = access["axis_yz_mm"]
    feed, = [p for p in access["paths"] if p["side"] == side]
    lateral, = [p for p in feed["transverse"] if p["from_side_y"] == direction]
    outside = max(direction*(lateral["start_y_mm"]-y), 0.)
    mouth = max(side*x for pair in entry["ear_spans_mm"] for x in pair)
    staged = max(side*x for x in feed["staged_pin_x_mm"])
    length = axis.length_upper_mm
    angle = math.radians(axis.travel_tilt_deg)
    sine = math.sin(angle)
    radius = spec.fits.pin_mm[1]/2
    deep = trial["depth_interval_mm"][1]
    radial = trial["envelope_offset_mm"] + length*sine
    axial = radius*sine + max(access["length_mm"]-cut.length_lower_mm, length-access["length_mm"])
    issues = []
    if max(radial, axial) >= access["feed_margin_mm"]-1e-6:
        issues.append("dwell_transverse_envelope")
    if staged-mouth <= length+axial:
        issues.append("dwell_staging")
    if proof["envelope_radius_mm"] is None or proof["envelope_radius_mm"] >= access["diameter_mm"]/2-1e-6:
        issues.append("dwell_nominal_aperture")
    # Split just outside the mouth. Extend the analytic cone guard to
    # cover this slice, so the large cylinder cannot touch the ear face.
    lip = _LIP
    # Signed X coordinates increase toward the feeding end.
    probes = dict(shaft=_cylinder((0., y, z), (side, 0., 0.), radius+radial, mouth+lip, staged+axial),
                  nose=_cylinder((0., y, z), (side, 0., 0.), proof["envelope_radius_mm"],
                                 mouth-deep-radius*sine, mouth+lip))
    earliest = mouth-deep+cut.length_lower_mm*math.cos(angle)-radius*sine
    t = search.size_tolerance_mm
    pad = req["loaded_sweep_mm"]+radial+t
    distant = tool.reach_mm+search.mount_mm
    start = row["transition_mm"]-search.station_tolerance_mm
    split = row["transition_mm"]+search.station_tolerance_mm
    for phase, lo, hi, extra in (("feed", staged-axial, staged+axial, outside),
                                 ("advance", earliest, staged+axial, 0.)):
        x = sorted(side*u for u in (lo-tool.tail_setback_mm-tool.jaw_width_mm-t, hi-tool.tail_setback_mm+t))
        for half, a, b, height in (("tip", -tool.pad_radius_mm, split, tool.jaw_thickness_mm),
                                   ("root", start, distant, row["root_mm"])):
            span = sorted((y+direction*a, y+direction*(b+extra)))
            for sense in (-1, 1):
                levels = sorted(z+sense*h for h in (access["diameter_mm"]/2, access["diameter_mm"]/2+height))
                probes[f"{phase}_{half}_{sense}"] = _box(x[0]-pad, x[1]+pad, span[0]-pad, span[1]+pad,
                                                          levels[0]-pad, levels[1]+pad)
    hits = _obstacles(models, probes)
    if hits:
        issues.append("dwell_external_obstruction")
    return dict(side=side, from_y=direction, envelope_count=len(probes), issues=issues,
                obstacles=hits, finger_padding_mm=pad, radial_padding_mm=radial,
                stop_x_mm=side*(mouth-cut.stop.depth_mm), clearance_verified=False)


def screen_transition(spec, models, access, tool, report, lead):
    study = report["entry"]
    cut = spec.pin_lead
    dims = lead["dimensions"]
    results = []
    passed = []
    for i in report["eligible"]:
        key = str(i)
        req = report["drive"]["rows"][key]["requirements"]
        for name in study["accepted"][key]:
            case = study["rows"][key][name]
            trial = command(spec, lead, case, req)
            trial.update(row=i, drive=name, routes=[])
            proof = verify_transition(shaft_radius_mm=spec.fits.pin_mm[1]/2,
                                      tip_radius_mm=(dims["tip_diameter_mm"]+cut.tip_tolerance_mm)/2,
                                      lead_mm=dims["lead_mm"]-cut.lead_tolerance_mm,
                                      tilt_deg=spec.pin_entry.travel_tilt_deg, depth_mm=trial["depth_interval_mm"][1]+_LIP,
                                      initial_offset_mm=cut.entry_offset_mm+cut.stop.tracking_error_mm,
                                      final_offset_mm=trial["final_tip_offset_mm"]+cut.stop.tracking_error_mm,
                                      throat_mm=lead["usable_radius_mm"])
            trial.update(throat=proof, aperture_guard_mm=_LIP)
            if not proof["passed"]:
                trial["issues"].append("dwell_cone")
            results.append(trial)
            if trial["issues"]:
                continue
            row = report["rows"][i]
            for route in row["routes"]:
                path = report["corridors"][route]
                result = _approach(spec, models, access, tool, row, path, study["geometry"], req, trial, proof)
                trial["routes"].append(dict(result, index=route))
                if not result["issues"]:
                    passed.append((i, name, route))
            if not any(not r["issues"] for r in trial["routes"]):
                trial["issues"].append("no_dwell_approach")
    selected = passed[0] if passed else None
    report["transition"] = dict(basis=cut.stop.basis, results=results, selected=selected,
                                screened=bool(passed), transition_verified=False, installation_verified=False,
                                pending=["loaded_stage_accuracy", "actuator_and_cable_sweep", "physical_stop",
                                         "retention_and_guide_load"], production_release=False)
    report["eligible"] = list(dict.fromkeys(i for i, _, _ in passed))
    study["accepted_before_dwell"] = study["accepted"]
    if not selected:
        study["accepted"] = {}
    else:
        study["accepted"] = {str(n): list(dict.fromkeys(m for a, m, _ in passed if a == n))
                             for n in report["eligible"]}
        report["transition"]["selected_route"] = selected[2]
