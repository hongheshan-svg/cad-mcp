"""Check moving stepped OD against a fixed STEP in the reviewed part's local frame."""
from .port_body import _turned
from .port_envelope import _placed_source
from .step_pair import _bounds, _common, _require_solid


def _swept_od(profile, shift):
    """Union of axial cylinder sweeps as a single revolved maximum-radius profile."""
    spans = [(p.start_mm+min(shift, 0), p.end_mm+max(shift, 0), p.diameter_mm/2)
             for p in profile]
    cuts = sorted({x for a, b, _ in spans for x in (a, b)})
    stations = []
    for a, b in zip(cuts, cuts[1:]):
        radius = max(r for left, right, r in spans if left <= a and right >= b)
        if stations and stations[-1][1] == radius:
            stations[-1] = (b, radius)
        else:
            stations.extend([(a, radius), (b, radius)])
    return _require_solid(_turned((0, 0, 0), (1, 0, 0), stations))


def _host_path(neighbor, host, outer, side, shift, thread):
    """Bound every rotation by the full stock OD. Never treat the pilot as a real thread."""
    from .port_envelope import _outer_faces

    major = thread["diameter_mm"]
    if len(outer) != 1 or outer[0][5:] != (major, major):
        raise ValueError("thread_sweep_requires_single_constant_od")
    a, b = outer[0][3:5]
    low, high = _bounds(neighbor)
    positive = side == "from_high_x"
    left, right = (a, round(high[0], 6)) if positive else (round(low[0], 6), b)
    if not a <= left < right <= b:
        raise ValueError("thread_entry_outside_host")
    inside = _outer_faces(neighbor.Reversed()).get((0, 0), set())
    pilots = [r for start, end, r, s in inside
              if (start, end) == (left, right) and 0 < r == s < major/2]
    if len(pilots) != 1:
        raise ValueError("unverified_coaxial_pilot")
    radius, = pilots
    # Extend the starting shift to clear the entire host as well as the insert.
    shift = max(shift, high[0]-a) if positive else min(shift, low[0]-b)
    start, end = a+min(0, shift), b+max(0, shift)

    def cylinder(lo, hi, r):
        return _require_solid(_turned((0, 0, 0), (1, 0, 0), [(lo, r), (hi, r)]))

    total = _common(neighbor, cylinder(start, end, major/2))
    zone = _common(neighbor, cylinder(left, right, major/2))
    core = _common(neighbor, cylinder(left, right, radius))
    final = _common(neighbor, host)
    if total+1e-7 < max(zone, final) or zone+1e-7 < core:
        raise ValueError("inconsistent_thread_envelope")
    outside = max(0, total-zone)+core
    return dict(status="outside_zone_risk" if outside > 1e-7 else "thread_zone_only",
                start_shift_mm=shift, zone_x_mm=[left, right], pilot_diameter_mm=2*radius,
                axial_overlap_mm=right-left, pitch_intervals=(right-left)/thread["pitch_mm"],
                final_solid_overlap_mm3=final, swept_stock_overlap_mm3=total,
                outside_zone_mm3=outside, outside_zone_threshold_mm3=1e-7,
                tooth_profile_verified=False, production_release=False)


