"""Screen a rail shift against seated screw holes and trial a fixed-pattern longer rail."""
import base64
import hashlib
import math

from ..fork_guide import guide_limits
from ..ir.assembly_resolve import invert_rigid, translate
from ..traverse_trial import _walls
from .bench_export import _roundtrip
from .channel_export import _solid
from .fork_guide import _end_faces, check_fork_guide
from .step_pair import _bounds, _mounted, _volume
from .translation import _distance

EPS = 1e-5
ZERO = (0., 0., 0.)


def _holes(fit, rail, support, *, capture=None):
    bottom, top = [pt[1] for pt in _bounds(rail)]
    if abs(_bounds(support)[1][1]-bottom) > EPS or _distance(rail, support, ZERO)[1]:
        raise ValueError("unseated rail support")
    bores = _walls(rail, 1)
    pilots = [w for w in _walls(support, 1) if abs(w[2]-fit.pilot_mm) <= EPS and abs(w[4]-bottom) <= EPS]
    holes = []
    used = set()
    for x, z, head, shoulder, opening in sorted(bores):
        if abs(opening-top) > EPS:
            continue
        stems = [w for w in bores if math.dist(w[:2], (x, z)) <= EPS and abs(w[4]-shoulder) <= EPS]
        if len(stems) != 1 or not stems[0][2] < head:
            raise ValueError("require a stepped screw bore at each rail opening")
        stem = stems[0][2]
        radius = min(stem-fit.shank_mm, head-fit.head_mm)/2-fit.radial_loss_mm
        matches = [w for w in pilots if math.dist(w[:2], (x, z)) <= radius+EPS]
        if radius < 0 or len(matches) != 1 or matches[0] in used:
            raise ValueError("rail screw lacks unique radial clearance")
        pilot = matches[0]
        used.add(pilot)
        if capture is not None:
            capture.append(pilot)
        dz = math.sqrt(max(0., radius**2-(x-pilot[0])**2))
        holes.append(dict(x_mm=x, z_mm=z, through_mm=stem, counterbore_mm=head,
                          shift_mm=[pilot[1]-z-dz, pilot[1]-z+dz]))
    if len(holes) != fit.hole_count:
        raise ValueError("rail hole count differs from installed pattern")
    return holes


def _lengthen(rail, amounts):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Vec

    result = rail
    expected = _volume(rail)
    for point, amount, sign in zip(_bounds(rail), amounts, (-1, 1)):
        if not amount:
            continue
        z = point[2]
        faces = _end_faces(rail, z, sign)
        if len(faces) != 1:
            raise ValueError("require a single planar rail end section")
        face = _mounted(faces[0], translate(0., 0., z)[:3])
        extra = BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., sign*amount)).Shape()
        expected += _volume(extra)
        result = _solid(BRepAlgoAPI_Fuse(result, extra).Shape())
    if not math.isclose(_volume(result), expected, abs_tol=.001, rel_tol=1e-7):
        raise ValueError("rail end extension volume mismatch")
    return result


