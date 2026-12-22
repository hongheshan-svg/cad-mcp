"""Build a new stepped-pilot blank, without threads or rated vacuum hardware."""
import base64
import hashlib
import math

from ..cup_redesign import pitch_screen
from ..standards import tapped_size
from ..traverse_trial import _walls
from .bench_export import _roundtrip
from .channel_export import _solid
from .cup_seat_trial import EPS, _blank, registered_bores
from .pickup_surface import _ring
from .step_pair import _bounds, _common, _volume


def _verify_rows(actual, expected):
    if len(actual) != len(expected) or any(math.dist(a, b) > EPS for a, b in
                                           zip(sorted(actual), sorted(expected), strict=True)):
        raise ValueError("unexpected pilot or transverse hole geometry")


def _geometry(q, option, original, blank, holes, height, pitch, shift=0.):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from .step_access import _cylinder

    spec = q.redesign
    x, z, _, low, high = holes[0]
    mid = (x+holes[1][0])/2+shift
    front = low-height
    step = high if option.through_pilot else high-spec.rear_pilot_depth_mm
    a = tapped_size(option.front.male_thread)[1]
    b = tapped_size(spec.rear.male_thread)[1]
    radius = spec.boss_diameter_mm/2
    back = _bounds(blank)[1][1]
    part = blank
    expected = []
    for cx in (mid-pitch/2, mid+pitch/2):
        def cylinder(r, start, end):
            return _cylinder((cx, 0., z), (0., 1., 0.), r, start, end)

        base = cylinder(radius, low, high)
        if abs(_common(blank, base)-_volume(base)) > .001:
            raise ValueError("boss lacks full support")
        if back > high+EPS:
            tool = cylinder(spec.rear.tool_radius_mm+spec.radial_error_mm, high, back+1)
            if _common(blank, tool) > EPS:
                raise ValueError("rear tool intersects seat")
        part = _solid(BRepAlgoAPI_Fuse(part, cylinder(radius, front, low)).Shape())
        part = _solid(BRepAlgoAPI_Cut(part, cylinder(a/2, front-.001, high+.001)).Shape())
        expected.append((cx, z, a, front, step))
        if not option.through_pilot:
            part = _solid(BRepAlgoAPI_Cut(part, cylinder(b/2, step, high+.001)).Shape())
            expected.append((cx, z, b, step, high))
    restored, raw = _roundtrip({"Seat": part})
    trial = restored["Seat"]
    after = sorted(_walls(trial, 1))
    _verify_rows(after, expected)
    for axis in (0, 2):
        _verify_rows(list(_walls(trial, axis)), list(_walls(original, axis)))
    predicted = _volume(blank)+math.tau*(height*radius**2-(step-front)*(a/2)**2-(high-step)*(b/2)**2)
    volume = _volume(trial)
    if abs(volume-predicted) > .001:
        raise ValueError("unexpected material change")
    delta = volume-_volume(original)
    result = dict(original_sha256=q.seat_trial.seat.sha256, sha256=hashlib.sha256(raw).hexdigest(),
                  pitch_mm=pitch, original_holes_mm=holes, new_holes_mm=after, volume_mm3=volume,
                  delta_mm3=delta, delta_g=delta*spec.density_kg_m3/1e6, transverse_holes_preserved=True,
                  new_build_only=True, pilots_only=True, assembly_verified=False, production_release=False)
    if spec.export_step:
        result["step_base64"] = base64.b64encode(raw).decode("ascii")
    return result


def _apply_screen(row, screen, name, option, *, second=False):
    allowed = screen["options"][name]["trial_indices"]
    for i, check in enumerate(row["checks"]):
        point = screen["pitches"][i]
        if abs(point["pitch_mm"]-check["pitch_mm"]) > EPS:
            raise ValueError("registered pickup pitch changed")
        if second:
            land = (point["exclusive_outer_mm"]-option.max_lip_mm)/2
            arm = point["moment_arm_margin_mm"]
            check.update(regrip_footprint_mm=land, regrip_arm_mm=arm)
            if i in allowed and not check["issues"]:
                check["min_margin_mm"] = min(check["min_margin_mm"], arm, land)
        if i not in allowed:
            check["issues"].append("regrip_excluded" if second else "reselection_excluded")
        elif diameter := option.vacuum.effective_diameter_mm:
            for cup, pressure in zip(point["cups"], option.vacuum.minimum_kpa, strict=True):
                if cup["demand_N"] >= math.pi*diameter**2*pressure/4000:
                    check["issues"].append("regrip_effective_area" if second else "effective_area_with_shear")
                    break
        if check["issues"]:
            check["min_margin_mm"] = None


def review_replacements(q, seat, trials, duty, left, right, *, regrip=None, second_shift=0.):
    holes, depths = registered_bores(q, seat)
    if max(depths)-min(depths) > q.tolerance_mm:
        raise ValueError("inconsistent seat to lip distances")
    blank = _blank(seat, holes)
    spec = q.redesign
    options = {}
    for name, option in spec.options.items():
        row = pitch_screen(q, option, trials, duty, depths, holes[0][4]-holes[0][3])
        options[name] = row
        if q.vacuum.reselection:
            screen = duty["reselection"]["scenarios"]["registered"]
            _apply_screen(row, screen, name, option)
            if regrip:
                _apply_screen(row, regrip[1]["registered"], name, option, second=True)
        row["local_trial_index"] = None
        eligible = [i for i, c in enumerate(row["checks"]) if not c["issues"]]
        ranked = sorted(eligible, key=lambda i: (-row["checks"][i]["min_margin_mm"],
                                                  abs(trials[i]["each_shift_mm"])))
        # Limit solid reconstruction work. Preserve every failed attempt and never
        # substitute a lighter payload or a phased motion to make a seat.
        row["pending_indices"] = ranked[3:]
        for i in ranked[:3]:
            check = row["checks"][i]
            pitch = check["pitch_mm"]
            rings = [_ring(face, pitch, option.nominal_lip_mm/2) for face in (left, right)]
            check["source_ring"], check["destination_ring"] = rings
            if regrip:
                check["regrip_ring"] = _ring(regrip[0], pitch, option.nominal_lip_mm/2)
                rings.append(check["regrip_ring"])
            if any(r["missed"] or r["max_gap_mm"] > q.tolerance_mm for pair in rings for r in pair):
                check["issues"].append("trial_ring_conflict")
            else:
                try:
                    first = _geometry(q, option, seat, blank, holes, row["boss_height_mm"], pitch)
                    if second_shift:
                        row["second_seat_trial"] = _geometry(q, option, seat, blank, holes,
                                                             row["boss_height_mm"], pitch, second_shift)
                    row["seat_trial"] = first
                except ValueError as exc:
                    check["issues"].append("seat_geometry")
                    check["geometry_failure"] = str(exc)
            if not check["issues"]:
                row["local_trial_index"] = i
                row["pending_indices"] = []
                break
            check["min_margin_mm"] = None
    return dict(conditions=spec.model_dump(mode="json"), seat_to_lip_mm=depths, options=options,
                status="hold", preferred=None, purchase_authorized=False, assembly_verified=False,
                motion_authorized=False, production_release=False)
