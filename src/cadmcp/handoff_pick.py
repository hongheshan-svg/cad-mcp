"""Ordered straight movements for a trial pickup with a second three-pad rest."""
from copy import deepcopy
from itertools import combinations
import math

from .handoff_sweep import _placed
from .ir import AssemblySpec, DrawingSpec
from .learn.row_contact import _patch
from .learn.shim_entry import _distance, _support_path
from .learn.step_pair import _bounds, _volume_center
from .receiver_cycle import ReceiverCycle, screen_cycle, stability
from .learn.step_scene import EPS
from .row_transfer import _contact, _shift

FINGERS = ("Finger1", "Finger2")
RECEIVER = "Receiver"


def _seat(rest, work, diameter):
    # If anything rises above the contact plane, the two half-spaces cannot
    # certify insertion/withdrawal. In particular do not ignore guide posts.
    z = _bounds(work)[0][2]
    if abs(_bounds(rest)[1][2]-z) > 1e-7:
        raise ValueError("support_plane")
    pieces = []
    area, _ = _patch(_shift(rest, 0, 0, -z), _shift(work, 0, 0, -z), pieces=pieces)
    nominal = 3*math.pi*(diameter/2)**2
    if len(pieces) != 3 or not math.isclose(area, nominal, abs_tol=1e-5, rel_tol=1e-6):
        raise ValueError("incomplete_pad_contact")
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    patches = []
    for piece in pieces:
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(piece, props)
        if not math.isclose(props.Mass(), nominal/3, abs_tol=1e-5, rel_tol=1e-6):
            raise ValueError("incomplete_pad_contact")
        patches.append((list(props.CentreOfMass().Coord()[:2]), props.Mass()))
    centers, areas = zip(*sorted(patches))
    return dict(area_mm2=area, patches=len(pieces), plane_z_mm=z, pad_centers_mm=list(centers),
                pad_areas_mm2=list(areas))


def _jaw(finger, work, negative, minimum):
    x = _bounds(work)[0 if negative else 1][0]
    if abs(_bounds(finger)[1 if negative else 0][0]-x) > 1e-7:
        raise ValueError("jaw_plane")
    pieces = []
    area = _contact(finger, work, x, negative, pieces)
    if area < minimum:
        raise ValueError("insufficient_jaw_contact")
    return dict(area_mm2=area, plane_x_mm=x)


def _relative(a, b, axis, travel, gap):
    left, right = sorted((0., travel))
    box = tuple(zip(*_bounds(a)))
    swept = tuple((x+left, y+right) if axis == i else (x, y) for i, (x, y) in enumerate(box))
    distance = _distance(swept, tuple(zip(*_bounds(b))))
    if distance > gap+EPS:
        return dict(status="separated", lower_bound_mm=distance)
    return _support_path(a, b, axis, left, right, gap)


def _advance(solids, axis, moves, intended, gap):
    """Check relative translation, including the sum of opposing jaw travels."""
    result = dict(axis="XYZ"[axis], travels_mm=moves, checks=0, exceptions=[], issues=[])
    for a, b in combinations(solids, 2):
        delta = moves.get(a, 0.)-moves.get(b, 0.)
        if not delta:
            continue
        if {a, b} in intended:
            result["exceptions"].append([a, b])
            continue
        result["checks"] += 1
        row = _relative(solids[a], solids[b], axis, delta, gap)
        if row["status"] != "separated":
            result["issues"].append(dict(pair=[a, b], relative_travel_mm=delta, **row))
        elif row["lower_bound_mm"] < result.get("lower_bound_mm", math.inf):
            result.update(lower_bound_mm=row["lower_bound_mm"], limiting_bound_pair=[a, b])
    for role, delta in moves.items():
        step = [0., 0., 0.]
        step[axis] = delta
        solids[role] = _shift(solids[role], *step)
    return result


