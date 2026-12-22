"""Join the incoming tip, a fixed-depth steering dwell and the through-bore command."""
import math


def command(spec, lead, entry, req):
    cut = spec.pin_lead
    stop = cut.stop
    control = spec.pin_entry.centering
    row = lead["rows"][lead["eligible"][0]]
    target = entry["target_yz_mm"]
    tilt = math.sin(math.radians(spec.pin_entry.travel_tilt_deg))
    lever = entry["grip_lever_mm"]
    residual = control.residual_mm or 0.
    err = stop.tracking_error_mm
    initial = cut.entry_offset_mm
    approach = req["center_error_mm"] + lever*tilt
    # entry_offset_mm is the total incoming TIP error, not a second
    # independent error to add to the measured gripper-centre scatter.
    reach = initial + lever*tilt + residual + err
    final = math.hypot(*target) + residual + lever*tilt
    needed = reach + math.hypot(*target)
    shallow = stop.depth_mm-stop.depth_error_mm
    deep = stop.depth_mm+stop.depth_error_mm
    issues = []
    if control.mode != "controlled":
        issues.append("controlled_dwell_required")
    if approach > initial+1e-9:
        issues.append("tip_error_understated")
    if shallow < cut.free_depth_mm-1e-9:
        issues.append("dwell_before_capture")
    if deep >= row["free_depth_mm"]-1e-8:
        issues.append("dwell_too_deep")
    if needed >= control.range_mm-1e-8:
        issues.append("dwell_travel")
    limits = {}
    for axis, offset in zip("yz", target, strict=True):
        for suffix, sense in (("minus", -1), ("plus", 1)):
            name = axis+"_"+suffix
            limit = getattr(stop, name).capacity()
            # Cover both the incoming dwell move and the normal feed.
            extent = max(reach, entry["incoming_mm"]+residual)+sense*offset
            reserve = limit["usable_mm"]-max(0., extent)
            limits[name] = dict(**limit, required_mm=max(0., extent), reserve_mm=reserve)
            if reserve <= 1e-8:
                issues.append("dwell_"+name)
    ceiling = initial+min(control.range_mm-needed, *(v["reserve_mm"] for v in limits.values()))
    return dict(issues=issues, travel_required_mm=needed, travel_reserve_mm=control.range_mm-needed,
                travel_only_tip_limit_mm=ceiling,
                tip_error_required_mm=approach, final_tip_offset_mm=final,
                depth_interval_mm=[shallow, deep], limits=limits,
                envelope_offset_mm=max(initial, final)+err, target_yz_mm=target,
                movement_authorized=False, installation_verified=False)
