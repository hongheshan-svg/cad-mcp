"""Nominal straight screw removal with product present and with the station empty."""
import math

from ..ir import PartSpec
from ..ir.resolve import resolve_part
from .step_pair import _bounds, _mounted, _common
from .tripod import TripodStudy, load_variants


def _bosses(part, offset, inverted):
    from .step_access import _cylinder

    sign = -1 if inverted else 1
    for boss in part.bosses:
        profile = boss["profile"]
        if profile.shape != "circle" or boss["face"] != "top":
            raise ValueError("expected cylindrical contact bosses")
        u, v = profile.data["center"]
        base = (offset[0]+u, offset[1]+sign*v, offset[2]+sign*boss["z0"])
        yield boss["name"], _cylinder(base, (0, 0, sign), profile.data["diameter"]/2, 0, boss["height"])


def _hits(probe, obstacles):
    """Report positive overlaps only. Contact and minimum working clearance remain unverified."""
    low, high = _bounds(probe)
    found = []
    for name, body in obstacles:
        a, b = _bounds(body)
        if any(r < s or t < u for r, s, t, u in zip(high, a, b, low)):
            continue
        volume = _common(probe, body)
        if not math.isfinite(volume) or volume < 0:
            raise ValueError("invalid extraction intersection")
        if volume > 1e-6:
            found.append(dict(name=name, volume_mm3=volume))
    return found


def _straight(assembly, seat, arm, screw, products, lift, overhead):
    """The generated frames point down at the seat, and in +Y at the slide."""
    from .step_access import _cylinder

    positions = {c["id"]: c["place"]["offset"] for c in assembly["components"]}
    head = screw["HeadD"]/2
    length = screw["HeadH"]+screw["Length"]
    pads = list(_bosses(seat, (0, 0, 0), False))
    front = min([seat.bbox.ymin, positions["Arm"][1]-arm.bbox.ymax,
                 *(_bounds(obj)[0][1] for _, obj in products)])
    states = []
    for raised in (False, True):
        dz = 0. if raised else -lift
        x, y, z = positions["Arm"]
        surface = z+dz
        tips = list(_bosses(arm, (x, y, surface), True))
        # With its tail just clear of the arm, the entire screw is above it.
        gap = overhead - surface - length
        rows = []
        for index in range(1, 5):
            key = "PlateBolt"+str(index)
            x, y, z = positions[key]
            run = y - front + length
            if run <= length:
                raise ValueError("invalid forward extraction envelope")
            probe = _cylinder((x, y, z+dz), (0, -1, 0), head, 0, run)
            web_low = surface-arm.thickness
            rows.append(dict(id=key, stroke_mm=run,
                             arm_tip_hits=_hits(probe, tips), pad_hits=_hits(probe, pads),
                             product_hits=_hits(probe, products),
                             arm_web_gap_mm=web_low-(z+dz+head),
                             seat_base_gap_mm=z+dz-head-seat.thickness))
        states.append(dict(lift_mm=lift if raised else 0., arm_extraction_margin_mm=gap, plate=rows))
    return states


def _lift_windows(assembly, seat_top, screw, length_error, lift, ceiling, travel, drive=None):
    """Sufficient vertical clearances only, empty seat and arm absent for lateral removal."""
    positions = {c["id"]: c["place"]["offset"] for c in assembly["components"]}
    margin = travel["fixed_gap_mm"]+travel["lift_error_mm"]
    top = positions["Arm"][2]-lift
    lowest = min(positions["PlateBolt"+str(i)][2] for i in range(1, 5))-lift
    upper = min(lift, ceiling-top-screw["HeadH"]-screw["Length"]-length_error-margin)
    lower = max(0., seat_top+screw["HeadD"]/2+margin-lowest)
    result = dict(arm_screw_lift_mm=[0., upper] if upper >= 0 else None,
                  plate_screw_lift_without_arm_mm=[lower, lift] if lower <= lift else None,
                  shared_lift_mm=[lower, upper] if lower <= upper else None,
                  required_margin_mm=margin, empty_seat_only=True, motion_verified=False)
    if drive is not None:
        # Require a stroke reaching the maintenance position after removing the arm.
        # The upper bound applies during operation with the drive attached.
        required = max(lower, drive["lower_mm"])
        limit = drive["upper_mm"]
        result["drive_and_service"] = dict(
            basis="empty_seat_top_plane_sufficient_bound", direct_path_verified=False,
            plate_service_sufficient_lift_mm=lower, stroke_min_mm=required, stroke_max_mm=limit,
            stroke_interval_mm=[required, limit] if required <= limit else None,
            height_shortfall_mm=max(0., required-limit),
            max_projection_mm=limit+drive["projection_mm"]-required,
            listed_strokes_mm=[r["stroke_mm"] for r in drive["trials"]
                               if not r["rejected_by"] and required <= r["stroke_mm"] <= limit])
    return result