def evaluate_pick(trial, load, measured=None):
    """Replay from released geometry; support and jaw exceptions need planar contact proof."""
    spec = trial["pick_path"]
    active = trial["active"]
    head, base = _placed(trial, "released", load, measured)
    end = {**head, **base}
    product, rest = f"Load{active}_0", f"Rest_{active}"
    carried = [k for k in base if k.startswith(f"Load{active}_")]
    contact = spec["seat_role"]
    drop, under, gap = spec["drop_mm"], spec["undertravel_mm"], spec["gap_mm"]
    dx = dict(zip(FINGERS, [spec["stroke_mm"][0], -spec["stroke_mm"][1]], strict=True))
    opening = {k: -v for k, v in dx.items()}
    result = dict(status="unresolved", contacts={}, candidates=[], selected=None,
                  actuation_verified=False, timing_verified=False, retention_verified=False, production_release=False)
    if under <= gap+EPS or min(map(abs, dx.values())) <= gap+EPS:
        return dict(result, reason="insufficient_approach_clearance")
    start = dict(end)
    for k in carried:
        start[k] = _shift(end[k], 0, 0, -drop)
    # Each exceptional relative motion is normal to a separating plane and
    # reaches it at just one end. All other bodies still use the path check.
    try:
        for key, body, part in (("lower", start[rest], start[contact]), ("upper", end[RECEIVER], end[contact])):
            result["contacts"][key] = _seat(body, part, spec["pad_diameter_mm"])
        for i, key in enumerate(FINGERS):
            closed = _shift(end[key], dx[key])
            result["contacts"][key] = _jaw(closed, end[product], i == 0, spec["minimum_patch_mm2"])
        cycle = ReceiverCycle(**spec["cycle"]) if spec.get("cycle") else None
        if cycle:
            if carried != [product] or contact != product:
                raise ValueError("unsupported_receiver_load")
            seat = result["contacts"]["upper"]
            _, center = _volume_center(end[product])
            result["stability"] = stability(cycle, spec["schedule"], seat["pad_centers_mm"], center,
                                            seat["plane_z_mm"])
            if pressure := spec.get("pressure"):
                from .pad_pressure import screen_pressure

                upper = result["stability"]
                result["pressure"] = {}
                for label, body in (("upper", end[product]), ("lower", start[product])):
                    face = result["contacts"][label]
                    pads = face["pad_centers_mm"]
                    check = upper if label == "upper" else stability(
                        cycle, spec["schedule"], pads, _volume_center(body)[1], face["plane_z_mm"])
                    bearing = screen_pressure(pressure, cycle, spec["schedule"], pads, check,
                                              areas=face["pad_areas_mm2"], seated=label == "lower")
                    result["pressure"][label] = bearing
                    if bearing["issues"]:
                        return dict(result, reason=label+"_"+bearing["issues"][0])
    except (ValueError, RuntimeError) as exc:
        return dict(result, reason=str(exc))
    jaw_faces = [{k, product} for k in FINGERS]
    core = {k: body for k, body in end.items() if k not in carried and k != RECEIVER}
    exit_group = [*carried, RECEIVER]
    y_limits = [_bounds(body) for body in core.values()]
    cargo = [_bounds(end[k]) for k in exit_group]
    options = list(dict.fromkeys(spec["park_offsets_y_mm"]))
    if step := spec.get("compact_step_mm"):
        for sign in (1, -1):
            distance = (max(v[1][1] for v in y_limits)-min(v[0][1] for v in cargo) if sign == 1 else
                        max(v[1][1] for v in cargo)-min(v[0][1] for v in y_limits))
            short = (math.floor((distance+gap+EPS)/step)+1)*step
            if short > 0 and any(sign*park > short for park in options) and sign*short not in options:
                options.append(sign*short)
    for park in options:
        # Require the entire outgoing load beyond the modeled installation.
        clearance = (min(v[0][1] for v in cargo)+park-max(v[1][1] for v in y_limits) if park > 0 else
                     min(v[0][1] for v in y_limits)-max(v[1][1] for v in cargo)-park)
        candidate = dict(park_offset_y_mm=park, exit_margin_mm=clearance, stages={}, issues=[])
        candidate["shortened"] = park not in spec["park_offsets_y_mm"]
        result["candidates"].append(candidate)
        if clearance <= gap+EPS:
            candidate["issues"].append("insufficient_exit")
            continue
        solids = dict(start)
        solids[RECEIVER] = _shift(end[RECEIVER], 0, park, -under)
        timing = screen_cycle(cycle, spec["schedule"], result["stability"], park,
                              spec["serial_allowance_ms"]) if cycle else None
        stop = timing.get("stop") if timing else None
        stages = [
            ("descend", 2, {k: -drop for k in FINGERS}, []),
            ("close", 0, dx, jaw_faces),
            ("lift", 2, {k: drop for k in [*carried, *FINGERS]}, [{rest, contact}]),
            ("insert", 1, {RECEIVER: -park}, []),
            ("support", 2, {RECEIVER: under}, [{RECEIVER, contact}]),
            ("release", 0, opening, jaw_faces),
            ("withdraw", 1, {k: park for k in exit_group}, []),
        ]
        for label, axis, moves, intentional in stages:
            row = _advance(solids, axis, moves, intentional, gap)
            candidate["stages"][label] = row
            if row["issues"]:
                candidate["issues"].append(label)
                break
            if stop and label in stop and stop[label]["overrun_mm"] and "receiver_stop_stroke" not in timing["issues"]:
                # Branch from the nominal endpoint. Never start a normal lift
                # or release from a fault position, or suppress a contact here.
                extra = {key: math.copysign(stop[label]["overrun_mm"], delta) for key, delta in moves.items()}
                branch = _advance(dict(solids), axis, extra, [], gap)
                candidate["stages"][label+"_stop"] = branch
                if branch["issues"]:
                    candidate["issues"].append(label+"_stop")
                    break
        if not candidate["issues"]:
            candidate["total_y_travel_mm"] = 2*abs(park)
            if ms := spec.get("serial_allowance_ms"):
                # Two equal rest-to-rest strokes. Even at unlimited speed the
                # shortest time for each is 2*sqrt(distance/acceleration).
                candidate["minimum_mean_y_speed_mm_s"] = 2000*abs(park)/ms
                candidate["minimum_y_accel_mm_s2"] = 16_000_000*abs(park)/ms**2
            if timing:
                candidate["cycle"] = timing
                candidate["issues"].extend(timing["issues"])
    valid = [i for i, c in enumerate(result["candidates"]) if not c["issues"]]
    if valid:
        result.update(status="screened", selected=min(valid, key=lambda i: result["candidates"][i]["total_y_travel_mm"]))
    return result


