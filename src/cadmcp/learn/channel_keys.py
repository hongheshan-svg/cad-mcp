"""Re-screen selected screw stacks with the same key across every required seat."""
from decimal import Decimal

from ..counterbore_joint import CounterboreJoint, rank_screws
from ..hex_key import _screen_keys
from ..ir.assembly_resolve import apply
from .backing_layout import _placed
from .guide_pose import pose_loss
from .step_pair import _mounted
from .step_scene import EPS


def _head_sweep(q):
    loss = max(q.hex_key.radial_allowance_mm, q.screws.radial_allowance_mm)
    return Decimal(str(q.screws.head_diameter_mm)) + 2*Decimal(str(loss))


def recess_trials(q):
    """Try only the first permitted diameter with positive clearance. Recheck the whole blank."""
    choices, revised = list(q.choices), {}
    minimum = _head_sweep(q) + 2*Decimal(str(EPS))
    larger = min((v for v in q.key_recess_sizes_mm if Decimal(str(v)) > minimum), default=None)
    if larger is not None:
        for i, b in enumerate(q.choices):
            if Decimal(str(b.recess_mm)) > minimum:
                continue
            updated = b.model_copy(update={"recess_mm": larger, "total_cost": None})
            if any(existing.model_copy(update={"total_cost": None}) == updated for existing in choices):
                continue
            revised[len(choices)] = i
            choices.append(updated)
    return choices, revised


def _joint(q, row, poses):
    sites = []
    for name, matrix in poses.items():
        for site in row["sites"]:
            sites.append(dict(site, plate=name, tap="Tap", entry_mm=apply(matrix, site["entry_mm"]),
                              inward=[-r[2] for r in matrix[:3]]))
    return CounterboreJoint(**q.screws.model_dump(), sites=sites, tap_type="blind",
                            thread_depth_mm=q.thread_depth_mm)


def _backing_group(q, row, solid, layout):
    seats = _placed(layout, solid)
    poses = {k: r["backing_from_mount_mm"] for k, r in zip(seats, layout["registration"]["rows"], strict=True)}
    return _joint(q, row, poses), dict(seats, Tap=layout["backing"], **layout["neighbors"]), {}


def _installed_group(q, row, solid, scene):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    if row["blank"]["fitting_turn_deg"] is not None:
        from .fitting_index import index_fitting

        scene = index_fitting(scene, row["blank"]["fitting_turn_deg"])
    reg = scene["registration"]
    inventory = reg["inventory"].copy()
    shapes = {"Seat": _mounted(solid, reg["pose"][:3])}
    # Keep the indexed fitting and guided host inside conservative boxes when
    # pose is uncertain. A box hit can only exclude an angle, never prove a clash.
    for key, shape, bounds in scene["obstacles"]:
        loss = scene.get("allowances", {}).get(key, 0.)
        if "guide" in scene and inventory[key]["path"] == scene["fitting"]["request"].host_path:
            loss = max(loss, pose_loss(scene["guide"], bounds))
        if loss:
            low, high = bounds
            shape = BRepPrimAPI_MakeBox(gp_Pnt(*(x-loss for x in low)),
                                        gp_Pnt(*(x+loss for x in high))).Solid()
            inventory[key] = dict(inventory[key], proxy=True, expansion_mm=loss)
        shapes[key] = shape
    return _joint(q, row, {"Seat": reg["pose"]}), shapes, inventory


def _across_groups(driver, groups):
    common, continuous = [], []
    for pose in driver.poses:
        if all(pose.code in g["common_poses"] for g in groups.values()):
            common.append(pose.code)
            if all(pose.code in g["continuous_poses"] for g in groups.values()):
                continuous.append(pose.code)
    return dict(common_poses=common, continuous_poses=continuous, groups=groups)


def screen_keys(q, row, solid, scenes, layout):
    groups = {f"installation{i}": _installed_group(q, row, solid, scene)
              for i, scene in enumerate(scenes)}
    if layout:
        groups["backing"] = _backing_group(q, row, solid, layout)
    if not groups:
        raise ValueError("no installation for tool assessment")
    driver = q.hex_key
    trials = {}
    for option, result in zip(q.screws.options, row["screw_options"], strict=True):
        if result["failures"]:
            continue
        reports = {}
        for name, (joint, shapes, inventory) in groups.items():
            report = _screen_keys(joint, option, driver, shapes, inventory)
            report["plates"] = [s.plate for s in joint.sites]
            report["proxy_members"] = {k: dict(path=v["path"], expansion_mm=v.get("expansion_mm", 0.))
                                       for k, v in inventory.items() if v["proxy"]}
            reports[name] = report
        trial = trials[option.code] = _across_groups(driver, reports)
        if not trial["common_poses"]:
            result["failures"].append("no_common_hex_key")
    representative = next(iter(groups.values()))[0]
    ranking = rank_screws(representative, row["screw_options"])
    sweep = _head_sweep(q)
    margin = (Decimal(str(row["blank"]["recess_mm"]))-sweep)/2
    row["key_access"] = dict(scope="static_seats_after_hose_removal", driver=driver.model_dump(mode="json"),
                             trials=trials, stack_index=row["screw_index"], selected=ranking["selected"],
                             total_sites=sum(len(g[0].sites) for g in groups.values()),
                             head_sweep_mm=float(sweep), head_radial_margin_mm=float(margin),
                             tool_cost_compared=False, torque_verified=False, motion_authorized=False)
    row["screw_index"] = ranking["selected"]
    if row["screw_index"] is None:
        row["failures"].append("no_common_hex_key")


def export_keys(q, row, layout, solid):
    from .key_export import export_key_group

    option = q.screws.options[row["screw_index"]]
    trial = row["key_access"]["trials"][option.code]
    if q.backing_key_export.pose_code not in trial["common_poses"]:
        raise ValueError("exported key must cover every requested installation")
    joint, objects, _ = _backing_group(q, row, solid, layout)
    return export_key_group(q.backing_key_export, q.hex_key, joint, option, trial["groups"]["backing"], objects)
