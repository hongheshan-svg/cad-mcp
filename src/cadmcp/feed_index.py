"""Index one part away from a queued line, with two axial stop-pin envelopes."""
import base64
from hashlib import sha256
from itertools import combinations

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.assembly_resolve import translate
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .learn.step_pair import _bounds, _common, _mounted
from .learn.translation import _gap, check_translation
from .top_station import FeedProxy


class PinPair(Strict):
    diameter_mm: Length
    half_pitch_mm: Length
    z_mm: Coordinate = Field(description="两挡销中心所在送料坐标")


class FeedIndex(Strict):
    basis: Label = Field(description="首件独立驱动、限位、安装、误差和运动顺序的依据")
    platform: FeedProxy
    stop: FeedProxy
    sensor: FeedProxy
    stop_shift_mm: Coordinate = Field(description="改装端挡相对登记位置沿 Z 的位移")
    sensor_shift_mm: Coordinate = Field(description="改装传感器相对登记位置沿 Z 的总位移")
    pins: list[PinPair] = Field(min_length=1, max_length=8)
    pin_tip_x_mm: Coordinate
    pin_length_mm: Length
    retract_mm: Length = Field(description="沿 +X 收起距离")
    pin_error_mm: Length = Field(description="挡销相对各件的径向及轴向误差上限，包含位置与尺寸")
    running_gap_mm: Length = Field(description="挡销插入、首件对挡销和周边固定件的最小净距")
    max_follow_mm: Length = Field(description="容许紧邻后件沿 +Z 跟进的极限试探量")
    axial_error_mm: Length = Field(description="另留首件前移不足与后件轴向位置误差合计")
    refill_pitch_mm: Length = Field(description="首件取走后直线补料的名义节距")
    advances_mm: list[Length] = Field(min_length=1, max_length=5, description="首件独立沿 +Z 平移后抬起的候选行程")

    @model_validator(mode="after")
    def limits(self):
        e = self.pin_error_mm
        if (self.pin_length_mm <= 2*e or any(p.diameter_mm <= 2*e or
                2*p.half_pitch_mm <= p.diameter_mm+2*e+self.running_gap_mm for p in self.pins)):
            raise ValueError("require separate pins with positive guaranteed material")
        if (len(set(self.advances_mm)) != len(self.advances_mm) or
                len({(p.diameter_mm, p.half_pitch_mm, p.z_mm) for p in self.pins}) != len(self.pins)):
            raise ValueError("expected distinct pin and travel trials")
        return self


def _move(shape, z):
    return _mounted(shape, translate(0., 0., z)[:3], copy=False)


def _pins(q, p, y, error=0., stroke=0.):
    from .learn.step_access import _cylinder

    return {name: _cylinder((q.pin_tip_x_mm, y+sign*p.half_pitch_mm, p.z_mm),
                            (1., 0., 0.), p.diameter_mm/2+error, -error,
                            q.pin_length_mm+stroke+error)
            for name, sign in (("PinL", -1), ("PinR", 1))}


def _pin_trial(q, p, y, objects):
    # During insertion the entire swept solid is a single longer cylinder.
    # Erode radius AND ends independently for the positive stop witness.
    sweep = _pins(q, p, y, q.pin_error_mm, q.retract_mm)
    core = _pins(q, p, y, -q.pin_error_mm)
    nearest = {key: min(_gap(s, body) for s in sweep.values()) for key, body in objects.items()}
    probe = _move(objects["Rear"], q.max_follow_mm)
    witness = {key: _common(s, probe) for key, s in core.items()}
    issues = []
    if min(nearest.values()) <= q.running_gap_mm+1e-6:
        issues.append("insertion")
    if min(witness.values()) <= 1e-6:
        issues.append("unproven_restraint")
    return dict(pin=p.model_dump(mode="json"), insertion_gaps_mm=nearest,
                probe_overlap_mm3=witness, issues=issues)


