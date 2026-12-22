"""Replay a measured rigid receiver and its hardware on the selected pickup legs."""
from itertools import combinations
import math

from .handoff_pick import RECEIVER, _seat
from .handoff_sweep import _placed
from .learn.shim_entry import _distance, _support_path, _swept_box
from .learn.step_pair import _bounds
from .row_transfer import _shift

_TOL = 1e-5
_ORDER = ("descend", "close", "lift", "insert", "support", "release", "withdraw")


def _box(body):
    bounds = tuple(zip(*_bounds(body), strict=True))
    if len(bounds) != 3 or not all(math.isfinite(a) and math.isfinite(b) and a < b for a, b in bounds):
        raise ValueError("invalid receiver solid bounds")
    return bounds


def _leg(bodies, obstacles, axis, stroke, moves, gap_for, allow_contact):
    """Check all pairs, including stationary ones. A swept box can only prove separation."""
    result = dict(axis="XYZ"[axis], stroke_mm=stroke, pairs=0, exact_pairs=0, issues=[])
    fixed = {key: _box(body) for key, body in obstacles.items()}
    for name, body in bodies.items():
        box = _box(body)
        for key, other in obstacles.items():
            distance = stroke - moves.get(key, 0.)
            if name == "StationRest" and key == allow_contact:
                result["seat_contact"] = key
                continue
            required = gap_for(name, key)
            delta = [0., 0., 0.]
            delta[axis] = distance
            separation = _distance(_swept_box(box, delta), fixed[key])
            result["pairs"] += 1
            if separation <= required + _TOL:
                result["exact_pairs"] += 1
                study = _support_path(body, other, axis, min(0., distance), max(0., distance), required + _TOL)
                if study["status"] != "separated":
                    result["issues"].append(dict(pair=[name, key], required_mm=required,
                                                 relative_stroke_mm=distance, **study))
                    continue
                separation = study["lower_bound_mm"]
            margin = separation - required
            if not math.isfinite(margin) or margin <= _TOL:
                raise ValueError("inconsistent separation bound")
            if margin < result.get("margin_mm", math.inf):
                result.update(pair=[name, key], lower_bound_mm=separation, required_mm=required, margin_mm=margin)
    return result


def _advance(group, axis, moves):
    for key, d in moves.items():
        if d:
            offset = [0., 0., 0.]
            offset[axis] = d
            group[key] = _shift(group[key], *offset)


def _station(installed, row, load, spec, park, height):
    path = row["pick_path"]
    work = f"Load{row['active']}_0"
    head, base = _placed(row, "released", load)
    rest = _box(base.pop(RECEIVER))
    x = sum(rest[0])/2
    under = path["undertravel_mm"]
    release = {k: _shift(v, x, 0., height) for k, v in installed.items()}
    if any(abs(a-b) > _TOL for u, v in zip(_box(release["StationRest"]), rest, strict=True)
           for a, b in zip(u, v, strict=True)):
        raise ValueError("installed tray does not replace the planned receiver")
    seat = _seat(release["StationRest"], base[work], path["pad_diameter_mm"])
    pick = row["pick_sweep"]
    chosen = pick["candidates"][pick["selected"]]
    if (pick["status"] != "screened" or chosen["issues"] or chosen["park_offset_y_mm"] != park
            or path["seat_role"] != work or under <= path["gap_mm"] + _TOL):
        raise ValueError("expected a screened single-workpiece pickup")
    plane = spec.tray_mount.plane_clearance
    head_gap = plane.required_mm + plane.loss_mm + spec.tray_mount.screws.recess_allowance_mm

    def gap_for(name, key):
        if name == "StationRest":
            return path["gap_mm"]
        if name.startswith("TrayBolt") and key.startswith("Load"):
            return max(head_gap, spec.gap_mm)
        return spec.gap_mm

    bodies = {k: _shift(v, 0., park, -under) for k, v in release.items()}
    obstacles = {**head, **base}
    _advance(obstacles, 2, {work: -path["drop_mm"]})
    records = {}
    steps = chosen["stages"]
    for label in _ORDER:
        step = steps[label]
        axis = "XYZ".index(step["axis"])
        moves = dict(step["travels_mm"])
        travel = moves.pop(RECEIVER, 0.)
        # Only the proved three upper seat patches can touch. The support
        # approaches vertically and then travels rigidly with the workpiece.
        contact = work if label in ("support", "release", "withdraw") else None
        if label == "support" and (axis != 2 or travel != under or moves):
            raise ValueError("unsupported seating approach")
        if label == "withdraw" and (axis != 1 or travel != park or moves != {work: park}):
            raise ValueError("invalid withdrawal")
        if label == "insert" and (axis != 1 or travel != -park or moves):
            raise ValueError("invalid insertion")
        records[label] = _leg(bodies, obstacles, axis, travel, moves, gap_for, contact)
        _advance(bodies, axis, dict.fromkeys(bodies, travel))
        _advance(obstacles, axis, moves)
        if label in ("insert", "withdraw"):
            extra = math.copysign(chosen["cycle"]["stop"][label]["overrun_mm"], travel)
            if extra:
                branch = steps[label+"_stop"]
                expected = {RECEIVER: extra, **({work: extra} if label == "withdraw" else {})}
                if branch["axis"] != "Y" or branch["travels_mm"] != expected:
                    raise ValueError("inconsistent stop branch")
                # Branch only. Never resume normal movement from a fault pose.
                records[label+"_stop"] = _leg(bodies, obstacles, 1, extra,
                    {work: extra} if label == "withdraw" else {}, gap_for, contact)
    # The independent unloader and its motion are not in the model.
    obstacles.pop(work)
    records["empty_reset"] = _leg(bodies, obstacles, 2, -under, {}, gap_for, None)
    return dict(station=row["active"], x_mm=x, contact=seat, stages=records)


def screen_bridge_path(installed, rows, load, spec, option):
    layout = option["receiver_bank"]["bridge"]
    if len(rows) < 2 or not {"BridgeArm", "BridgeShoe", "BridgePost", "StationRest", "TrayBolt1", "TrayBolt2"} <= installed.keys():
        raise ValueError("missing installed receiver geometry")
    stations = [_station(installed, row, load, spec, option["park_offset_y_mm"], layout["slide_z_mm"])
                for row in rows]
    records = [(s["station"], label, step) for s in stations for label, step in s["stages"].items()]
    issues = [dict(station=n, stage=key, issues=r["issues"]) for n, key, r in records if r["issues"]]
    # The receivers move only in Y/Z. Their full measured X intervals
    # therefore bound every possible relative timing, even on stop branches.
    xs = [_box(body)[0] for body in installed.values()]
    width = max(b for _, b in xs)-min(a for a, _ in xs)
    spacing = min(abs(a["x_mm"]-b["x_mm"]) for a, b in combinations(stations, 2))-width
    if spacing <= spec.gap_mm+2*_TOL:
        issues.append(dict(reason="adjacent_receiver_gap"))
    return dict(status="unresolved" if issues else "screened", issues=issues, stations=stations,
                parts_per_station=len(installed), pairs=sum(r["pairs"] for _, _, r in records),
                exact_pairs=sum(r["exact_pairs"] for _, _, r in records), adjacent_lower_mm=spacing,
                unloaded_before_reset=True, external_unloader_verified=False, motion_verified=False,
                production_release=False)