def trial_rail(fit, drive, result, limits, support, plate, sources, *, capture=None):
    g = drive.guide
    rail, block, stops, bracket = sources
    local = invert_rigid(g.backing_from_rail_mm)
    if math.dist(local[2][:3], result["extension_direction"]) > 1e-7:
        raise ValueError("require rail local +Z along transverse extension")
    support = _mounted(support, local[:3])
    holes = _holes(fit, rail, support)
    window = [max(h["shift_mm"][0] for h in holes), min(h["shift_mm"][1] for h in holes)]
    need = limits["rail_shift_range_after_retreat_mm"]
    low, high = limits["rail_shift_bounds_mm"]
    shift = [max(low, window[0]), min(high, window[1])]
    report = dict(basis=fit.basis, holes=holes, hole_shift_range_mm=window, production_release=False,
                  supply_verified=False, motion_authorized=False, thread_verified=False, trial=None)
    if need and shift[0] <= shift[1]:
        return dict(report, common_shift_range_mm=shift)
    report["common_shift_range_mm"] = None
    amounts = [math.ceil(max(0., n)/fit.increment_mm)*fit.increment_mm for n in (-high, low)]
    report["extension_mm"] = amounts
    if sum(amounts) > fit.max_extension_mm+EPS or not any(amounts):
        return dict(report, reason="extension_outside_trial")
    longer = _lengthen(rail, amounts)
    rail_ends = [v[2] for v in _bounds(longer)]
    seat = [v[2] for v in _bounds(support)]
    if rail_ends[0] < seat[0]-EPS or rail_ends[1] > seat[1]+EPS:
        return dict(report, reason="outside_support_extent")
    reopened, raw = _roundtrip({"Rail": longer})
    checked = reopened["Rail"]
    if _holes(fit, checked, support) != holes or not math.isclose(
            _volume(checked), _volume(longer), rel_tol=1e-6, abs_tol=.001):
        raise ValueError("modified rail lost hole registration or volume on readback")
    # A minimum retreat puts the operating position exactly on its tolerance boundary.
    # Recompute both limits for the longer rail and intersect with the bolt's straight wall.
    original = result["guide"]
    ends = original["rail_mm"]
    shifted = [ends[0]-amounts[0], ends[1]+amounts[1]]
    allowed = guide_limits(drive, result, shifted, original["block_spans_mm"],
                           original["stop"]["gap_mm"])["stop_side_gap_range_mm"]
    if not allowed:
        return dict(report, reason="no_stop_range")
    fixed = original["mount"]
    front, rear = fixed["original"]["straight_margins_mm"]
    low = max(-front, fixed["original_gap_mm"]-allowed[1])
    high = min(rear, fixed["original_gap_mm"]-allowed[0])
    if high-low <= EPS:
        return dict(report, reason="no_stop_adjustment_width")
    advance = (low+high)/2
    mount = g.stop_mount
    trial_mount = mount.model_copy(update=dict(advance_mm=advance))
    candidate = g.model_copy(update=dict(stop_mount=trial_mount))
    try:
        after = check_fork_guide(drive.model_copy(update=dict(guide=candidate)), result,
                                 checked, block, stops, plate, bracket=bracket)
    except ValueError as exc:
        return dict(report, reason="guide_recheck_failed", detail=str(exc))
    installed = _mounted(checked, g.backing_from_rail_mm[:3])
    obstacles = [_mounted(s, g.backing_from_stop_mm[:3]) for s in stops]
    i = after["stop"]["stop_body_index"]
    sign = 1 if g.toward == "retract" else -1
    move = translate(*(sign*advance*v for v in result["extension_direction"]))
    obstacles[i] = _mounted(obstacles[i], move[:3])
    obstacles.append(_mounted(bracket, mount.backing_from_part_mm[:3]))
    clearances = [_distance(installed, obj, ZERO) for obj in obstacles]
    if any(overlap or gap <= EPS for gap, overlap in clearances):
        return dict(report, reason="rail_stop_conflict")
    trial = dict(length_mm=rail_ends[1]-rail_ends[0], rail_ends_mm=rail_ends, support_extent_mm=seat,
                 advance_from_original_mm=advance, advance_range_mm=[low, high],
                 rail_stop_gap_mm=min(x[0] for x in clearances),
                 limits=after["limits"], stop=after["stop"], reference_pairs=after["reference_pairs"],
                 issues=after["issues"], hole_count=len(holes), scope="local_rail_profile_trial",
                 production_release=False, motion_authorized=False, sha256=hashlib.sha256(raw).hexdigest())
    if fit.export_step:
        trial["step_base64"] = base64.b64encode(raw).decode("ascii")
    report["trial"] = trial
    if capture is not None:
        after["sources"]["rail"] = trial["sha256"]
        capture.update(rail=checked, guide=after)
    return report
