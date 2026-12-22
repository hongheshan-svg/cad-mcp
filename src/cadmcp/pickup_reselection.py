"""Bound feasible two-cup footprints before designing a threaded seat."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .model_payload import Positive


class CupReference(Strict):
    source: Label
    part_number: Label
    max_lip_mm: Positive
    theoretical_normal_N: Positive
    reference_kpa: float = Field(strict=True, gt=0, le=101.325, allow_inf_nan=False)

    @model_validator(mode="after")
    def check(self):
        if self.theoretical_normal_N > math.pi*self.max_lip_mm**2*self.reference_kpa/4000+1e-9:
            raise ValueError("catalog force exceeds ideal outer disk at reference pressure")
        return self


class PickupScenario(Strict):
    basis: Label
    friction: float = Field(strict=True, ge=.001, le=10, allow_inf_nan=False)
    comparison_mass_kg: Positive | None = Field(None, description="仅对照，沿用登记重心范围，不改变原件质量")
    separate_lift: bool = Field(False, description="仅试算升降与横移分时，保留各自加速度上界")


class CupSearch(Strict):
    basis: Label
    minimum_kpa: tuple[Positive, Positive]
    catalog: dict[Label, CupReference] = Field(min_length=1, max_length=12)
    scenarios: dict[Label, PickupScenario] = Field(default_factory=dict, max_length=6)
    friction: float = Field(strict=True, ge=.001, le=10, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_search(self):
        if max(self.minimum_kpa) > 101.325 or "registered" in self.scenarios:
            raise ValueError("invalid pressure or reserved registered scenario")
        return self


def diameter_bound(points, min_pitch, reserve):
    """Upper bound anywhere in the sampled span, not an interpolated feasible diameter."""
    # Moving each center by dp/2 changes distance to unsupported material by
    # at most dp/2. Minimum across four disks preserves this property.
    limit = 0.
    for (p, a), (q, b) in zip(points, points[1:]):
        if q <= min_pitch:
            continue
        # Intersect two cones, restricted to the interval above the unloading threshold.
        x = min(q, max(p, min_pitch, (p+q+b-a)/2))
        limit = max(limit, min(a+x-p, b+q-x, q-2*reserve))
    for pitch, diameter in points:
        if pitch > min_pitch:
            limit = max(limit, min(diameter, pitch-2*reserve))
    return max(0., limit)


def _motions(duty, split):
    if not split:
        return duty.motions
    motions = {}
    for key, (x, y, z) in duty.motions.items():
        if x or y or not z:
            motions["horizontal/"+key] = (x, y, 0.)
        if z:
            motions["vertical/"+key] = (0., 0., z)
    return motions


def _overlap(duty, scale):
    # Keep the original single-axis extrema, including those formerly
    # reached during simultaneous acceleration. Only scale the overlap.
    motions = _motions(duty, True)
    for key, (x, y, z) in duty.motions.items():
        if z and (x or y) and scale:
            motions["overlap/"+key] = (x*scale, y*scale, z)
    return motions


def _demand(cases, mu):
    if any(v["issues"] or len(v["cups"]) != 2 for v in cases.values()):
        return None
    # Conservatively require each cup to bear its local normal upper
    # reaction plus the full assigned shear divided by assumed friction.
    result = []
    for i in (0, 1):
        values = {k: c["cups"][i]["normal_upper_N"]+c["cups"][i]["shear_upper_N"]/mu
                  for k, c in cases.items()}
        name = max(values, key=values.get)
        cup = cases[name]["cups"][i]
        result.append(dict(case=name, demand_N=values[name], normal_N=cup["normal_upper_N"],
                           shear_N=cup["shear_upper_N"]))
    return result


def _screen(option, pressures, rows):
    # Constant equivalent area is a sensitivity assumption, not a pressure curve.
    # Never extrapolate above the reference force at a higher supply pressure.
    forces = [option.theoretical_normal_N*min(1., p/option.reference_kpa) for p in pressures]
    viable = []
    counts = dict(contact=0, footprint=0, force=0)
    for row in rows:
        if row["cups"] is None:
            counts["contact"] += 1
            continue
        gap = (row["exclusive_outer_mm"]-option.max_lip_mm)/2
        if gap <= 1e-6:
            counts["footprint"] += 1
            continue
        margins = [f-c["demand_N"] for f, c in zip(forces, row["cups"], strict=True)]
        if min(margins) <= 1e-9:
            counts["force"] += 1
            continue
        viable.append(dict(pitch_mm=row["pitch_mm"], footprint_clearance_mm=gap,
                           moment_arm_margin_mm=row["moment_arm_margin_mm"], margins_N=margins,
                           cups=row["cups"], trial_index=row["trial_index"]))
    best = max(viable, key=lambda v: (min(v["footprint_clearance_mm"], v["moment_arm_margin_mm"]),
                                      min(v["margins_N"]), -abs(rows[v["trial_index"]]["each_shift_mm"])),
               default=None)
    return dict(estimated_normal_N=forces, rejected_first=counts, candidate_count=len(viable),
                trial_indices=[v["trial_index"] for v in viable],
                next_trial=best, status="hold" if best else "screen_excluded")


def _evaluate(duty, trials, sample, motions, reserve, friction):
    from .pickup_vacuum import load_case

    rows = []
    for i, trial in enumerate(trials):
        pitch = trial["pitch_mm"]
        cases = {k: load_case(duty, accel, sample, pitch, duty.position_error_mm)
                 for k, accel in motions.items()}
        minimum = (max(c["exclusive_min_pitch_mm"] for c in cases.values())
                   if all("exclusive_min_pitch_mm" in c for c in cases.values()) else None)
        edge = min(c["edge_distance_mm"] for c in trial["source"]+trial["destination"])
        rows.append(dict(trial_index=i, pitch_mm=pitch, each_shift_mm=trial["each_shift_mm"],
                         exclusive_outer_mm=max(0., min(pitch, 2*edge)-2*reserve),
                         moment_arm_margin_mm=None if minimum is None else (pitch-minimum)/2,
                         cups=_demand(cases, friction) if minimum is not None else None))
    return rows, minimum


def _retry(duty, trials, mass, reserve, original):
    request = duty.reselection
    pending = {k: o for k, o in request.catalog.items() if not original[k]["candidate_count"]}
    results = {}
    if pending and any(z and (x or y) for x, y, z in duty.motions.values()):
        for step in range(9, -1, -1):
            motions = _overlap(duty, step/10)
            rows, _ = _evaluate(duty, trials, mass, motions, reserve, request.friction)
            for name, option in list(pending.items()):
                checked = _screen(option, request.minimum_kpa, rows)
                if checked["candidate_count"]:
                    results[name] = dict(overlap_horizontal_scale=step/10, motions_mm_s2=motions,
                                         next_trial=checked["next_trial"], trial_indices=checked["trial_indices"])
                    del pending[name]
            if not pending:
                break
    return dict(step=.1, alternatives=results, diagnostic_only=True, cycle_time_verified=False,
                motion_authorized=False)


def search_cups(q, trials, mass):
    duty = q.vacuum
    request = duty.reselection
    scenarios = dict(registered=PickupScenario(basis=request.basis, friction=request.friction),
                     **request.scenarios)
    reports = {}
    reserve = q.radial_reserve_mm
    points = sorted((v["pitch_mm"], 2*(min(c["edge_distance_mm"] for c in
                     v["source"]+v["destination"])-reserve)) for v in trials)
    for key, scenario in scenarios.items():
        motions = _motions(duty, scenario.separate_lift)
        sample = dict(mass, mass_upper_kg=scenario.comparison_mass_kg or mass["mass_upper_kg"])
        rows, minimum = _evaluate(duty, trials, sample, motions, reserve, scenario.friction)
        ceiling = None if minimum is None else diameter_bound(points, minimum, reserve)
        # Even perfect sealing and optimal sharing cannot beat this total normal demand.
        normal = sample["mass_upper_kg"]*duty.factor*(9.81+max(a[2] for a in motions.values())/1000)
        ideal = math.sqrt(4000*normal/(math.pi*sum(request.minimum_kpa)))
        options = {name: _screen(o, request.minimum_kpa, rows) for name, o in request.catalog.items()}
        reports[key] = dict(mass_kg=sample["mass_upper_kg"], comparison_only=key != "registered",
                            motions_mm_s2=motions, exclusive_min_pitch_mm=minimum,
                            upper_outer_diameter_mm=ceiling, ideal_min_diameter_mm=ideal,
                            no_normal_solution_in_span=ceiling is not None and ideal > ceiling+1e-6,
                            options=options, pitches=rows, status="hold")
    return dict(scenarios=reports, pitch_span_mm=[points[0][0], points[-1][0]],
                overlap_search=_retry(duty, trials, mass, reserve, reports["registered"]["options"]),
                pressure_model="constant_equivalent_area_capped_at_catalog_force",
                scope="horizontal_two_cup_screen_only_fixed_centroid_bounds",
                preferred=None, sealing_verified=False, combined_rating_verified=False,
                purchase_authorized=False, motion_authorized=False, production_release=False)
