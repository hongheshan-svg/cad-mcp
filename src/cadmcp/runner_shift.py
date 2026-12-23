"""Screen a common -Y shift of a carriage and its four counterbores.

The plate's local Y is the guide's world Y. The actuator, stops, side
drills, plate and a central perpendicular rail stay fixed. Only the
carriage and its hole grid move. No nominal result releases the design.
"""
from fractions import Fraction
import math

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import rules
from .cross_drill import check_cross_drill
from .guided_axis import GuidedAxis, plan_guided_axis
from .ir import PartSpec
from .ir.resolve import resolve_part
from .catalogs.runner import RunnerCatalog, compare_end_margins, guide_limits, reconcile_catalog
from .runner_readback import RunnerReadback, RunnerTrialReadback, measure_station, measure_trial
from .runner_screw import RunnerScrew, screen_runner_screw


class SeatOptions(BaseModel):
    """Trial envelopes supplied by the caller, never inferred from a thread designation."""
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always")
    basis: str = Field(pattern=r"\S")
    screw: RunnerScrew | None = None
    smaller_diameters_mm: list[float] = Field(min_length=1, max_length=12)
    diameter_bound_mm: float = Field(ge=0, le=1e6)
    head_max_mm: float = Field(gt=0, le=1e6)
    tool_max_mm: float = Field(gt=0, le=1e6)
    eccentricity_mm: float = Field(ge=0, le=1e6)
    min_radial_gap_mm: float = Field(gt=0, le=1e6)


class RunnerShift(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False,
                              str_strip_whitespace=True, revalidate_instances="always")
    axis: GuidedAxis
    seat_options: SeatOptions | None = None
    catalog: RunnerCatalog | None = None
    readbacks: dict[str, RunnerReadback] | None = None
    trial_readbacks: dict[str, RunnerTrialReadback] | None = None
    station: str = Field(default="primary", min_length=1)
    shared_axes: dict[str, GuidedAxis] = Field(default_factory=dict)
    trial_name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")
    trial_part_no: str = Field(pattern=r"^TEST-[A-Za-z0-9_-]+$")
    trial_title: str = Field(min_length=1)
    mounts: str = Field(min_length=1)
    side_taps: str = Field(min_length=1)
    rail_width_mm: float = Field(gt=0, le=1e6)
    min_wall_mm: float = Field(gt=0, le=1e6)
    min_rail_gap_mm: float = Field(ge=0, le=1e6)
    min_end_margin_mm: float = Field(ge=0, le=1e6)
    step_mm: float = Field(gt=0, le=1e6)
    max_shift_mm: float = Field(gt=0, le=1e6)
    relative_position_bound_mm: float = Field(0, ge=0, le=1e6)

    @field_validator("shared_axes", mode="before")
    @classmethod
    def check_names(cls, value):
        if isinstance(value, dict) and any(not isinstance(key, str) or key != key.strip() for key in value):
            raise ValueError("station keys must be strings without surrounding whitespace")
        return value

    @model_validator(mode="after")
    def check_frame(self):
        names = [self.station, *self.shared_axes]
        if any(not name.strip() for name in names) or len({n.casefold() for n in names}) != len(names):
            raise ValueError("expected distinct nonempty station names")
        for name, axis in [(self.station, self.axis), *self.shared_axes.items()]:
            if axis.axis != "Y" or axis.required_offsets_mm is None:
                raise ValueError(f"{name}: expected Y guide with an explicit travel requirement")
        if not self.step_mm <= self.max_shift_mm <= 100 * self.step_mm:
            raise ValueError("expected 1 to 100 shift steps")
        return self


def _number(value):
    return Fraction(str(value))


def _holes(plate, request):
    seats, = [h for h in plate.holes if h.name == request.mounts]
    taps, = [h for h in plate.holes if h.name == request.side_taps]
    if not (seats.face == "top" and seats.cbore and seats.through and len(seats.instances) == 4
            and not seats.slot and not seats.plate_box and taps.face == "back"
            and taps.type == "tapped" and not taps.through and taps.thread_depth
            and taps.drill_point_depth and len(taps.instances) == 2):
        raise ValueError("expected four top counterbores and two blind tapped holes entering from +Y")
    return seats, taps


def _walls(seats, taps, shift, bound, max_diameter=None):
    # Reducing both absolute offsets bounds relative planar position error
    # independently. Do not credit the axial clearance below the recess for
    # the through hole: check the full through cylinder as well.
    diameter, depth = seats.cbore
    if max_diameter is not None:
        diameter = max_diameter
    point = math.degrees(2*math.atan(taps.drill / (2*taps.drill_point_depth)))
    results = []
    for side in taps.instances:
        for face in seats.instances:
            a = side.xyz[1] - face.xyz[1] + shift
            b = abs(side.xyz[0] - face.xyz[0])
            if a <= bound:
                raise ValueError("counterbore too close to the side entry plane")
            top = face.xyz[2] - side.xyz[2]
            for label, dia, floor in (("seat", diameter, top-depth), ("through", seats.drill, top-seats.depth)):
                gap = check_cross_drill(a_mm=a-bound, b_mm=max(0., b-bound), floor_mm=floor,
                                        top_mm=top, top_diameter_mm=dia, drill_diameter_mm=taps.drill,
                                        drill_depth_mm=taps.depth, point_angle_deg=point,
                                        thread_diameter_mm=taps.nominal, thread_depth_mm=taps.thread_depth)
                results.append(dict(side=side.index, mount=face.index, feature=label, **gap))
    return min(results, key=lambda r: r["gap_mm"])