def same_pick_route(plan, replay):
    if plan["status"] != "screened" or replay["status"] != "screened":
        return False
    expected = plan["candidates"][plan["selected"]]
    actual = replay["candidates"][replay["selected"]]
    if "pressure" in plan:
        for label in ("upper", "lower"):
            a = plan["pressure"][label]
            b = replay.get("pressure", {}).get(label, {})
            if (b.get("status") != "screened" or b["inputs"] != a["inputs"]
                    or not math.isclose(a["peak_mean_upper_mpa"], b["peak_mean_upper_mpa"],
                                        rel_tol=1e-6, abs_tol=1e-9)):
                return False
    if "stability" in plan:
        if "stability" not in replay or actual.get("cycle") != expected.get("cycle"):
            return False
        if plan["stability"]["loaded_acceleration_mm_s2"] != replay["stability"]["loaded_acceleration_mm_s2"]:
            return False
    return (actual["park_offset_y_mm"] == expected["park_offset_y_mm"]
            and actual["stages"].keys() == expected["stages"].keys()
            and all(expected["stages"][k]["travels_mm"] == row["travels_mm"] for k, row in actual["stages"].items()))


def pick_witness(trial, load):
    active = trial["active"]
    pose = deepcopy(trial["poses"]["raised"])
    if len(pose["components"]) >= 128:
        raise ValueError("no room for receiver within the flat assembly limit")
    pose.update(name="PickRelease", title="上位承接松爪试装", part_no=trial["poses"]["landing"]["part_no"]+"-R")
    items = {v["id"]: v for v in pose["components"]}
    opened = {v["id"]: v for v in trial["poses"]["open"]["components"]}
    for key in FINGERS:
        items[key]["place"]["offset"][0] = opened[key]["place"]["offset"][0]
    receiver = deepcopy(items[f"Rest_{active}"])
    receiver["id"] = RECEIVER
    receiver["place"]["offset"][2] += trial["pick_path"]["drop_mm"]
    pose["components"].append(receiver)
    trial["poses"]["released"] = AssemblySpec(**pose).model_dump(mode="json")
    result = trial["pick_sweep"] = evaluate_pick(trial, load)
    if result["status"] != "screened":
        del trial["poses"]["released"]
        return
    sheet = deepcopy(trial["assembly_drawing"])
    sheet["model"] = pose["name"]
    sheet["notes"][0] = "上位试承接后松爪，禁止投产。"
    sheet["notes"].append("承接件复用三点承托，未校核保持力。")
    chosen = result["candidates"][result["selected"]]
    sheet["notes"].append(f"承接试件停放位相对图示位置 Y {chosen['park_offset_y_mm']:+.3f} mm。")
    trial["pick_drawing"] = DrawingSpec(**sheet).for_ai().planning_payload()
    if "cycle" in chosen:
        end = deepcopy(pose)
        end.update(name="PickExit", title="带件退出终点试装", part_no=trial["poses"]["landing"]["part_no"]+"-E")
        moves = chosen["stages"]["withdraw"]["travels_mm"]
        for item in end["components"]:
            if item["id"] in moves:
                item["place"]["offset"][1] += moves[item["id"]]
        trial["poses"]["withdrawn"] = AssemblySpec(**end).model_dump(mode="json")
        sheet.update(model=end["name"], notes=["带件退出终点，禁止投产。", *sheet["notes"][1:-1],
                                               f"相对承接位 Y {chosen['park_offset_y_mm']:+.3f} mm。",
                                               "节拍及制停待实测。"])
        trial["exit_drawing"] = DrawingSpec(**sheet).for_ai().planning_payload()


def release_frames(trial, measured):
    """Reconstruct the start of withdrawal from measured final poses, not planned coordinates."""
    sweep = trial["pick_sweep"]
    moves = sweep["candidates"][sweep["selected"]]["stages"]["withdraw"]["travels_mm"]
    frames = deepcopy(measured)
    for key, offset in moves.items():
        frames[key][1][3] -= offset
    return frames
