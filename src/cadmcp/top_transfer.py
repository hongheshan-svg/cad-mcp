"""Reorient a lifted cup assembly between registered feed and pre-seat frames."""
import math
from types import SimpleNamespace

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.assembly_resolve import apply, invert_rigid, matmul, same_frame, translate
from .ir.common import Strict
from .jaw_pickup import Length
from .learn.step_pair import _bounds, _mounted
from .learn.translation import check_translation
from .pivot_sweep import swept_box, transform
from .top_rotary_load import TurnDuty
from .top_station import FeedStation, changed_target, extraction, limits


class FeedTurn(Strict):
    basis: Label = Field(description="登记终点作为供料位，从该处沿气爪 +X 抬升，绕试板中心转正，直移至落座位上方")
    receiver: Label = Field(description="试装的单实体已装件键，独立于载具。固定使用同一工序场景")
    stop_above_mm: Length = Field(description="带件下降终点相对登记落座位置的 +X 偏移，不含最后接触段")
    levels_mm: list[Length] = Field(min_length=1, max_length=8,
        description="相对落座位的 +X 横移高度，严格递增。逐档核对抬升、转向、横移及下降")
    resolution_mm: float = Field(strict=True, ge=.0001, le=1, allow_inf_nan=False,
                                 description="刚性首触区间的最大宽度，不代表可用工艺公差")

    station: FeedStation | None = None
    turn_duty: TurnDuty | None = None

    @model_validator(mode="after")
    def levels(self):
        if self.levels_mm != sorted(set(self.levels_mm)) or self.levels_mm[0] <= self.stop_above_mm:
            raise ValueError("use distinct increasing transfer levels above the pre-seat stop")
        return self


def _turn(moving, fixed, pivot, angle, limit, budget):
    from .learn.pivot_sweep import _pair

    group = SimpleNamespace(name="head", turn_deg=angle, pivot_mm=pivot)
    groups = {k: group for k in moving}
    # Separate namespaces even when a fixture happens to be called Plate.
    obstacles = {"fixed:"+k: v for k, v in fixed.items()}
    src = {**moving, **obstacles}
    boxes = {k: _bounds(v) for k, v in src.items()}
    envelopes = {k: swept_box(boxes[k], 0, pivot, (0., angle)) if k in moving else (boxes[k], 0.)
                 for k in boxes}
    rows, remaining = [], [budget]
    for key in moving:
        for other in obstacles:
            pair = _pair((key, other), groups, 0, src, boxes, envelopes, limit, budget, remaining)
            rows.append(pair)
            if pair["status"] != "bounded_clear":
                status = "unresolved" if pair["status"] == "unresolved" else "blocked"
                return dict(status=status, witness=pair, pairs=rows)
    return dict(status="clear", pairs=rows, lower_bound_mm=min(p["lower_bound_mm"] for p in rows))


def _placed(shapes, pose):
    return {k: _mounted(v, pose[:3], copy=False) for k, v in shapes.items()}


def _contact(q, work, receiver):
    from .pickup_closure import overlap_record
    from .product_closure import _approach

    study = SimpleNamespace(separation_axis="+X", resolution_mm=q.resolution_mm)
    contact = _approach(work, receiver, study)
    guard = contact["numerical_guard_mm"]
    saved = overlap_record(work, receiver, guard)
    result = dict(first_contact=contact, saved=saved, receiver=q.receiver, process_verified=False)
    if contact["status"] == "bracketed" and saved["matched"]:
        lo, hi = contact["first_contact_offset_mm"]
        result["stop_to_first_mm"] = [q.stop_above_mm-hi, q.stop_above_mm-lo]
    return result


def plan_feed(q, route, initial, seat, moving, fixed):
    """Take the delivery pose from the saved assembly, never from nominal offsets."""
    target = route.destination.drive_from_product_mm
    contact = _contact(q, moving["Product"], fixed[q.receiver])
    report = _path(q, route, initial, seat, moving, fixed, target, contact)
    if q.station and q.station.change:
        change = q.station.change
        props = dict(fixed)
        for key, delta in change.proxy_shifts_mm.items():
            name = "proxy:"+key
            props[name] = _mounted(fixed[name], translate(*delta)[:3])
        revised = changed_target(change, route.destination, initial)
        proposal = _path(q, route, initial, seat, moving, props, revised, contact)
        proposal["scope"] = "proposed_feed_to_preseat_only"
        report["proposed_feed"] = proposal
    return report


