"""Register a replacement seat on an existing blind joint, then screen static clearances."""
import math

from ..blind_fastening import InstalledBlindJoint, InstalledJointFiles, _placed
from ..ir.assembly_resolve import apply, invert_rigid
from .layout_neighbors import body_inventory
from .occurrences import installed_occurrences
from .step_pair import _bounds, _cross, _mounted
from .step_scene import EPS, _local_geometry, _registered
from .translation import _distance, check_translation


def _datum(q, sites, rings, walls):
    origin = [sum(c)/len(sites) for c in zip(*(s.entry_mm for s in sites))]
    z = [-v for v in sites[0].inward]
    guides = []
    for (center, axis, diameter), wall in zip(rings, walls, strict=True):
        diff = [a-b for a, b in zip(center, origin)]
        if (abs(diameter-q.guide_diameter_mm) > EPS or abs(math.hypot(*diff)-q.axis_offset_mm) > EPS
                or abs(sum(a*b for a, b in zip(diff, z))) > EPS
                or min(math.dist(axis, z), math.dist(axis, sites[0].inward)) > EPS):
            continue
        far = [a+q.floor_mm*b for a, b in zip(center, z)]
        if any(other.get("opposite") == wall["edges"] and wall.get("opposite") == other["edges"]
               and abs(d-q.guide_diameter_mm) <= EPS and math.dist(far, c) <= EPS
               for (c, _, d), other in zip(rings, walls)):
            guides.append(diff)
    if len(guides) != 1:
        raise ValueError("need one matching uninterrupted guide bore from the joint plane to the slot floor")
    y = _cross(z, guides[0])
    if math.hypot(*y) <= EPS:
        raise ValueError("ambiguous opening direction")
    y = [a/math.hypot(*y) for a in y]
    x = _cross(y, z)
    pose = [list(row) for row in zip(x, y, z, origin)] + [[0., 0., 0., 1.]]
    points = [apply(pose, (0., (i-(q.count-1)/2)*q.pitch_mm, 0.)) for i in range(q.count)]
    errors = [min(math.dist(point, s.entry_mm) for s in sites) for point in points]
    if (len(sites) != len(points) or max(errors) > EPS
            or any(sum(math.dist(point, s.entry_mm) <= EPS for point in points) != 1 for s in sites)
            or any(abs(s.drill_depth_mm-q.drill_depth_mm) > EPS for s in sites)):
        raise ValueError("mount row or measured blind pilot depth differs from the design inputs")
    return pose, errors


def prepare_fit(q, ref, snapshot, load):
    joint = InstalledBlindJoint(**ref.model_dump(include=set(InstalledJointFiles.model_fields)),
                                clearance_diameter_mm=q.clearance_mm, drill_diameter_mm=q.pilot_mm,
                                thread_depth_mm=q.thread_depth_mm, expected_count=q.count, screws=q.screws)
    _, occurrences = installed_occurrences(joint, snapshot)
    scene = body_inventory(snapshot, occurrences, {k: k for k in occurrences})
    shapes, inventory, sites, _ = _placed(joint, scene, load)
    neighbors = {v["path"] for k, v in inventory.items() if k not in ("Seat", "Tap")}
    if not ref.clearances_mm.keys() <= neighbors:
        raise ValueError("clearances must name installed neighboring occurrences")
    if ref.withdrawal:
        moving = {ref.seat_path, *ref.withdrawal.carry_paths}
        fixed = {ref.tap_path, *neighbors} - moving
        if (not set(ref.withdrawal.carry_paths) <= neighbors
                or any(a not in moving or b not in fixed for a, b in ref.withdrawal.sliding_pairs)):
            raise ValueError("invalid moving group or sliding contact paths")
    rims, walls = _local_geometry(load(ref.seat))
    rings = list(_registered(scene[1][ref.seat_path][:3], rims))
    pose, errors = _datum(q, sites, rings, walls)
    backing = _mounted(shapes["Tap"], invert_rigid(pose)[:3])
    rear_bound = -_bounds(backing)[0][0]
    if q.support_rear_mm > rear_bound+EPS:
        raise ValueError("claimed rear support exceeds the backing solid envelope")
    registration = dict(assembly_sha256=ref.assembly_sha256, structure_sha256=ref.structure_sha256,
                        configuration=ref.configuration, tap_source=ref.tap_source, inventory=inventory,
                        pose=pose, registration_mm=errors, backing_rear_bound_mm=rear_bound,
                        clearances_mm=ref.clearances_mm)
    obstacles = [(key, shape, _bounds(shape)) for key, shape in shapes.items() if key != "Seat"]
    result = dict(registration=registration, obstacles=obstacles, withdrawal=ref.withdrawal)
    if q.mount_support:
        result["support"] = (q, backing)
    if ref.fitting_orientation:
        from .fitting_index import bind_fitting

        result["fitting"] = bind_fitting(ref.fitting_orientation, obstacles, inventory)
        if ref.fitting_orientation.guide_fit:
            from .channel_guide_fit import measure_guide

            result["guide"] = measure_guide(q, result["fitting"], pose)
    return result


