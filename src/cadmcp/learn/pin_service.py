"""Replay alternative service paths from one registration, never from caller-supplied verdicts."""
import base64
import hashlib
import math

from ..backed_loads import _review_group
from ..captive_bracing import fit_limits
from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import identity, matmul, translate
from ..pin_service import passage
from ..selection_order import screening_only
from ..socket_access import plan_socket_access
from .backed_fastening import _access as sweep_driver, _stack, _trial
from .bench_export import _roundtrip
from .captive_bracing import _access, _layout
from .captive_service import check_lift, check_stationary_pins
from .recessed_mount import inspect_recess_mount
from .stack_access import _hit
from .step_change import _difference
from .step_pair import _bounds, _mounted, _read
from .step_scene import _enclosing_box, _near
from .translation import check_translation


def _release(q, raw, moving, fixed, load):
    # Only the freshly rebuilt plate may be substituted. The receiver, thread
    # pilots, slot pattern, screw and all poses are registered independently.
    ref = dict(file="memory/rebuilt-slot-plate.step", sha256=hashlib.sha256(raw).hexdigest())
    data = q.mount.model_dump()
    data["plate"] = dict(part=ref, pose=identity())
    m = type(q.mount).model_validate(data)
    mount = inspect_recess_mount(m, lambda r: raw if r is m.plate.part else load(r))
    if mount["screw_direction_z"] != 1:
        raise ValueError("expected the slot heads to open toward the clamped equipment")
    screw = mount["screw"]
    part = _read(load(m.screw))
    frame = [*screw["frame"], [0., 0., 0., 1.]]
    screws = {}
    for i, row in enumerate(mount["placements"], 1):
        pose = matmul(translate(*row["axis_mm"], row["seat_z_mm"]), frame)
        row.update(name=f"release{i}", pose=pose)
        screws[row["name"]] = _mounted(part, pose[:3])
    objects = {**moving, **fixed, **screws}
    boxes = {k: (v, _enclosing_box(v)) for k, v in objects.items() if k != "tapped"}
    tools = q.tools
    issues = [x for x in mount["issues"] if x != "drawing_depth_exceeds_stock"]
    if (tools.socket_flats_min_mm > screw["socket_flats_mm"]
            or tools.straight_start_mm < screw["straight_start_mm"]
            or tools.straight_end_mm > screw["straight_end_mm"]):
        issues.append("socket_limits")
    common = {d.code for d in tools.drivers}
    for row in mount["placements"]:
        axis, name = row["axis_mm"], row["name"]
        others = {k: v for k, v in boxes.items() if k != name}
        hits = {}
        for k, (v, box) in others.items():
            if _near(boxes[name][1], box):
                hit = _hit(screws[name], v, row["seat_z_mm"], -1)
                if hit["status"] != "separated":
                    hits[k] = hit
        row.update(installed_hits=hits, drivers=[])
        if hits:
            issues.append("installed_collision")
        if (row["nominal_tip_to_back_mm"] <= q.length_error_mm+m.depth_loss_mm
                or row["straight_reach_mm"] <= q.length_error_mm+m.depth_loss_mm):
            issues.append("length_limits")
        req, limits = passage(q, row, screw)
        result = plan_socket_access(req)
        for driver, check in zip(tools.drivers, result["candidates"], strict=True):
            if check["installed"]["feasible"]:
                check["sweep"] = sweep_driver(limits, req, driver,
                    dict(axis_mm=axis, seat_z_mm=row["seat_z_mm"], head_height_mm=screw["head_height_mm"]), others)
            if not check.get("sweep", {}).get("clear"):
                common.discard(driver.code)
            row["drivers"].append(check)
    if not common:
        issues.append("no_common_driver")
    return dict(mount=mount, issues=sorted(set(issues)), common_drivers=sorted(common) if not issues else [],
                screw_sha256=m.screw.sha256, plate_sha256=ref["sha256"], thread_verified=False), screws


def _exit_paths(moving, backing, fixed, proof, lift, clearance, length_error, *, stationary=False):
    """Turn only after clearing the guide. Slide each pin beyond the outside of both plates."""
    lifted = {k: _mounted(v, translate(0., 0., -lift)[:3], copy=False) for k, v in moving.items()}
    if stationary:
        for i in range(len(proof["sites"])):
            name = f"pin{i+1}"
            lifted[name] = moving[name]
    boxes = [_bounds(v) for v in [*lifted.values(), backing]]
    objects = dict(lifted, backing=backing, **fixed)
    paths = []
    for i, site in enumerate(proof["sites"], 1):
        name = f"pin{i}"
        pin = lifted[name]
        side = site["side"]
        index = 0 if side[1] == "X" else 1
        sign = 1 if side[0] == "+" else -1
        edge = max(sign*b[int(sign > 0)][index] for b in boxes)
        inner = sign*_bounds(pin)[int(sign < 0)][index]
        low, high = site["pin_z_mm"]
        length = high-low
        gap = (lift-length)/2
        if gap <= clearance+length_error+1e-6:
            return dict(status="blocked", reason="no_turning_gap", pin=name, gap_mm=gap, paths=paths)
        turn = (0., 0., -gap if stationary else length+gap)
        end = list(turn)
        end[index] = sign*(edge-inner+2*clearance)
        # During centring the initial contact is a separating plane. At the turn
        # both plates must clear the pin, including every point of the side exit.
        start = (0., 0., 0. if stationary else length)
        contact = "backing" if stationary else "tapped"
        obstacles = {k: v for k, v in objects.items() if k != name}
        centring = check_translation({name: pin}, {k: v for k, v in obstacles.items() if k != contact},
                                      [start, turn], clearance+length_error, 512)
        if centring["status"] != "clear":
            return dict(status=centring["status"], reason="centring", pin=name, paths=paths, witness=centring)
        result = check_translation({name: pin}, obstacles, [turn, tuple(end)], clearance+length_error, 512)
        result["centring"] = centring
        paths.append(dict(pin=name, side=side, turn_gap_mm=gap, path=result))
        if result["status"] != "clear":
            return dict(status=result["status"], reason="exit_obstacle", pin=name, paths=paths)
    return dict(status="clear", paths=paths)


