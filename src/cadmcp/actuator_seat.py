"""Bind a common open seat to a replayed, time-budgeted station design."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from pydantic import Field, model_validator

from .channel_plate import ChannelPlate
from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .rules import hole_edge_screen_mm
from .seat_fit import seat_fit
from .slot_layout import Allowance, Length
from .station import _digest
from .station_allocation import allocation_digest
from .station_input import StationInput


class SeatUse(Strict):
    occurrence: Label
    model: Label
    assembly_sha256: Digest | None = None
    host_path: Label | None = None


class SeatExtension(Strict):
    basis: Label
    limit_mm: Length = Field(description="导向轴到开口端允许的最大距离")
    increment_mm: Length = Field(description="从导向轴起算的尺寸步长")


class SeatRelief(Strict):
    basis: Label
    max_end_mm: Length = Field(description="导向轴至封闭槽端的名义距离上限，不得达到安装孔列")
    increment_mm: Length = Field(description="从原槽端向安装孔列增加端距的步长")


class SeatDrive(Strict):
    product: Label
    process: Label
    snapshot: Label
    station: StationInput
    request_sha256: Digest = Field(description="重新读取工位后 allocation.request_sha256")
    uses: list[SeatUse] = Field(min_length=1, max_length=16)
    basis: Label
    bore_series_mm: list[Length] = Field(min_length=1, max_length=40)
    width_series_mm: list[Length] = Field(min_length=1, max_length=40)
    bore_error_mm: Allowance = Field(description="成品孔直径双向偏差绝对值上界")
    width_loss_mm: Allowance
    root_growth_mm: Allowance
    end_loss_mm: Allowance
    floor_error_mm: Allowance
    depth_growth_mm: Allowance
    radial_min_mm: Length
    radial_max_mm: Length
    registration_mm: Allowance = Field(description="肩部相对槽的附加偏心上界，不含导向副径向游隙")
    rotation_deg: float = Field(strict=True, ge=0, le=90)
    shoulder_gap_mm: Length
    extension: SeatExtension | None = None
    relief: SeatRelief | None = None

    @model_validator(mode="after")
    def check(self):
        if len({u.occurrence for u in self.uses}) != len(self.uses):
            raise ValueError("duplicate seat occurrence")
        if self.radial_min_mm > self.radial_max_mm:
            raise ValueError("inverted radial clearance bounds")
        if not self.station.allocation or self.request_sha256 != allocation_digest(self.station):
            raise ValueError("re-read the changed station allocation before designing its seat")
        return self


def _d(n):
    return Decimal(str(n))


def _clearance(neck, spec, request, bore, width):
    minimum = (_d(bore)-_d(spec.bore_error_mm)-_d(neck.pilot_max_mm))/2
    maximum = (_d(bore)+_d(spec.bore_error_mm)-_d(neck.pilot_min_mm))/2
    depth = _d(request.thickness_mm)-_d(request.floor_mm)+_d(spec.depth_growth_mm)
    projection = _d(neck.pilot_length_min_mm)-_d(request.floor_mm)-_d(spec.floor_error_mm)
    flat = _d(neck.flats_length_min_mm)-depth
    checks = dict(pilot_tight=minimum < _d(spec.radial_min_mm), pilot_loose=maximum > _d(spec.radial_max_mm),
                  short_flats=flat < 0, short_projection=projection < _d(neck.projection_required_mm))
    row = dict(radial_mm=[float(minimum), float(maximum)], flat_margin_mm=float(flat),
               projection_mm=float(projection), failures=[k for k, failed in checks.items() if failed])
    if row["failures"]:
        return row
    end = request.channel_run_mm-request.nose_mm-spec.end_loss_mm
    radius = request.root_radius_mm+spec.root_growth_mm
    clear_width = width-spec.width_loss_mm
    if radius > min(end, clear_width/2):
        row["failures"].append("invalid_root")
        return row
    # The pilot can float within the bore. Do not subtract that float a
    # second time from radial clearance. Use the swept shoulder alone.
    fit = seat_fit(dict(bore_diameter_mm=bore, pilot_diameter_mm=neck.pilot_max_mm,
                        channel_width_mm=clear_width, root_radius_mm=radius, end_distance_mm=end,
                        shoulder_diameter_mm=neck.shoulder_max_mm, across_flats_mm=neck.flats_max_mm,
                        rotation_bound_deg=spec.rotation_deg))
    row["profile_gap_mm"] = fit["swept_profile_gap_mm"]
    gap = _d(row["profile_gap_mm"])-maximum-_d(spec.registration_mm)
    row["shoulder_remaining_mm"] = float(gap)
    if gap < _d(spec.shoulder_gap_mm):
        row["failures"].append("shoulder")
    return row


def _hosts(request, pairs):
    """Match the assembly, the exact occurrence, its model and its configuration."""
    if not request.installations:
        if any(u.assembly_sha256 or u.host_path for u, _ in pairs):
            raise ValueError("installation evidence required for host bindings")
        return {}
    mapping = {(u.assembly_sha256, u.host_path): n for u, n in pairs}
    if len(mapping) != len(pairs) or len(mapping) != len(request.installations):
        raise ValueError("provide one installation per bound actuator")
    for ref in request.installations:
        fitting = ref.fitting_orientation
        key = (ref.assembly_sha256, fitting.host_path if fitting else None)
        if not fitting or key not in mapping or not mapping[key].native_sha256:
            raise ValueError("installation does not identify the selected actuator")
    if len({(r.assembly_sha256, r.fitting_orientation.host_path) for r in request.installations}) != len(mapping):
        raise ValueError("duplicate actuator installation")
    return mapping


def _extend(request, spec, bore, result):
    ext = spec.extension
    target = max(request.required_guide_wall_mm, hole_edge_screen_mm(bore))
    minimum = _d(bore)/2 + _d(target) + _d(request.wall_loss_mm)
    step = _d(ext.increment_mm)
    nose = (minimum/step).to_integral_value(rounding=ROUND_CEILING)*step
    choices = request.choices.copy()
    added = []
    for index, blank in enumerate(request.choices):
        old = _d(blank.nose_mm or request.nose_mm)
        if old > _d(ext.limit_mm):
            raise ValueError("base choice outside permitted nose envelope")
        if old >= minimum or nose > _d(ext.limit_mm):
            continue
        # Keep the hole row, rear edge and channel root fixed. A longer
        # blank cannot inherit an old quotation.
        new = blank.model_copy(update=dict(nose_mm=float(nose), total_cost=None,
                                          length_mm=float(_d(blank.length_mm)+nose-old)))
        if new not in choices:
            added.append(dict(source=index, index=len(choices), delta_mm=float(nose-old)))
            choices.append(new)
    result["extension"] = dict(required_guide_wall_mm=target, min_nose_mm=float(minimum),
                               rounded_nose_mm=float(nose), added=added, basis=ext.basis)
    return dict(choices=[b.model_dump() for b in choices], required_guide_wall_mm=target)


def _relieve(request, spec, pairs, result, bore, widths):
    """Increase only the closed end distance. Keep both mounting datums fixed."""
    limits = spec.relief
    start = _d(request.channel_run_mm)-_d(request.nose_mm)
    limit = _d(limits.max_end_mm)
    step = _d(limits.increment_mm)
    if not start < limit < _d(request.axis_offset_mm):
        raise ValueError("end limit must exceed initial distance and stop before mounting row")
    count = int(((limit-start)/step).to_integral_value(rounding=ROUND_FLOOR))
    if count > 10**6:
        raise ValueError("refine the permitted slot end range before searching")
    # The uncut circular shoulder reaches the back wall even at zero roll.
    # The radial play term uses the largest possible bore and smallest pilot.
    minimum = max(_d(n.shoulder_max_mm)/2+(_d(bore)+_d(spec.bore_error_mm)-_d(n.pilot_min_mm))/2
                  for _, n in pairs)+_d(spec.registration_mm)+_d(spec.shoulder_gap_mm)+_d(spec.end_loss_mm)
    rows = []
    result["relief"] = evidence = dict(basis=limits.basis, original_end_mm=float(start),
                                      end_lower_bound_mm=float(minimum), max_end_mm=float(limit),
                                      increment_mm=float(step), probes=rows, selected_end_mm=None)
    if not count:
        evidence["reason"] = "no_step_within_limit"
        return None

    def trial(index, width):
        end = start+index*step
        q = request.model_copy(update=dict(channel_run_mm=float(_d(request.nose_mm)+end)))
        checks = {u.occurrence: _clearance(n, spec, q, bore, width) for u, n in pairs}
        row = dict(end_mm=float(end), guide_diameter_mm=bore, channel_width_mm=width,
                   checks=checks, fits=all(not r["failures"] for r in checks.values()))
        rows.append(row)
        return row

    # For a fixed guide and radius, deeper and wider pockets contain the
    # smaller pocket. Search the end on the widest permitted slot first.
    if not trial(count, widths[-1])["fits"]:
        evidence["reason"] = "no_clearance_within_limits"
        return None
    lo, hi = 0, count
    while hi-lo > 1:
        mid = (lo+hi)//2
        if trial(mid, widths[-1])["fits"]:
            hi = mid
        else:
            lo = mid
    choice = next(r for w in widths if (r := trial(hi, w))["fits"])
    end = start+hi*step
    evidence.update(selected_end_mm=float(end), shift_mm=float(hi*step),
                    root_offset_mm=float(_d(request.axis_offset_mm)-end))
    # A revised machining operation cannot use a quote for the previous slot.
    choices = [dict(b.model_dump(), total_cost=None) for b in request.choices]
    changed = ChannelPlate.model_validate(dict(request.model_dump(), choices=choices,
                                                channel_run_mm=float(_d(request.nose_mm)+end)))
    result["selected"] = choice
    changes = _extend(changed, spec, bore, result) if spec.extension else {}
    return ChannelPlate.model_validate(dict(changed.model_dump(), guide_diameter_mm=bore,
                                            channel_width_mm=choice["channel_width_mm"], **changes))


def _resize(request, spec, pairs, result, *, allow_relief=True):
    # Larger bores can only increase shoulder wander. Select the smallest
    # common pilot first, then the smallest permitted channel for that bore.
    def trial(bore, width):
        checks = {u.occurrence: _clearance(n, spec, request, bore, width) for u, n in pairs}
        return dict(guide_diameter_mm=bore, channel_width_mm=width, checks=checks,
                    fits=all(not c["failures"] for c in checks.values()))

    result["baseline"] = trial(request.guide_diameter_mm, request.channel_width_mm)
    widths = sorted(set(spec.width_series_mm))
    trials = result["trials"] = []
    for bore in sorted(set(spec.bore_series_mm)):
        largest = trial(bore, widths[-1])
        if not largest["fits"]:
            trials.append(largest)
            continue
        for width in widths:
            row = trial(bore, width)
            trials.append(row)
            if row["fits"]:
                result["selected"] = row
                changes = _extend(request, spec, bore, result) if spec.extension else {}
                return ChannelPlate.model_validate(dict(request.model_dump(), guide_diameter_mm=bore,
                                                        channel_width_mm=width, **changes))
    if spec.relief and allow_relief:
        window = result["pilot_window"] = _pilot_window(spec, pairs)
        if window["series_mm"]:
            return _relieve(request, spec, pairs, result, window["series_mm"][0], widths)
    return None


def _pilot_window(spec, pairs):
    """Nominal diameter intersection before discretizing by drill/reamer series."""
    lower = max(_d(n.pilot_max_mm) for _, n in pairs)+2*_d(spec.radial_min_mm)+_d(spec.bore_error_mm)
    upper = min(_d(n.pilot_min_mm) for _, n in pairs)+2*_d(spec.radial_max_mm)-_d(spec.bore_error_mm)
    return dict(lower_mm=float(lower), upper_mm=float(upper), overlap_mm=float(upper-lower),
                series_mm=sorted({v for v in spec.bore_series_mm if lower <= _d(v) <= upper}))


def _compare_exchanges(request, spec, allocation):
    """Cross-screen timing and common seat sizes without substituting a trial model."""
    bank = allocation.get("bank_retiming")
    if not bank or not allocation.get("trace"):
        return None
    uses = {u.occurrence: u.model for u in spec.uses}
    axes = {a.occurrence: {m.model: m.neck for m in a.candidates}
            for a in spec.station.allocation.actuators}
    rows = bank["trials"]
    result = dict(trials=[], status="hold", excluded=bank["excluded"], slot_end_fixed=True,
                  scope="exchange_timing_neck_and_front_wall_only", installed_fit_verified=False,
                  purchase_authorized=False, motion_authorized=False, production_release=False)
    if bank.get("reason"):
        return dict(result, reason=bank["reason"])
    if any(set(r["models"]) != set(uses) for r in bank["trials"]):
        return dict(result, reason="requires_all_exchange_actuators_on_common_seat")
    if not request.required_guide_wall_mm or request.floor_mm <= spec.floor_error_mm:
        raise ValueError("require a guide wall limit and positive minimum floor thickness")
    if request.wall_loss_mm < spec.bore_error_mm/2:
        raise ValueError("wall loss must cover the bore radius increase")
    # The series search tests the widest channel once per bore, then narrows
    # only the first viable bore. Bound extra work independently of drawing.
    if len(rows)*len(uses)*(2+len(spec.bore_series_mm)+len(spec.width_series_mm)) > 8192:
        return dict(result, reason="split_exchange_seat_search")
    for index, timing in enumerate(rows):
        models = timing["models"]
        problems = []
        row = dict(index=index, models=models, requested=models == uses, issues=problems,
                   pending=timing.get("pending", {}), result_timing=timing.get("result_timing"))
        result["trials"].append(row)
        if timing.get("reason"):
            problems.append(timing["reason"])
            continue
        budget = timing["result_timing"]
        if timing["pitch_margin_ms"] < 0:
            problems.append("cycle_exceeded")
        if budget["result_margin_ms"] < 0:
            problems.append("result_deadline_missed")
        if timing["timing_changed"]:
            problems.append("reallocate_with_revised_cases")
        pairs = [(u, axes[u.occurrence][models[u.occurrence]]) for u in spec.uses]
        if any(neck is None for _, neck in pairs):
            problems.append("unknown_neck")
            continue
        window = row["pilot_window"] = _pilot_window(spec, pairs)
        if not window["series_mm"]:
            problems.append("disjoint_pilot_limits" if window["overlap_mm"] < 0 else "no_bore_in_series")
            continue
        probe = {}
        try:
            fitted = _resize(request, spec, pairs, probe, allow_relief=False)
        except ValueError as exc:
            problems.append("seat_parameters_incompatible")
            row["detail"] = str(exc)
            continue
        if not fitted:
            problems.append("no_common_fit")
            row["limit_trial"] = next(t for t in probe["trials"]
                                      if t["guide_diameter_mm"] == window["series_mm"][0])
            continue
        minimum = (_d(fitted.guide_diameter_mm)/2 + _d(fitted.required_guide_wall_mm)
                   + _d(fitted.wall_loss_mm))
        longest = max(_d(b.nose_mm or fitted.nose_mm) for b in fitted.choices)
        row.update(guide_diameter_mm=fitted.guide_diameter_mm, channel_width_mm=fitted.channel_width_mm,
                   minimum_nose_mm=float(minimum), max_trial_nose_mm=float(longest),
                   extension=probe.get("extension"))
        if longest < minimum:
            problems.append("front_wall_shortfall")
    return result


def design_actuator_seat(request, spec, allocation, design):
    """A geometric trial is allowed with explicit assumptions, never a release."""
    if not allocation or allocation.get("request_sha256") != spec.request_sha256:
        raise ValueError("missing or mismatched allocation replay")
    result = dict(request_sha256=spec.request_sha256, binding_sha256=_digest(spec), basis=spec.basis,
                  seat_request_sha256=_digest(request), uses=[u.model_dump() for u in spec.uses],
                  issues=[], selected=None, actuator_reviews=[])
    blocked = dict(status="hold", trial_index=None, options=[], drive=result,
                   production_release=False, motion_authorized=False, purchase_authorized=False)
    comparison = _compare_exchanges(request, spec, allocation)
    if comparison is not None:
        result["exchange_screen"] = comparison
    if allocation["issues"]:
        result["issues"].append(dict(reason="station", details=allocation["issues"]))
        return blocked
    if not request.required_guide_wall_mm or request.floor_mm <= spec.floor_error_mm:
        raise ValueError("require a guide wall limit and positive minimum floor thickness")
    if request.wall_loss_mm < spec.bore_error_mm/2:
        raise ValueError("wall loss must cover the bore radius increase")
    if request.backing_layout and request.backing_layout.expected_rows != len(spec.uses):
        raise ValueError("account for every seat on the backing")
    axes = {axis.occurrence: axis for axis in spec.station.allocation.actuators}
    pairs, stations = [], set()
    for use in spec.uses:
        axis = axes.get(use.occurrence)
        model = next((m for m in axis.candidates if m.model == use.model), None) if axis else None
        if not model:
            raise ValueError("unknown actuator occurrence or model")
        record = allocation["actuators"][use.occurrence]
        stations.add(record["station"])
        row = next(c for c in record["candidates"] if c["model"] == use.model)
        pending = {"missing_evidence", "retention_unverified"}
        result["actuator_reviews"].append(dict(occurrence=use.occurrence, model=use.model, evidence=axis.evidence,
                                               issues=row["issues"], missing=row.get("missing", []),
                                               pending=record["pending"]))
        problems = [k for k in row["issues"] if k not in pending]
        if not model.neck:
            problems.append("unknown_neck")
        if row["stroke_margin_mm"] is None:
            problems.append("unknown_stroke")
        if problems:
            result["issues"].append(dict(occurrence=use.occurrence, reason="actuator", details=problems))
        pairs.append((use, model.neck))
    if len(stations) != 1:
        raise ValueError("cannot infer a shared backing across stations")
    result["station"] = stations.pop()
    if result["issues"]:
        return blocked
    hosts = _hosts(request, pairs)
    fitted = _resize(request, spec, pairs, result)
    if not fitted:
        result["issues"].append(dict(reason="no_common_fit"))
        return blocked
    report = design(fitted)
    if "relief" in result:
        report["pending"].extend(["reprice_revised_channel", "recheck_slot_root_and_mounting_row"])
        result["relief"]["seat_trial_index"] = report.get("trial_index")
        result["relief"]["seat_failures"] = [row["failures"] for row in report["options"]]
    result["resolved_seat_sha256"] = _digest(fitted)
    for ref, reg in zip(fitted.installations, report.get("registrations", []), strict=True):
        host = ref.fitting_orientation.host_path
        neck = hosts[ref.assembly_sha256, host]
        bodies = [b for b in reg["inventory"].values() if b["path"] == host]
        if not bodies or any(b["proxy"] or b["native_sha256"] != neck.native_sha256
                             or b["configuration"] != neck.configuration for b in bodies):
            raise ValueError("selected actuator has no matching installed solid")
    report.update(drive=result, motion_authorized=False)
    report["pending"].extend(["actuator_safety_and_timing", "neck_source_and_locknut", "shoulder_bearing_and_tilt"])
    if not hosts:
        report["pending"].append("actuator_solids_not_registered")
    return report