def _path(q, route, initial, seat, moving, fixed, target, contact):
    feed = matmul(target, invert_rigid(initial))
    center = apply(seat, [0., 0., 0.])
    start = apply(feed, center)
    limit = route.clearance_mm+route.error_mm
    result = dict(scope="registered_feed_to_preseat_only", basis=q.model_dump(mode="json"),
                  drive_from_product_at_feed_mm=target,
                  required_mm=limit, feed_from_seated_mm=feed, plate_at_feed_mm=start,
                  plate_at_seat_mm=center, closure=contact, trials=[], status="unresolved",
                  motion_authorized=False, production_release=False, process_verified=False,
                  pending=["final_contact", "machine_and_cables", "cup_retention", "support", "dynamics"])
    angle = math.degrees(math.atan2(feed[1][2], feed[1][1]))
    # A turn about +X must recover the complete registered pose, not just the datum.
    spin = transform(0, start, angle)+[[0., 0., 0., 1.]]
    delta = [b-a for a, b in zip(start, center, strict=True)]
    restored = matmul(translate(*delta), matmul(spin, target))
    if not same_frame(restored, initial, tol=1e-8):
        return dict(result, reason="requires_non_axial_rotation")
    result.update(nominal_turn_deg=angle, recovered_product_mm=restored)
    feed_solids = _placed(moving, feed)
    if q.station and q.station.proxies and q.levels_mm[-1]+delta[0] > 0:
        result["source_extraction"] = extraction(feed_solids["Product"], fixed, q.station, q.levels_mm[-1]+delta[0])
    budget = route.checks_per_path
    descent = (q.stop_above_mm, 0., 0.)
    zero = (0., 0., 0.)
    for level in q.levels_mm:
        rise = level+delta[0]
        if rise <= 0:
            result["trials"].append(dict(level_mm=level, status="blocked", reason="below_feed"))
            continue
        pivot = (start[0]+rise, *start[1:])
        lifted = (rise, 0., 0.)
        turned = (level, -delta[1], -delta[2])
        above = (level, 0., 0.)
        stages = dict(lift=check_translation(feed_solids, fixed, [zero, lifted], limit, budget))
        turn = angle
        if (q.station and q.station.turn_limits_deg and abs(turn) == 180.
                and not q.station.turn_limits_deg[0] <= turn <= q.station.turn_limits_deg[1]
                and q.station.turn_limits_deg[0] <= -turn <= q.station.turn_limits_deg[1]):
            turn = -turn
        alternatives = []
        if angle:
            raised = _placed(feed_solids, translate(*lifted))
            stages["turn"] = _turn(raised, fixed, pivot, turn, limit, budget)
            # At a half-turn either direction reaches exactly the same frame.
            # A failure of both proves blockage only if both paths were resolved.
            if abs(angle) == 180. and stages["turn"]["status"] != "clear":
                other = _turn(raised, fixed, pivot, -turn, limit, budget)
                if other["status"] != "blocked":
                    turn = -turn
                    other, stages["turn"] = stages["turn"], other
                alternatives.append(dict(turn_deg=-turn, sweep=other))
        stages["transfer"] = check_translation(moving, fixed, [turned, above], limit, budget)
        stages["lower"] = check_translation(moving, fixed, [above, descent], limit, budget)
        values = {v["status"] for v in stages.values()}
        state = next(k for k in ("blocked", "unresolved", "clear") if k in values)
        trial = dict(level_mm=level, rise_mm=rise, pivot_mm=pivot, turn_deg=turn, status=state,
                     stages=stages, alternate_turns=alternatives,
                     from_seated_mm=dict(lifted=matmul(translate(*lifted), feed), turned=translate(*turned),
                                         above=translate(*above), stopped=translate(*descent)))
        if q.station:
            trial["axis_review"] = limits(q.station, route.mechanism, [-x for x in delta], level,
                                          q.stop_above_mm, turn)
            if all(stage["status"] == "clear" for k, stage in stages.items() if k != "lift"):
                result.setdefault("first_clear_after_lift_mm", level)
            # Geometric feasibility does not imply that an indexed cylinder
            # can stop there. Keep searching when only the first test passed.
            checks = {state, trial["axis_review"]["status"]}
            trial["station_status"] = next(k for k in ("blocked", "unresolved", "within_declared_limits")
                                           if k in checks)
        result["trials"].append(trial)
        if state == "clear":
            result.setdefault("first_clear_level_mm", level)
            if not q.station or trial["station_status"] == "within_declared_limits":
                result["status"] = "preseat_geometry_only"
                if q.station:
                    result["first_within_limits_mm"] = level
                break
    else:
        if all(t.get("station_status", t["status"]) == "blocked" for t in result["trials"]):
            result["status"] = "blocked"
    return result