def _scene(models, *, preserve_first=None):
    from .learn.bench_export import _roundtrip
    from .learn.step_change import _difference

    saved, data = _roundtrip(models, preserve_first=preserve_first)
    if any(not _difference(shape, saved[k])["same_solid"] for k, shape in models.items()):
        raise ValueError("indexed scene changed on STEP readback")
    return dict(sha256=sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                bounds_mm={k: _bounds(v) for k, v in saved.items()}, solid_count=len(saved), readback=True)


def _path(shape, obstacles, advance, lift, clearance):
    return check_translation({"Product": shape}, obstacles,
                             [(0., 0., 0.), (0., 0., advance), (lift, 0., advance)], clearance, 120)


def _refill(seat, objects, pins):
    """Compare the registered neighbor and a copy of the product at one upstream pitch."""
    from .learn.contact_sweep import contact_sweep
    from .learn.feed_bearing import inspect_bearing
    from .learn.tripod import _centroid

    q = seat.indexing
    pitch = q.refill_pitch_mm
    obstacles = {k: objects[k] for k in ("Sensor", "Stand", "Stop")}
    obstacles.update({k: _mounted(v, translate(q.retract_mm, 0., 0.)[:3], copy=False)
                      for k, v in pins.items()})
    cases = {}
    for name, initial in (("registered_rear", objects["Rear"]),
                          ("repeated_product", _move(objects["Product"], -pitch))):
        end = _move(initial, pitch)
        issues = []
        row = cases[name] = dict(issues=issues)
        for key in ("Track", "Plate"):
            check = contact_sweep(objects[key], initial, (0., 0., -pitch), curve_budget=128)
            row[key] = check
            if check["status"] not in {"no_nominal_overlap", "box_separated"}:
                issues.append(key)
        row["fixtures"] = check_translation({"Incoming": initial}, obstacles,
                                            [(0., 0., 0.), (0., 0., pitch)], q.running_gap_mm, 96)
        if row["fixtures"]["status"] != "clear":
            issues.append("fixtures")
        for key, body in (("Track", initial), ("Plate", end)):
            bearing = inspect_bearing(body, objects[key], _centroid(body), seat.center_error_yz_mm)
            row[key+"_bearing"] = bearing
            if not bearing["supported"] or bearing["area_mm2"] < seat.min_area_mm2:
                issues.append(key+"_bearing")
    return dict(cases=cases, status="hold", continuous_support_verified=False,
                scope="one_incoming_piece_only_pins_retracted", motion_authorized=False)