def _motion(axes, shift):
    reports = {}
    for name, axis in axes.items():
        carriage = [float(_number(v) - shift) for v in axis.carriage_mm]
        reports[name] = plan_guided_axis(axis.model_copy(update={"carriage_mm": carriage}))
    return reports


def plan_runner_shift(part: PartSpec, request: RunnerShift | dict) -> dict:
    """Prefer the original seat, then the largest admissible alternative and smallest shift."""
    req = RunnerShift.model_validate(request)
    original = resolve_part(part)
    seats, taps = _holes(original, req)
    evidence = {}
    if req.readbacks is not None:
        axes = {req.station: req.axis, **req.shared_axes}
        if set(req.readbacks) != set(axes) or original.base_type != "extrude" or original.profile.shape != "rect":
            raise ValueError("expected rectangular plate and baseline readbacks for every station")
        for name, axis in axes.items():
            evidence[name] = measure_station(req.readbacks[name], axis, original, seats)
    result = _screen_catalog(part, req, original, seats, taps)
    if evidence:
        result["baseline_readbacks"] = evidence
    if req.trial_readbacks is not None:
        if not result["selected"]:
            raise ValueError("trial readback requires a selected change")
        trial = resolve_part(PartSpec.model_validate(result["selected"]["part"]))
        trial_seats, _ = _holes(trial, req)
        result["trial_interfaces"] = measure_trial(req, result["selected"], trial, trial_seats, evidence)
    return result


def _screen_catalog(part, req, original, seats, taps):
    if req.catalog is None:
        return _choose(part, req, original, seats, taps)
    screened, comparison = reconcile_catalog(req, seats)
    result = _choose(part, screened, original, seats, taps)
    if result["selected"] or result["unchanged"]:
        shift = -_number(result["selected"]["runner_delta_mm"][1]) if result["selected"] else Fraction(0)
        compare_end_margins(comparison, req, shift)
    if any(row["different"] for row in comparison["stations"].values()):
        result["pending"].append("carriage_envelope_discrepancy")
    result["catalog_check"] = comparison
    return result


def _choose(part, req, original, seats, taps):
    options = req.seat_options
    current = seats.cbore[0]
    if options is None:
        return _grid(part, req, original, seats, taps, current, _number(current))
    sizes = options.smaller_diameters_mm
    if len(set(sizes)) != len(sizes) or any(not seats.drill < d < current for d in sizes):
        raise ValueError("expected distinct smaller counterbores larger than the through drill")
    delta = _number(options.diameter_bound_mm)
    envelope = _number(max(options.head_max_mm, options.tool_max_mm))
    trials = []
    result = None
    for diameter in [current, *sorted(sizes, reverse=True)]:
        low, high = _number(diameter)-delta, _number(diameter)+delta
        gap = (low-envelope)/2 - _number(options.eccentricity_mm)
        row = dict(diameter_mm=diameter, radial_gap_mm=float(gap), max_diameter_mm=float(high))
        trials.append(row)
        if low <= _number(seats.drill) or gap < _number(options.min_radial_gap_mm):
            row["rejected"] = "seat_fit"
            continue
        report = _grid(part, req, original, seats, taps, diameter, high)
        row["grid_limits"] = report["grid_limits"]
        if options.screw:
            row["screw_checks"] = [dict(shift_mm=c["shift_mm"], **c["screw_check"])
                                   for c in report["candidates"] if "screw_check" in c]
        if report["unchanged"] or report["selected"]:
            row["rejected"] = None
            result = report
            break
        row["rejected"] = "grid"
    if result is None:
        result = dict(status="hold", production_release=False, unchanged=False, selected=None,
                      candidates=[], grid_limits=None, station_motion={}, motion_issues={},
                      baseline_wall=_walls(seats, taps, 0., 0.), pending=["revise_interface"])
    result["seat_trials"] = trials
    result["seat_assumptions"] = options.model_dump(mode="json", exclude_none=True)
    result["pending"].extend(["head_and_tool_envelope", "seat_tolerance_and_bearing"])
    return result


