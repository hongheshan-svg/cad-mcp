"""Nominal vertical removal with a stationary backing and independently held pins."""
import math

from ..ir.assembly_resolve import translate
from ..stepped_joint import _numbers
from .backed_joint import _EPS, _gauge, _planes
from .backed_pattern import _replay
from .backed_support import _support_area
from .step_change import _difference
from .step_pair import _bounds, _common, _mounted, _require_solid
from .translation import _box_gap, _distance, check_translation

_ZERO = (0., 0., 0.)


def _paths(moving, proof, diameter, flange, stationary_lift):
    """Bind each registered sweep to the pin actually present at the rear stop."""
    sites = proof.get("sites") if isinstance(proof, dict) else None
    if (not isinstance(sites, (list, tuple)) or not 1 <= len(sites) <= 64
            or not all(proof.get(k) is True for k in ("passed", "backing_verified", "extraction_path_checked"))):
        raise ValueError("expected verified captive pin geometry")
    seat, travel = _numbers([proof.get("seat_z_mm"), proof.get("axial_float_mm")], 2)
    if {k for k in moving if k.startswith("pin") and k[3:].isdigit()} != {f"pin{i+1}" for i in range(len(sites))}:
        raise ValueError("installed pin count or names disagree with registration")
    rear = _bounds(moving["tapped"])[1][2]
    if not 0 <= travel < rear-seat:
        raise ValueError("invalid axial stop limits")
    paths = {}
    for i, row in enumerate(sites, 1):
        name = f"pin{i}"
        if not isinstance(row, dict):
            raise ValueError(f"missing registration for {name}")
        axis = tuple(_numbers(row.get("axis_mm"), 2))
        tip, tail = _numbers(row.get("pin_z_mm"), 2)
        shaft = _numbers(row.get("shaft_sweep_z_mm"), 2)
        head = _numbers(row.get("head_sweep_z_mm"), 2)
        shoulder = seat+travel
        if (tip >= seat or abs(tail-rear) > _EPS
                or math.dist(shaft, (tip-travel, shoulder+rear-tip)) > _EPS
                or math.dist(head, (seat, 2*rear-tip)) > _EPS):
            raise ValueError(f"stale withdrawal limits for {name}")
        registered = _replay(_gauge(axis, diameter, tip, shoulder),
                             [(axis, flange, shoulder, rear)], restore=True)
        if not _difference(registered, moving[name])["same_solid"]:
            raise ValueError(f"installed {name} does not match the registered axis or profile")
        if stationary_lift is not None:
            # In the rising member's frame each restrained pin translates +Z.
            # It does not first slide to the forward stop or float with the plate.
            shaft = tip, shoulder+stationary_lift
            head = shoulder, tail+stationary_lift
        paths[name] = (_gauge(axis, diameter, *shaft), _gauge(axis, flange, *head))
    return paths


def _release_rows(moving, backing, paths, flange, lift):
    start, rear = (point[2] for point in _bounds(moving["tapped"]))
    face = _bounds(moving["clamped"])[1][2]
    if abs(face-start) > _EPS:
        raise ValueError("unregistered clamped member or receiver")
    rows = []
    for name in paths:
        pin = moving[name]
        tip, tail = (point[2] for point in _bounds(pin))
        if tip >= face:
            raise ValueError(f"{name} does not project along the clamped member")
        disk, = _planes(pin, tail, 1)
        area = _support_area(disk, _planes(backing, tail, -1), math.pi*flange**2/4, "backing", name)
        rows.append(dict(pin=name, leave_clamped_mm=face-tip, leave_tapped_mm=rear-tip,
                         end_gap_mm=lift-(rear-tip), backing_area_mm2=area))
    return rows


def check_lift(moving, backing, fixed, proof, diameter, flange, lift, clearance, *, budget=1024):
    """Prove the lift and subsequent single-pin sweeps. No disassembly authorization.

    Pin names follow the site order (pin1, pin2, ...). The backing stays fixed.
    Front and rear stop positions are both covered during withdrawal. Independent
    retention holds the pins against the original rear datum throughout the lift.
    """
    return _check(moving, backing, fixed, proof, diameter, flange, lift, clearance, budget, stationary=False)


def check_stationary_pins(moving, backing, fixed, proof, diameter, flange, lift, clearance, *, budget=1024):
    """Lift the group off independently restrained pins. No subsequent pickup or lateral move.

    Leave distances are the axial strokes at which the pin tips become flush with
    the respective faces. The end gap is the signed axial space past the receiver.
    """
    return _check(moving, backing, fixed, proof, diameter, flange, lift, clearance, budget, stationary=True)