def _matched_transfer(seat, objects, core, advance):
    """Replace the track with a second seat, using the product at both positions."""
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS_Compound

    from .learn.contact_sweep import contact_sweep
    from .learn.feed_advance import _common_support
    from .learn.tripod import _centroid

    q = seat.indexing
    pitch = q.refill_pitch_mm
    x, y, _ = seat.support_center_mm
    shift = seat.length_mm+q.running_gap_mm
    rail = _move(objects["Plate"], -shift)
    incoming = _move(objects["Product"], -pitch)
    moving = {k: objects[k] for k in ("Plate", "Stand", "Stop", "Sensor", "Product")}
    moving.update(Rear=incoming, Track=rail)
    result = dict(scope="two_identical_seats_and_registered_product_only",
                  status="hold", motion_authorized=False, seam_mm=q.running_gap_mm,
                  shift_mm=shift, issues=[], continuous_support_verified=False,
                  pending=["rail_mount", "lateral_guide", "upper_retention", "full_queue_and_drive"])
    issues = result["issues"]
    # A different product radius can defeat a pin which stopped the proxy.
    # Re-check every candidate and both paths before recording a replacement.
    trials = result["gates"] = []
    for candidate in q.pins:
        trial = _pin_trial(q, candidate, y, moving)
        trials.append(trial)
        if trial["issues"]:
            continue
        envelope = _pins(q, candidate, y, q.pin_error_mm)
        open_pins = {k: _mounted(v, translate(q.retract_mm, 0., 0.)[:3], copy=False)
                     for k, v in envelope.items()}
        trial["lift"] = _path(objects["Product"], envelope, advance, seat.lift_mm, q.running_gap_mm)
        trial["refill"] = check_translation({"Incoming": incoming}, open_pins,
                                             [(0., 0., 0.), (0., 0., pitch)], q.running_gap_mm, 96)
        if any(trial[k]["status"] != "clear" for k in ("lift", "refill")):
            trial["issues"].append("pin_path")
    choices = [i for i, v in enumerate(trials) if not v["issues"]]
    if choices:
        result["gate_index"] = max(choices, key=lambda j: min(trials[j]["insertion_gaps_mm"].values()))
    else:
        issues.append("repeat_pin")
    if _common(rail, objects["Stand"]):
        issues.append("rail_mount")
    trial_gap = _bounds(objects["Product"])[0][2]-_bounds(incoming)[1][2]
    result["initial_gap_mm"] = trial_gap
    result["lift_gap_lower_mm"] = trial_gap+advance-q.max_follow_mm-q.axial_error_mm
    if result["lift_gap_lower_mm"] <= seat.queue_gap_mm+1e-6:
        issues.append("lift_gap")
    if trial_gap < -1e-6:
        issues.append("pitch")
    checks = result["sweeps"] = {}
    for key in ("Plate", "Track", "Stand", "Stop", "Sensor"):
        checks[key] = contact_sweep(moving[key], incoming, (0., 0., -pitch), curve_budget=96)
        if checks[key]["status"] not in {"no_nominal_overlap", "box_separated"}:
            issues.append(key)
    if any(k in issues for k in ("Plate", "Track")):
        return result
    # Both disjoint cores contain material for every allowed placement.
    # A separate inner bound applies to the entire closed interval, so the
    # contact patches may change between two adjacent intervals.
    carrier, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(carrier)
    for body in (core, _move(core, -shift)):
        builder.Add(carrier, body)
    _, cy, cz = _centroid(incoming)
    intervals = result["intervals"] = []
    for i in range(12):
        a, b = pitch*i/12, pitch*(i+1)/12
        proof = _common_support(_move(incoming, a), carrier, x, b-a,
                                [cy, cz+a], list(seat.center_error_yz_mm))
        intervals.append(dict(start_mm=a, end_mm=b, **proof))
    if all(v["supported"] and v["area_mm2"] >= seat.min_area_mm2 for v in intervals):
        result.update(continuous_support_verified=True,
                      min_area_mm2=min(v["area_mm2"] for v in intervals),
                      min_margin_mm=min(v["margin_mm"] for v in intervals))
    else:
        issues.append("transfer_support")
    if not issues:
        result["layout"] = _scene(dict(moving, **_pins(q, q.pins[result["gate_index"]], y)))
    return result