def _grid(part, req, original, seats, taps, diameter, max_diameter, *, wall_check=None):
    mount, = [f for f in part.features if f.name == req.mounts]
    pattern = getattr(mount, "pattern", None)
    if (not pattern or pattern.kind != "grid" or "runnershift" in {k.casefold() for k in part.parameters}
            or part.base.type != "extrude" or part.base.profile.shape != "rect" or part.category != "machined"):
        raise ValueError("expected a rectangular extrusion and unmodified mounting grid")
    ys = sorted(set(i.xyz[1] for i in seats.instances))
    if len(ys) != 2 or not ys[0] < 0 < ys[1]:
        raise ValueError("expected two rows straddling the central rail")
    axes = {req.station: req.axis, **req.shared_axes}
    limits = {name: guide_limits(axis) for name, axis in axes.items()}
    motion = {}
    bound = _number(req.relative_position_bound_mm)
    radius = (_number(req.rail_width_mm) + max_diameter)/2
    nominal = _walls(seats, taps, 0., 0.)
    prior = rules.check_part(original)
    candidates = []
    selected = None
    unchanged = False
    step = _number(req.step_mm)
    for i in range(_number(req.max_shift_mm)//step + 1):
        shift = step*i
        gap = min(_number(ys[1])-shift, shift-_number(ys[0]))-radius-bound
        margins = {name: (low-shift-bound, high+shift-bound) for name, (low, high) in limits.items()}
        blocked = [name for name, pair in margins.items() if min(pair) < _number(req.min_end_margin_mm)]
        reasons = []
        if gap < _number(req.min_rail_gap_mm):
            reasons.append("central_rail")
        if blocked:
            reasons.append("guide_ends")
        wall = (wall_check(float(shift)) if wall_check else
                _walls(seats, taps, float(shift), float(bound), float(max_diameter)))
        if wall["status"] != "separated" or wall["gap_mm"] < req.min_wall_mm:
            reasons.append("wall")
        candidates.append(dict(shift_mm=float(shift), rail_gap_mm=float(gap),
                               end_margins_mm=list(map(float, margins[req.station])),
                               station_end_margins_mm={k: list(map(float, v)) for k, v in margins.items()},
                               blocked_stations=blocked, wall_mm=wall["gap_mm"], rejected=reasons))
        if reasons or selected is not None or unchanged:
            continue
        if req.seat_options and req.seat_options.screw:
            check = screen_runner_screw(original, seats, shift, max_diameter, req.seat_options, bound)
            candidates[-1]["screw_check"] = check
            if check["failures"]:
                reasons.append("screw")
                continue
        if not shift and diameter == seats.cbore[0]:
            motion = _motion(axes, shift)
            unchanged = True
            continue
        trial = part.model_copy(deep=True)
        trial.name, trial.part_no, trial.title = req.trial_name, req.trial_part_no, req.trial_title
        if trial.name.casefold() == part.name.casefold() or trial.part_no.casefold() == part.part_no.casefold():
            raise ValueError("trial identity collides with original")
        trial.parameters["RunnerShift"] = float(shift)
        group, = [f for f in trial.features if f.name == req.mounts]
        x, y = pattern.origin
        group.pattern.origin = (x, f"{y}-RunnerShift")
        if diameter != seats.cbore[0]:
            if not group.counterbore or group.counterbore.intermediate:
                raise ValueError("resizing requires an explicit single counterbore")
            parameter = group.counterbore.diameter
            group.counterbore.diameter = diameter
            if parameter in trial.parameters:
                expected = resolve_part(trial)
                group.counterbore.diameter = parameter
                trial.parameters[parameter] = diameter
                expected.parameters[parameter] = diameter
                if resolve_part(trial) != expected:
                    raise ValueError("counterbore diameter drives other geometry")
        resolved = resolve_part(trial)
        revised, fixed = _holes(resolved, req)
        if revised.cbore != (diameter, seats.cbore[1]) or revised.drill != seats.drill:
            raise ValueError("unexpected counterbore or through diameter")
        if fixed != taps or any(math.dist(new.xyz, (old.xyz[0], old.xyz[1]-float(shift), old.xyz[2])) > 1e-7
                                for old, new in zip(seats.instances, revised.instances, strict=True)):
            raise ValueError("unexpected change of mounting datums")
        findings = rules.check_part(resolved)
        if not rules.summarize(findings)["passed"] or any(f not in prior for f in findings):
            reasons.append("part_rules")
            continue
        motion = _motion(axes, shift)
        selected = dict(part=trial.model_dump(mode="json"), runner_delta_mm=[0., -float(shift), 0.],
                        seat_diameter_mm=diameter, wall=wall, axis=motion[req.station], findings=findings,
                        projected_tangency=gap == 0)
    supported = [c for c in candidates if not {"central_rail", "guide_ends"}.intersection(c["rejected"])]
    best = max(supported, key=lambda c: c["wall_mm"], default=None)
    grid = dict(first_wall_pass_mm=next((c["shift_mm"] for c in candidates if "wall" not in c["rejected"]), None),
                max_supported_shift_mm=supported[-1]["shift_mm"] if supported else None,
                best_supported_wall_mm=best["wall_mm"] if best else None,
                best_wall_shift_mm=best["shift_mm"] if best else None)
    return dict(status="hold", production_release=False, baseline_wall=nominal, grid_limits=grid,
                candidates=candidates, selected=selected, unchanged=unchanged, station_motion=motion,
                motion_issues={name: r["issues"] for name, r in motion.items() if r["issues"]},
                pending=["supply_limits", "side_wall", "fasteners_and_tools", "stops_and_motion",
                         "native_reassembly", "loads_and_life"])