def _withdraw(mounted, scene):
    from .contact_sweep import TOL, contact_sweep

    reg, route = scene["registration"], scene["withdrawal"]
    inventory = reg["inventory"]
    moving, fixed = {"Seat": mounted}, {}
    motion = tuple(row[0]*route.travel_x_mm for row in reg["pose"][:3])
    for k, shape, _ in scene["obstacles"]:
        (moving if inventory[k]["path"] in route.carry_paths else fixed)[k] = shape
    if len(moving) > 64 or len(moving)*len(fixed) > 8192:
        raise ValueError("split the withdrawal into smaller subassemblies")
    pending = set(route.sliding_pairs)
    failures, checks, slides = set(), [], []
    for key, body in moving.items():
        if inventory[key]["proxy"]:
            failures.add("unresolved_moving_body")
            continue
        others = {}
        for name, obstacle in fixed.items():
            pair = (inventory[key]["path"], inventory[name]["path"])
            if pair not in route.sliding_pairs:
                others[name] = obstacle
                continue
            if inventory[name]["proxy"]:
                failures.add("unresolved_neighbor_box")
                continue
            gap, _ = _distance(body, obstacle, (0., 0., 0.))
            if gap > TOL:
                # Other bodies belonging to this occurrence still need positive clearance.
                others[name] = obstacle
                continue
            pending.discard(pair)
            result = contact_sweep(body, obstacle, motion)
            slides.append(dict(moving=key, obstacle=name, **result))
            if result["status"] not in ("no_nominal_overlap", "box_separated"):
                failures.add("withdrawal_overlap" if result["status"] == "overlap" else "withdrawal_unresolved")
        if others:
            gap = route.clearance_mm + scene.get("allowances", {}).get(key, 0.)
            if "pose" in scene.get("guide", {}) and key == scene["fitting"]["host"]:
                from .guide_pose import pose_loss

                gap += pose_loss(scene["guide"], _bounds(body))
            result = check_translation({key: body}, others, [(0., 0., 0.), motion], gap, 2048)
            checks.append(dict(body=key, required_mm=gap, **result))
            if result["status"] != "clear":
                obstacle = result.get("witness", {}).get("obstacle")
                if obstacle is not None and inventory[obstacle]["proxy"]:
                    failures.add("unresolved_neighbor_box")
                elif result["status"] == "blocked":
                    failures.add("withdrawal_blocked")
                else:
                    failures.add("withdrawal_unresolved")
    if pending:
        failures.add("unmatched_sliding_pair")
    return dict(request=route.model_dump(mode="json"), motion_mm=motion, moving=list(moving), fixed=list(fixed),
                sliding=slides, unmatched=sorted(pending), checks=checks, failures=sorted(failures),
                scope="external_pairs_after_unfastening", motion_authorized=False)


def check_fit(solid, scene, angle=None):
    if angle is not None:
        from .fitting_index import index_fitting

        scene = index_fitting(scene, angle)
    reg = scene["registration"]
    mounted = _mounted(solid, reg["pose"][:3])
    lo, hi = _bounds(mounted)
    failures, contacts = set(), []
    guide = None
    if "guide" in scene:
        from .channel_guide_fit import check_guide, check_seat_arc

        guide = check_guide(solid, scene["guide"])
        failures.update(guide["failures"])
    for key, obstacle, (a, b) in scene["obstacles"]:
        item = reg["inventory"][key]
        required = reg["clearances_mm"].get(item["path"], 0.)
        on_arc = guide is not None and key == scene["fitting"]["key"]
        if not on_arc:
            required += scene.get("allowances", {}).get(key, 0.)
        if not required and any(l > v+EPS or u > h+EPS for l, h, u, v in zip(lo, hi, a, b)):
            continue
        gap, volume = _distance(mounted, obstacle, (0., 0., 0.))
        if not all(math.isfinite(v) and v >= 0 for v in (gap, volume)):
            raise ValueError("indeterminate installed clearance")
        if not required and gap > EPS and not volume:
            continue
        issue = None
        if item["proxy"] and gap <= required+EPS:
            issue = "unresolved_neighbor_box"
        elif volume:
            issue = "installed_overlap"
        elif on_arc:
            arc = guide["seat_arc"] = check_seat_arc(scene, mounted, gap, required)
            if arc["status"] != "clear":
                issue = "fitting_angle_unresolved" if arc["status"] == "unresolved" else "installed_clearance"
        elif gap < required:
            issue = "installed_clearance"
        if issue:
            failures.add(issue)
        contacts.append(dict(member=key, path=item["path"], proxy=item["proxy"], gap_mm=gap,
                             required_mm=required, overlap_mm3=volume, issue=issue))
    report = dict(assembly_sha256=reg["assembly_sha256"], configuration=reg["configuration"],
                  checked_bodies=len(scene["obstacles"]), contacts=contacts)
    if "support" in scene:
        from .mount_support import check_mount_support

        support = report["mount_support"] = check_mount_support(solid, *scene["support"])
        failures.update(support["failures"])
    if guide is not None:
        report["guide_fit"] = guide
    if angle is not None:
        report["fitting"] = scene["fitting_report"]
        failures.update(report["fitting"]["failures"])
        if not failures and scene["fitting"]["outlet"]:
            from .fitting_index import check_outlet

            report["straight_hose"], _ = check_outlet(scene, mounted)
            failures.update(report["straight_hose"]["failures"])
    if scene.get("withdrawal") and not failures:
        report["withdrawal"] = _withdraw(mounted, scene)
        failures.update(report["withdrawal"]["failures"])
    return dict(report, failures=sorted(failures))