def inspect_index(seat, bodies, upstream, core, center, placed):
    from .learn.contact_sweep import contact_sweep
    from .learn.feed_advance import inspect_slide
    from .learn.feed_bearing import inspect_bearing
    from .learn.tripod import _centroid

    q = seat.indexing
    _, y, _ = seat.support_center_mm
    platform, stop, sensor = map(placed, (q.platform, q.stop, q.sensor))
    product, plate = bodies["Product"], bodies["Plate"]
    fixed = dict(Stand=platform, Stop=_move(stop, q.stop_shift_mm),
                 Sensor=_move(sensor, q.sensor_shift_mm), Track=bodies["Track"])
    queue = dict(Rear=bodies["Rear"], Following=bodies["Following"])
    queue.update({f"Upstream{i}": part for i, part in enumerate(upstream, 3)})
    objects = dict(**fixed, **queue, Plate=plate, Product=product)
    issues = []
    support = inspect_bearing(plate, platform, _centroid(plate), (0., 0.))
    if not support["supported"]:
        issues.append("seat_on_platform")
    hits = {}
    for (a, left), (b, right) in combinations(objects.items(), 2):
        volume = _common(left, right)
        if volume:
            hits[a+"/"+b] = volume
    if hits:
        issues.append("static_overlap")
    # A queue can close up before the two pins catch the leading follower.
    # Require clearance to the seat through that entire rigid follow interval.
    follow = check_translation(queue, {"Plate": plate}, [(0., 0., 0.), (0., 0., q.max_follow_mm)],
                               q.running_gap_mm, 72)
    if follow["status"] != "clear":
        issues.append("follower_at_seat")
    gates = [_pin_trial(q, p, y, objects) for p in q.pins]
    rows = []
    report = dict(status="hold", issues=issues, platform_bearing=support, static_overlap_mm3=hits,
                  queue_count=len(queue), follow_to_plate=follow, gates=gates, trials=rows,
                  pending=["independent_feed_and_timing", "queue_rotation_and_bypass", "tip_and_sensor_range",
                           "pin_strength_and_loss_of_power", "pin_return_and_refill", "support_fasteners",
                           "stop_attachment", "drive_and_tool_clearance", "full_track", "dynamic_forces"],
                  native_verified=False, production_release=False, motion_authorized=False, jobs=[])
    first_gap = _bounds(product)[0][2]-max(_bounds(v)[1][2] for v in queue.values())
    # No backflow or transverse motion is assumed. Contact while indexing is
    # not ruled out. The lower bound applies only after the full advance.
    if first_gap < -1e-6:
        issues.append("feed_order")
    eligible = [i for i, gate in enumerate(gates) if not gate["issues"]]
    if not eligible:
        issues.append("no_pin_pair")
    clear = {"box_separated", "no_nominal_overlap"}
    for travel in sorted(q.advances_mm):
        end = _move(product, travel)
        gap = first_gap+travel-q.max_follow_mm-q.axial_error_mm
        blocked = []
        row = dict(advance_mm=travel, lift_gap_lower_mm=gap, issues=blocked,
                   original_overlap_mm3={k: _common(end, v) for k, v in (("Stop", stop), ("Sensor", sensor))})
        rows.append(row)
        if gap <= seat.queue_gap_mm+1e-6:
            blocked.append("lift_gap")
        path = row["fixtures"] = _path(product, fixed, travel, seat.lift_mm, q.running_gap_mm)
        if path["status"] != "clear":
            blocked.append("fixtures")
        if issues or blocked:
            continue
        sweeps = row["gate_paths"] = {}
        for i in eligible:
            sweep = _path(product, _pins(q, q.pins[i], y, q.pin_error_mm),
                          travel, seat.lift_mm, q.running_gap_mm)
            sweeps[str(i)] = sweep
        choices = [i for i in eligible if sweeps[str(i)]["status"] == "clear"]
        if not choices:
            blocked.append("pin_path")
            continue
        slide = row["support"] = inspect_slide(product, core, travel, center, seat.center_error_yz_mm)
        row["plate_slide"] = contact_sweep(plate, product, (0., 0., -travel))
        row["plate_lift"] = contact_sweep(plate, end, (-seat.lift_mm, 0., 0.))
        if any(row[k]["status"] not in clear for k in ("plate_slide", "plate_lift")):
            blocked.append("plate_path")
        if not slide["supported"] or slide["area_mm2"] < seat.min_area_mm2:
            blocked.append("slide_support")
        if not blocked and "layout" not in report:
            i = max(choices, key=lambda j: min(gates[j]["insertion_gaps_mm"].values()))
            pins = _pins(q, q.pins[i], y)
            models = dict(objects, Product=end, **pins)
            report.update(trial_index=len(rows)-1, gate_index=i, layout=_scene(models),
                          refill=_refill(seat, objects, _pins(q, q.pins[i], y, q.pin_error_mm)),
                          matched_transfer=_matched_transfer(seat, objects, core, travel))
    return report