def _snapshot(moving, backing, screws, lift):
    """Only local solids. A snapshot cannot be used as a clearance certificate."""
    result, initial = {}, {}
    for stage, parts in [
        ("installed", {**moving, **screws}),
        ("lifted", {k: _mounted(s, translate(0., 0., -lift)[:3]) for k, s in moving.items()}),
    ]:
        parts["backing"] = backing
        restored, raw = _roundtrip(parts)
        if not all(_difference(s, restored[k])["same_solid"] for k, s in parts.items()):
            raise ValueError("service snapshot changed on readback")
        result[stage] = dict(step_base64=base64.b64encode(raw).decode("ascii"), members=list(parts),
                             sha256=hashlib.sha256(raw).hexdigest(), same_solids=True, local_only=True,
                             threaded_overlap_mode="nominal_shank_in_pilot")
        if stage == "installed":
            initial = restored
            continue
        changes = {}
        if initial.keys()-restored.keys() != screws.keys() or restored.keys()-initial.keys():
            raise ValueError("unexpected change in service membership")
        for name, solid in restored.items():
            dz = 0. if name == "backing" else -lift
            inverse = _mounted(solid, translate(0., 0., -dz)[:3])
            if not _difference(initial[name], inverse)["same_solid"]:
                raise ValueError(f"changed shape or wrong displacement of {name}")
            changes[name] = dict(dz_mm=dz, inverse_same_solid=True, bounds_mm=_bounds(solid))
        result[stage].update(changes=changes, removed=sorted(screws), pins_follow=True)
    return result


@screening_only
def compare_pin_service(q, load):
    trial = q.trial
    t = trial.template
    original, sites, neighbors = _stack(t.joint, load)
    fixed = {k: s for k, (s, _) in neighbors.items()}
    low, high = _bounds(original["tapped"])
    thickness = high[2]-low[2]
    length = thickness+trial.projection_mm
    limits = fit_limits(trial, thickness)
    access = _access(trial, original, neighbors, length)
    baseline = _review_group(t, original, sites, neighbors, load)
    out = dict(status="hold", evidence="nominal_geometry", input_sha256=spec_digest(q.model_dump(mode="json")),
               backing_motion=access, limits=limits, release=None, lifts=[], stationary_trials=[], export=None,
               clear_trials_mm=[], stationary_clear_mm=[], independent_pin_support_required=True,
               service_verified=False, motion_authorized=False, assembly_authorized=False,
               strength_verified=False, native_verified=False, modify_existing_authorized=False,
               pending=["whole_machine_and_connections", "independent_pin_retention", "lifting_and_support",
                        "tool_and_hand_clearance", "actual_hardware_and_threads", "fit_and_tolerances",
                        "process_loads_and_strength", "cost_manufacture_installation", *baseline["missing"]])
    if not baseline["distribution"]:
        out["pending"].append("baseline")
        return out
    layout = next(x for x in trial.layouts if x.code == trial.export_code)
    row, bundle = _layout(trial, layout, baseline["distribution"]["center_mm"], original, neighbors, load,
                          limits, length, rear_at_datum=False)
    out["layout"] = row
    if not bundle or row["screening"] != "trial_only" or limits["conflicts"]:
        out["pending"].append("pin_layout")
        return out
    group, members, measured, pins, environment, raw, candidate = bundle
    option = next(o for o in group.options if o.external.part_no == t.screw_code)
    replay, bolts = _trial(group, option, measured, members, environment, load)
    if candidate != replay:
        raise ValueError("changed fastener evidence before lift")
    moving = dict(clamped=members["clamped"], tapped=members["tapped"], **pins, **bolts)
    release, screws = _release(q, raw, moving, fixed, load)
    out["release"] = release
    out["pending"].extend(release["mount"]["issues"])
    if release["issues"]:
        out["pending"].append("release_blocked")
        return out
    proof = row["geometry"]
    backing = members["backing"]
    clearance = trial.service_clearance_mm
    error = trial.deviations.length_pm_mm
    for stationary, evaluate, rows, clear in (
        (False, check_lift, out["lifts"], out["clear_trials_mm"]),
        (True, check_stationary_pins, out["stationary_trials"], out["stationary_clear_mm"]),
    ):
        for lift in sorted(q.lift_trials_mm):
            item = evaluate(moving, backing, fixed, proof, trial.diameter_mm, trial.flange_diameter_mm,
                            lift, clearance+error)
            rows.append(item)
            if item["status"] != "clear":
                continue
            exit_check = _exit_paths(moving, backing, fixed, proof, lift, clearance, error, stationary=stationary)
            item.update(exit_check=exit_check, status=exit_check["status"])
            if item["status"] != "clear":
                item.update(stage="side_exit", witness=exit_check["pin"], reason=exit_check["reason"])
                continue
            # Include both legs after leaving the guide in the reported lower bound.
            bound = min(leg["limiting_bound"]["gap_lower_mm"] for path in exit_check["paths"]
                        for leg in (path["path"], path["path"]["centring"]))
            item["min_gap_lower_mm"] = min(item["min_gap_lower_mm"], bound)
            item["clearance_margin_lower_mm"] = item["min_gap_lower_mm"]-clearance-error
            clear.append(lift)
            if not stationary and q.snapshot_mm == lift:
                out["export"] = _snapshot(moving, backing, screws, lift)
    return out
