"""Evaluate a change of rod insertion while retaining the nut seat and both station targets."""
from copy import deepcopy
import math
from pathlib import Path

from .cylinder_trial import CylinderTrial, match_bodies, signature
from .guided_axis import plan_guided_axis
from .ir import AssemblySpec
from .ir.assembly_resolve import translate
from .jaw_contact import _difference
from .learn.step_pair import _bounds, _common, _mounted, _overlap
from .learn.translation import check_translation
from .rod_engagement import _evaluate, _sheet
from .rod_probe import _nose_profile
from .traverse_trial import EPS


def _window(record, motion, layout):
    """Intersect thread and piston limits. Projection uncertainty is additional to drive errors."""
    shared = record["shared_window"]
    if not shared:
        return None
    g = record["geometry"]
    error = max(case["projection_range_mm"][1]-g["projection_mm"] for case in record["cases"].values())
    retract = extend = layout.min_drive_reserve_mm
    budget = layout.budget
    if budget:
        retract = max(retract, budget.retract_reserve_mm+budget.drive_error_mm)
        extend = max(extend, budget.extend_reserve_mm+budget.drive_error_mm)
    lo, hi = shared["range_mm"]
    for row in motion["ends"].values():
        back, front = row["end_reserves_mm"]
        lo = max(lo, g["projection_mm"] + retract + error - back)
        hi = min(hi, g["projection_mm"] + front - extend - error)
    if lo > hi:
        return None
    target = (lo+hi)/2
    return dict(range_mm=[lo, hi], trial_projection_mm=target, shift_mm=target-g["projection_mm"],
                additional_adjustment_mm=(hi-lo)/2, projection_error_mm=error,
                single_setting=hi-lo <= 1e-9, required_end_reserves_mm=[retract, extend])


def _verify_pose(drive, posed, group, vector, seat):
    shifts = {group["rod"]: vector, group["nut"]: seat}
    order = match_bodies(drive, [signature(s) for s in posed], shifts=shifts)
    errors = []
    for i, j in enumerate(order):
        solid = drive[i]
        if i in shifts:
            solid = _mounted(solid, translate(*shifts[i])[:3])
        errors.append(_difference(solid, posed[j]))
    if max(errors) > EPS:
        raise ValueError("adjusted cylinder material differs from the individual translations")
    return dict(reopened_body_order=order, volume_differences_mm3=errors)


def _sensitivity(case, geometry, motion, window):
    """Which independent bounds prevent allowing more positioning error at this setting?"""
    nominal = _evaluate(case.model_copy(update={"projection_error_mm": 0.}), geometry)
    p = geometry["projection_mm"]
    bounds = {"tap_end": geometry["tap_mm"]-geometry["minimum_reserve_mm"]-p}
    for label, row in nominal["interfaces"].items():
        lo, hi = row["projection_window_mm"]
        bounds[label+"_shallow"] = p-lo
        bounds[label+"_deep"] = hi-p
    back, front = window["required_end_reserves_mm"]
    for end, row in motion["ends"].items():
        retract, extend = row["end_reserves_mm"]
        bounds[end+"_retract"] = retract+window["shift_mm"]-back
        bounds[end+"_extend"] = extend-window["shift_mm"]-front
    limit = min(bounds.values())
    return dict(max_projection_error_mm=limit, error_headroom_mm=limit-case.projection_error_mm,
                limiting_constraints=[k for k, v in bounds.items() if abs(v-limit) <= 1e-9],
                bounds_mm=bounds)


def _assembly(original, setting, key, export, box):
    row = deepcopy(original)
    asm, files = row["assembly"], row["files"]
    drive, = [item for item in asm["components"] if item["id"] == "Drive"]
    name = Path(export.native).name
    if (name.casefold() in {k.casefold() for k in files} or
            export.native_sha256 in {f["sha256"] for f in files.values()}):
        raise ValueError("require a separate adjusted cylinder copy")
    prior = files.pop(drive["source"].removeprefix("file:"))
    if prior["configuration"] != export.configuration:
        raise ValueError("adjusted cylinder must retain the working configuration")
    files[name] = dict(sha256=export.native_sha256, configuration=export.configuration)
    drive["source"] = "file:"+name
    asm.update(name="Setting"+key.title(), part_no=setting.assembly_no+"-"+key.upper(), title="横移杆端调位试装")
    row.update(assembly=AssemblySpec(**asm).model_dump(mode="json"), rod_intersection_box_mm=box, readback=None)
    return row