def seat_window(assembly, lift, travel, screw, base, bosses, x_error):
    """Sweep the head along the entire Y line. Require clearance above each expanded XZ box."""
    positions = {c["id"]: c["place"]["offset"] for c in assembly["components"]}
    radius = screw["HeadD"]/2+travel["fixed_gap_mm"]
    rows = []
    for i in range(1, 5):
        key = f"PlateBolt{i}"
        x, _, z = positions[key]
        low = z-lift-travel["lift_error_mm"]
        limits = [("base", base+radius-low)]
        for name, u, diameter, top in bosses:
            dx = max(0., abs(x-u)-diameter/2-x_error)
            if dx < radius:
                limits.append((name, top+math.sqrt((radius-dx)*(radius+dx))-low))
        obstacle, minimum = max(limits, key=lambda row: row[1])
        rows.append(dict(id=key, limiting_feature=obstacle, minimum_lift_mm=max(0., minimum),
                         lift_reserve_mm=lift-minimum))
    required = max(r["minimum_lift_mm"] for r in rows)
    return dict(basis="empty_seat_full_y_projection_without_arm", relative_x_error_mm=x_error,
                direct_path_verified=False, holes=rows, minimum_lift_mm=required,
                selected_lift_sufficient=lift >= required)


def assess_removal(result, paths, *, x_error=0.):
    """Re-read only previously authorized, hash-bound product variants. Do not infer a safe sequence."""
    slide = result["slide"]
    report = dict(status="hold", production_release=False, service_authorized=False,
                  method="nominal_axial_head_envelope", assemblies=[],
                  pending=["driver_and_holder", "external_machine", "retention", "tolerances", "side_exit"])
    arm = resolve_part(PartSpec(**slide["trial_jobs"][0]["part"]))
    fixings = slide["fixings"]
    screw = fixings["part"]["parameters"]
    length_error = fixings["options"][fixings["selected"]]["length_error_mm"]
    tasks = {r["task"]["model"]: r for r in result["results"]}
    seats = {j["part"]["name"]: j["part"] for j in result["trial_jobs"]}
    for trial, assembly in zip(result["service_trials"], slide["assemblies"], strict=True):
        model = assembly["components"][0]["source"].removeprefix("part:")
        task = tasks[model]
        seat = resolve_part(PartSpec(**seats[model]))
        req = TripodStudy(**task["request"])
        names = task["task"]["alternatives"]
        bodies, _ = load_variants([paths[name] for name in names], req)
        x, y = req.origin_xy_mm
        products = []
        for name, body, plane in zip(names, bodies, task["layout"]["plane_z_mm"], strict=True):
            if name in trial["alternatives"]:
                frame = [[1, 0, 0, -x], [0, -1, 0, y], [0, 0, -1, plane+seat.bbox.zmax]]
                products.append((name, _mounted(body, frame)))
        if not products or len(products) != len(trial["alternatives"]):
            raise ValueError("missing installed product variant")
        travel = result["clamp"]["trial"]["travel"]
        ceiling = seat.bbox.zmax+travel["overhead_z_mm"]
        states = _straight(assembly, seat, arm, screw, products, trial["lift_mm"], ceiling)
        windows = _lift_windows(assembly, seat.bbox.zmax, screw, length_error, trial["lift_mm"], ceiling, travel,
                                slide.get("drive_clearance"))
        bosses = [(b["name"], b["profile"].data["center"][0], b["profile"].data["diameter"],
                   b["z0"]+b["height"]) for b in seat.bosses]
        windows["seat_projection"] = seat_window(assembly, trial["lift_mm"], travel, screw, seat.thickness,
                                                 bosses, x_error)
        if bounds := windows.get("drive_and_service"):
            # A localized pad need not intersect the path even below its top plane.
            # Keep the actual nominal overlap separate from the sufficient bound.
            bounds["raised_pad_overlaps"] = [dict(id=r["id"], hits=r["pad_hits"])
                                              for r in states[-1]["plate"] if r["pad_hits"]]
        report["assemblies"].append(dict(model=assembly["name"], poses=states, vertical_clearance=windows,
                                         arm_blocks_direct_pull=any(r["arm_tip_hits"] or r["arm_web_gap_mm"] <= 0
                                                                    for s in states for r in s["plate"])))
    return report