def review_neighbor(profile, sweep, source, data, host_check=None, *, hollow=None):
    from .hollow_sweep import EPS, check_path, sweep_solid
    neighbor, matrix, digest = _placed_source(source, data)
    low, high = _bounds(neighbor)
    final = _common(neighbor, _swept_od(profile, 0))
    report = dict(sha256=digest, origin=source.origin, basis=source.basis, matrix=matrix,
                  bounds_mm=[low, high], final_envelope_overlap_mm3=final,
                  scope="moving_solid_od_only_in_part_frame", production_release=False)
    if hollow:
        host, bore = hollow
        final_hollow = _common(neighbor, sweep_solid(_swept_od(profile, 0), bore, 0))
        report.update(final_hollow_overlap_mm3=final_hollow,
                      sweep_geometry="nominal_hollow_continuous_axial_translation")
    for side, shift in (("from_low_x", min(low[0], sweep["x_min_mm"])-profile[-1].end_mm),
                        ("from_high_x", max(high[0], sweep["x_max_mm"])-profile[0].start_mm)):
        od = _swept_od(profile, shift)
        volume = _common(neighbor, od)
        if volume + 1e-7 < final:
            raise ValueError("neighbor_sweep_inconsistent")
        details = {}
        if hollow:
            details = check_path(od, bore, shift, neighbor, host, volume, final_hollow)
            blocked = details["swept_hollow_overlap_mm3"] > EPS
            seated = final_hollow > EPS
        else:
            blocked, seated = volume > 0, final > 0
        host_clear = (sweep[side]["status"] == "nominal_land_clear_at_min_bore"
                      and details.get("host_swept_hollow_overlap_mm3", 0) <= EPS)
        if seated:
            state = "final_hollow_overlap" if hollow else "final_envelope_overlap"
        elif blocked:
            state = "path_hollow_overlap" if hollow else "path_envelope_overlap"
        elif not host_clear:
            state = "bore_risk"
        else:
            state = "nominal_candidate"
        report[side] = dict(start_shift_mm=shift, swept_envelope_overlap_mm3=volume,
                            fixed_host_status=state, host_clear=host_clear,
                            neighbor_clear=not blocked and not seated, **details)
    sides = ("from_low_x", "from_high_x")
    report["insert_last_candidates"] = [
        side for side in sides if report[side]["fixed_host_status"] == "nominal_candidate"]
    # With the insert seated, only its motion relative to the neighbor is tested.
    # The host itself may require a thread, key or fixture path of its own.
    report["preassembly_trials"] = [
        dict(insert_into_host=first, approach_neighbor=second, host_neighbor_path="unchecked")
        for first in sides if report[first]["host_clear"]
        for second in sides if report[second]["neighbor_clear"]]
    if host_check:
        report["scope"] = "moving_solid_od_and_host_stock_in_part_frame"
        host, rows, thread = host_check
        report["thread_companion"] = thread
        outer = [tuple(row) for row in rows if row[0] == "外圆"]
        for trial in report["preassembly_trials"]:
            side = trial["approach_neighbor"]
            if "host_path" not in report[side]:
                report[side]["host_path"] = _host_path(
                    neighbor, host, outer, side, report[side]["start_shift_mm"], thread)
            trial["host_neighbor_path"] = report[side]["host_path"]["status"]
    if hollow:
        from ..order_sheet import order_sheet, retention_sheet
        from .axial_retention import axial_retention
        from .port_body import axial_section

        report["scope"] = "continuous_hollow_insert_and_host_stock" if host_check else "continuous_hollow_insert_only"
        screened = [t for t in report["preassembly_trials"] if t["host_neighbor_path"] == "thread_zone_only"]
        report["screened_preassembly"] = screened
        if len(screened) == 1 and not report["insert_last_candidates"]:
            insert = sweep_solid(_swept_od(profile, 0), bore, 0)
            path = report[screened[0]["approach_neighbor"]]["host_path"]
            report["axial_retention"] = axial_retention(profile, bore, insert, host, neighbor, screened[0], path)
            try:
                sections = axial_section(host), axial_section(insert), axial_section(neighbor)
                report["order_preview_svg"] = order_sheet(*sections, report, screened[0])
                report["retention_preview_svg"] = retention_sheet(*sections, report)
            except (ValueError, RuntimeError) as exc:
                report["order_preview_issue"] = str(exc)
    return report


def neighbor_labels(report):
    captions = {"final_envelope_overlap": "到位包络相交", "path_envelope_overlap": "途中包络相交",
                "bore_risk": "本体孔受限", "nominal_candidate": "名义候选"}
    captions.update(final_hollow_overlap="到位实体相交", path_hollow_overlap="途中实体相交")
    thread = report.get("thread_companion")
    suffix = "　核对本体外圆包络及移动件" if thread else "　仅核移动件实心外包络"
    if report.get("sweep_geometry"):
        suffix = "　中空件连续轴向扫掠"
    yield "固定邻件 STEP　"+report["sha256"][:12]+suffix
    low, high = (report[k]["fixed_host_status"] for k in ("from_low_x", "from_high_x"))
    yield f"邻件在位　沿 +X 装入 {captions[low]}　沿 −X 装入 {captions[high]}"
    if not report["insert_last_candidates"] and len(report["preassembly_trials"]) == 1:
        trial, = report["preassembly_trials"]
        arrows = {"from_low_x": "+X", "from_high_x": "−X"}
        first, second = arrows[trial["insert_into_host"]], arrows[trial["approach_neighbor"]]
        if trial["host_neighbor_path"] == "outside_zone_risk":
            yield "预装本体扫掠超出螺纹区，须复核干涉。"
        else:
            note = "牙型待核" if thread else "本体路径待核"
            yield f"试装候选　先沿 {first} 装入本体，再沿 {second} 接近邻件。{note}。"
    if thread:
        refs = thread["referenced_parts"]
        ref = refs[0] if len(refs) == 1 and len(refs[0]) <= 25 else "见源图"
        caption = "图号相符" if thread["reverse_reference"] == "matched" else "配作待核"
        yield f"邻图同螺距　反向引用 {ref}　{caption}"
        paths = [report[k]["host_path"] for k in ("from_low_x", "from_high_x") if "host_path" in report[k]]
        if len(paths) == 1:
            path, = paths
            yield (f"简化区长 {path['axial_overlap_mm']:g} mm　"
                   f"区外包络相交 {path['outside_zone_mm3']:.5g} mm³　有效牙长待核")
        else:
            yield "无唯一预装方向，本体路径另核。"