def trial_setting(bridge, motion, axis, drive, parts, carriage, local, fixed, yz, continuous,
                  layout, mount, adjusted, gauge=None, gauge_records=None, counter=None, counter_records=None, *, shell=None):
    from .traverse_bridge import _capture

    plan = motion["bridge"]
    record = plan["rod_engagement"]
    q = bridge.rod_engagement
    setting = q.setting
    if setting.assembly_no == bridge.assembly_no:
        raise ValueError("assign an independent trial assembly number")
    window = _window(record, motion, layout)
    result = dict(basis=setting.basis, status="hold", window=window, ends={}, issues=[],
                  scope="working_range_geometry_only", thread_verified=False, load_verified=False,
                  motion_authorized=False, production_release=False, purchase_authorized=False)
    issues = result["issues"]
    if not window or record["conflicts"]:
        if adjusted:
            raise ValueError("cannot accept adjusted cylinders without a shared projection")
        issues.append("no_common_setting")
        return result
    if window["single_setting"]:
        issues.append("no_adjustment_margin")
    target, shift = window["trial_projection_mm"], window["shift_mm"]
    if abs(shift) <= EPS:
        if adjusted:
            raise ValueError("no distinct rod adjustment")
        issues.append("already_centred")
        return result
    if setting.low and setting.high and setting.low.cylinder.native_sha256 == setting.high.cylinder.native_sha256:
        raise ValueError("adjusted poses must be distinct")
    geometry = dict(record["geometry"], projection_mm=target)
    cases = {k: _evaluate(v, geometry) for k, v in q.cases.items()}
    if any(not case["current_meets_case"] for case in cases.values()):
        raise ValueError("candidate contradicts interval bounds")
    result["sensitivity"] = {k: _sensitivity(v, geometry, motion, window) for k, v in q.cases.items()}
    axis_check = plan_guided_axis(axis.model_copy(update={"projection_mm": target}), budget=layout.budget)
    issues.extend(axis_check["issues"])
    shape = _mounted(local, translate(*plan["offset_mm"])[:3])
    rod = _mounted(parts["Rod"], translate(shift, 0., 0.)[:3])
    overlap, common = _overlap(shape, rod)
    point = (round(_bounds(parts["Nut"])[1][0], 6), *yz)
    profile = _nose_profile(rod, point, plan["rod_diameter_mm"]/2, plan["saved"]["pilot_diameter_mm"]/2, target)
    if not profile or overlap <= EPS or abs(profile["expected_overlap_mm3"]-overlap) > EPS:
        raise ValueError("adjusted rod penetration outside the predicted tapped region")
    clearance = motion["clearance_mm"]
    path = [(end["extension_mm"], 0., 0.) for end in motion["ends"].values()]
    sweep = check_translation({"Rod": rod}, fixed, path, clearance, 1024)
    gap = check_translation({"Rod": rod}, {"Block": carriage}, [(0., 0., 0.), (0., 0., 0.)], clearance, 16)
    if sweep["status"] != "clear" or gap["status"] != "clear":
        issues.append("adjusted_rod_clearance")
    result.update(geometry=geometry, cases=cases, axis=axis_check, rod_clearance=sweep, runner_clearance=gap,
                  rod_model_overlap_mm3=overlap, nut_rod_model_overlap_mm3=_common(rod, parts["Nut"]),
                  profile=profile, drawings={})
    group = motion["group"]
    for key, end in motion["ends"].items():
        ext = end["extension_mm"]+shift
        vector = list(end["local_translation_mm"])
        vector[group["axis"]] += group["sign"]*shift
        reserves = [ext, axis.stroke_mm-ext]
        trial = CylinderTrial(source=mount.drive, drive=axis, body_count=len(drive), offset_mm=end["offset_mm"],
                              trial_projection_mm=target)
        row = dict(cylinder_request=trial.model_dump(mode="json"), offset_mm=end["offset_mm"],
                   extension_mm=ext, rod_translation_mm=vector, nut_translation_mm=end["local_translation_mm"],
                   end_reserves_mm=reserves, worst_end_reserves_mm=[r-window["projection_error_mm"] for r in reserves],
                   readback=None)
        result["ends"][key] = row
        candidate = getattr(setting, key)
        if not candidate:
            continue
        posed, checks = adjusted[key]
        row.update(_verify_pose(drive, posed, group, vector, end["local_translation_mm"]))
        box = [x+(end["extension_mm"] if i == 0 else 0.) for v in _bounds(common) for i, x in enumerate(v)]
        row.update(_assembly(plan["ends"][key], setting, key, candidate.cylinder, box))
        if candidate.readback:
            cap = _capture(row, candidate.readback, checks, overlap, continuous)
            row["readback"] = cap
            if not (cap["guide_consistent"] and cap["drive_bridge_volume_consistent"]
                    and cap["drive_bridge_box_consistent"] and not cap["other_interferences"]):
                issues.append(key+"_interference_evidence")
    if all(row["readback"] for row in result["ends"].values()):
        for key, row in result["ends"].items():
            sheet = _sheet(q, row, geometry, bridge.revision, [s for s in issues if s.endswith("_evidence")])
            sheet["notes"][4] = ("共同伸入量仅有单点，无调节余量，待改进。" if window["single_setting"]
                                 else "仅试算名义伸入量，实际有效牙另核。")
            result["drawings"][key] = sheet
    if setting.locknut_access:
        from .locknut_access import gauge_trial, screen_access

        if (not shell or not all(row["readback"] for row in result["ends"].values())
                or any(i.endswith("_evidence") for i in issues)):
            raise ValueError("require both verified end assemblies for nut access")
        directions = []
        pairs = []
        paired = setting.locknut_access.counterhold
        if paired and paired.turn:
            from .nut_turn import turn_limits, turn_sheet, turn_space

            result["turn"] = turn_limits(paired, setting.locknut_access.swing_deg, geometry,
                                         q.cases, result["sensitivity"])
            issues.extend(result["turn"]["issues"])
        for key, row in result["ends"].items():
            matrix = translate(motion["ends"][key]["extension_mm"], 0, 0)[:3]
            scene = dict(fixed | shell, Bridge=_mounted(shape, matrix), Block=_mounted(carriage, matrix),
                         Rod=_mounted(rod, matrix))
            nut = _mounted(parts["Nut"], matrix)
            access = screen_access(setting.locknut_access, nut, yz, scene, gauge)
            row["locknut_access"] = access
            if getattr(setting.locknut_access, key):
                access["trial"] = gauge_trial(setting.locknut_access, key, access, row, gauge, scene,
                                              (gauge_records or {}).get(key), overlap, continuous)
            directions.append(set(access.get("bidirectional_deg", [])))
            if holder := setting.locknut_access.counterhold:
                from .counterhold import paired_trial, screen_pair

                study = screen_pair(setting.locknut_access, access, nut, scene, plan["rod_diameter_mm"], counter)
                access["counterhold"] = study
                pairs.append({(p["rod_deg"], p["nut_deg"]) for p in study["pairs"] if p["clearance_proven"]})
                if getattr(holder, key):
                    study["trial"] = paired_trial(setting.locknut_access, key, row, access, study,
                                                  (counter_records or {}).get(key), overlap, continuous)
                    if holder.turn:
                        checks = turn_space(setting.locknut_access, access, study, key, scene, nut, result["turn"])
                        result["turn"]["ends"][key] = checks
                        checks["drawing"] = turn_sheet(q, bridge.revision, result["turn"], key, study["trial"])
                        if checks["issues"]:
                            issues.append(key+"_turn_space_unresolved")
        if pairs:
            result["common_tool_pairs"] = [dict(rod_deg=a, nut_deg=b) for a, b in sorted(set.intersection(*pairs))]
            if not result["common_tool_pairs"]:
                issues.append("no_common_counterhold_pair")
        result["common_access_deg"] = sorted(set.intersection(*directions))
        if not result["common_access_deg"]:
            issues.append("no_common_locknut_access")
    return result