def _check(moving, backing, fixed, proof, diameter, flange, lift, clearance, budget, *, stationary):
    _numbers([diameter, flange, lift, clearance], 4)
    if (not 0 < diameter < flange or lift <= 0 or clearance <= 0
            or type(budget) is not int or budget < 0):
        raise ValueError("expected ordered diameters, positive lift and clearance, and a distance budget")
    if (not isinstance(moving, dict) or not isinstance(fixed, dict) or not {"clamped", "tapped"} <= moving.keys()
            or moving.keys() & fixed.keys() or "backing" in moving or "backing" in fixed):
        raise ValueError("expected separate moving members, backing and named fixed obstacles")
    moving = {k: _require_solid(v) for k, v in moving.items()}
    fixed = {k: _require_solid(v) for k, v in fixed.items()}
    backing = _require_solid(backing)
    back_box = _bounds(backing)
    back_z = back_box[0][2]
    delta = (0., 0., -lift)
    limits = []
    result = dict(lift_mm=lift, clearance_mm=clearance, independent_pin_support_required=True,
                  pins_stationary=stationary,
                  backing_stationary=True, distance_checks=0, backing_gap_mm=None,
                  min_gap_lower_mm=None, clearance_margin_lower_mm=None, service_verified=False)

    def finish(status, stage, witness=None, reason=None):
        return dict(result, status=status, stage=stage, witness=witness, reason=reason)

    for name, body in fixed.items():
        # A stationary support can touch the backing without blocking any lift.
        if _box_gap(back_box, _bounds(body), _ZERO, _ZERO) <= _EPS and (overlap := _common(body, backing)):
            return finish("blocked", "lift", dict(moving="backing", obstacle=name, offset_mm=_ZERO,
                                                   overlap_mm3=overlap), "fixed_backing_penetration")

    # The backing is a separating plane at the start. Unlike other obstacles,
    # contact at that plane is intentional and opens immediately under -Z lift.
    for name, body in moving.items():
        z = _bounds(body)[1][2]
        if z < back_z-_EPS:
            continue
        overlap = _common(body, backing)
        witness = dict(moving=name, obstacle="backing", offset_mm=_ZERO, overlap_mm3=overlap)
        if overlap:
            return finish("blocked", "lift", witness, "backing_penetration")
        if z > back_z+_EPS:
            return finish("unresolved", "lift", witness, "no_separating_plane")
    if abs(_bounds(moving["tapped"])[1][2]-back_z) > _EPS:
        return finish("unresolved", "lift", reason="unregistered_backing")
    paths = _paths(moving, proof, diameter, flange, lift if stationary else None)
    if stationary:
        rows = _release_rows(moving, backing, paths, flange, lift)
        last = min(rows, key=lambda row: row["end_gap_mm"])
        result.update(sites=rows, leave_clamped_mm=max(r["leave_clamped_mm"] for r in rows),
                      leave_tapped_mm=last["leave_tapped_mm"], end_gap_mm=last["end_gap_mm"],
                      backing_gap_mm=back_z+lift-_bounds(moving["tapped"])[1][2],
                      independent_pin_restraint_required=True, pickup_verified=False)
        retained = {name: moving[name] for name in paths}
        rising = {k: v for k, v in moving.items() if k not in paths}
    else:
        result["backing_gap_mm"] = back_z+lift-max(_bounds(head)[1][2] for _, head in paths.values())
        rising = moving

    if fixed:
        check = check_translation(rising, fixed, [_ZERO, delta], clearance, budget)
        result["lift_check"] = check
        result["distance_checks"] = check["distance_checks"]
        if check["status"] != "clear":
            return finish(check["status"], "lift", check["witness"], check.get("reason", "clearance"))
        limits.append(dict(check["limiting_bound"], stage="lift"))

    # Use the exact relative motion for each pair. For pins staying on the
    # backing only the rising group sees a sweep. Static neighbours see the
    # actual pin, including its initial flange, throughout the lift.
    external = {"backing": backing, **fixed}
    boxes = {k: _bounds(v) for k, v in {**moving, **external}.items()}

    def comparisons(pin, path):
        if stationary:
            yield {**fixed, **retained}, retained[pin], "installed"
        for section, sweep in zip(("head", "shaft"), reversed(path), strict=True):
            if not stationary:
                yield external, _mounted(sweep, translate(*delta)[:3], copy=False), section
            yield rising, sweep, section

    stage = "separation" if stationary else "extraction"
    limiting = None
    for pin, path in paths.items():
        for group, tool, section in comparisons(pin, path):
            box = _bounds(tool)
            for name, obstacle in group.items():
                if name == pin:
                    continue
                where = dict(moving=pin, obstacle=name, section=section, stage=stage)
                if stationary and section != "installed":
                    where.update(moving=name, obstacle=pin)
                lower = _box_gap(box, boxes[name], _ZERO, _ZERO)
                if name in ("tapped", "clamped"):
                    # Intended guide and side contacts: recheck material only.
                    if lower <= _EPS and (volume := _common(tool, obstacle)):
                        return finish("blocked", stage, dict(where, overlap_mm3=volume), "penetration")
                    continue
                if lower <= clearance+_EPS:
                    if result["distance_checks"] >= budget:
                        return finish("unresolved", stage, where, "budget")
                    result["distance_checks"] += 1
                    lower, volume = _distance(tool, obstacle, _ZERO)
                    if lower <= clearance:
                        return finish("blocked", stage, dict(where, gap_mm=lower, overlap_mm3=volume), "clearance")
                    if lower <= clearance+_EPS:
                        return finish("unresolved", stage, dict(where, gap_mm=lower), "precision")
                if limiting is None or lower-_EPS < limiting["gap_lower_mm"]:
                    limiting = dict(where, gap_lower_mm=lower-_EPS)
    if stationary:
        gap = last["end_gap_mm"]
        where = dict(moving="tapped", obstacle=last["pin"], section="tip", stage=stage)
        if gap <= 0 or gap < clearance-_EPS:
            return finish("blocked", stage, dict(where, gap_mm=gap), "insufficient_separation")
        if gap <= clearance+_EPS:
            return finish("unresolved", stage, dict(where, gap_mm=gap), "precision")
        if limiting is None or gap-_EPS < limiting["gap_lower_mm"]:
            limiting = dict(where, gap_lower_mm=gap-_EPS)
    if not fixed:
        return finish("unresolved", "lift", reason="no_fixed_obstacles")
    limits.append(limiting)
    worst = min(limits, key=lambda row: row["gap_lower_mm"])
    result.update(min_gap_lower_mm=worst["gap_lower_mm"], clearance_margin_lower_mm=worst["gap_lower_mm"]-clearance)
    result[stage+"_bound"] = limiting
    return finish("clear", "complete", worst)
