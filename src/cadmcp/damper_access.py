"""Check one clearance profile against both mounted nuts at bounded clocking errors."""
import math
from decimal import Decimal

from .installed_tools import _check_bounds, _envelope
from .ir.assembly_resolve import matmul
from .learn.step_pair import _bounds, _mounted
from .locknut_access import EPS, LocknutAccess, _blank, _near, _swing, screen_access


def _clocking(tool, report, phase, obstacles):
    """Cover a *continuous* range of insertion directions, in addition to working swing."""
    report["phase_clear_deg"] = []
    if not report.get("bidirectional_deg"):
        return
    # The exact straight withdrawal sweep is a longer U. Its furthest corner
    # and the neighbor prefilter must both use that longer radius.
    length = tool.length_mm + tool.withdrawal_mm
    sweep = tool.model_copy(update=dict(length_mm=length))
    opening, origin = report["opening_mm"], report["axis_mm"]
    blank = _blank(sweep, opening)
    neighbors = _near(sweep, origin, obstacles, opening)
    for row in report["directions"]:
        a = row["angle_deg"]
        if a not in report["bidirectional_deg"]:
            continue
        row["clocking"] = _swing(sweep, origin, a-phase, 2*phase, blank, neighbors)
        if row["clocking"]["status"] == "clear":
            report["phase_clear_deg"].append(a)


def check_access(access, evidence, rear, front, obstacles, parts, boxes, load, records=None):
    excluded = {m.path for m in (evidence.damper, evidence.seat, evidence.collar, evidence.stop)}
    frame = evidence.reference_frame_mm
    proxies = {}
    for key, (_, _, matrix) in parts.items():
        if key in excluded:
            continue
        if key in access.neighbors:
            obj, = load(access.neighbors[key], 1)
            _check_bounds([obj], matrix, boxes[key])
            obstacles["exact/"+key] = _mounted(obj, matmul(frame, matrix)[:3])
        else:
            for i, box in enumerate(boxes[key]):
                name = f"box/{key}/{i}"
                obstacles[name] = _envelope(box, frame)
                proxies[name] = key
    saved = None
    if access.saved:
        if access.saved.native_sha256 in {m.source.native_sha256 for m in
                                          (evidence.damper, evidence.seat, evidence.collar, evidence.stop)}:
            raise ValueError("require independent gauge export")
        saved, = load(access.saved, 1)
    report = _screen(access, rear, front, obstacles, saved, proxies)
    if report["issues"] and access.alternate_nose_mm:
        depth = Decimal(str(access.nose_mm)) + Decimal(str(access.throat_mm))
        new_throat = float(depth - Decimal(str(access.alternate_nose_mm)))
        other = access.model_copy(update=dict(nose_mm=access.alternate_nose_mm, throat_mm=new_throat))
        if not math.isclose(other.nose_mm + other.throat_mm, access.nose_mm + access.throat_mm,
                            rel_tol=0., abs_tol=1e-10):
            raise ValueError("registration must preserve exact slot depth")
        trial = _screen(other, rear, front, obstacles, saved, proxies)
        trial["baseline"] = report
        if trial["specs"]:
            trial["specs"]["drawing"]["title_block"]["revision"] = "T2"
        access, report = other, trial
    if access.pair and not report["issues"]:
        from .damper_pair import screen_pair

        pair = screen_pair(access, report, evidence, rear, front, obstacles, parts, load, records)
        report["pair"] = pair
        if not pair["selected"]:
            report["issues"].append("paired_access_unproven")
    return report


def _screen(access, rear, front, obstacles, saved, proxies):
    phase = access.phase_error_deg
    # The uncertain hex and gauge start aligned and rotate together. For
    # obstacles, the union of the working arcs extends by phase on both sides.
    exclude = {"neighbors", "phase_error_deg", "swing_deg", "alternate_nose_mm", "pair"}
    tool = LocknutAccess(**access.model_dump(exclude=exclude), swing_deg=access.swing_deg+phase)

    def center(shape):
        low, high = _bounds(shape)
        return [(low[k]+high[k])/2 for k in (1, 2)]

    yz = center(rear)
    if math.dist(yz, center(front)) > EPS or math.dist(yz, center(obstacles["barrel"])) > EPS:
        raise ValueError("require concentric nuts and a centered damper barrel")
    reports, specs, issues = {}, None, []
    for key, nut, other in (("rear", rear, front), ("front", front, rear)):
        others = dict(obstacles, opposite_nut=other)
        result = screen_access(tool, nut, yz, others, saved)
        _clocking(tool, result, phase, others)
        candidate = result.pop("specs", None)
        if not result["phase_clear_deg"]:
            issues.append(key+"_access_unproven")
        if key == "rear":
            specs = candidate
        elif result["across_mm"] != reports["rear"]["across_mm"]:
            issues.append("different_hex_sizes")
        reports[key] = result
    if issues:
        specs = None
    else:
        across = reports["rear"]["across_mm"]
        specs["drawing"]["notes"].append(f"按对边 {across:g} 的六角锁母试算，实际锁紧角度待核。")
    return dict(issues=issues, specs=specs, nuts=reports, proxy_bodies=proxies,
                nose_mm=tool.nose_mm, throat_mm=tool.throat_mm,
                swing_deg=access.swing_deg, phase_error_deg=phase,
                scope="individual_fixed_plane_access_at_assumed_clocking",
                actual_clocking_verified=False, thread_advance_verified=False, human_access_verified=False,
                torque_verified=False, motion_authorized=False, production_release=False)
