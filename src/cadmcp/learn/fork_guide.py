"""Read rail limits and an actual planar stop patch in the extension frame."""
import math

from ..fork_guide import guide_limits
from ..ir.assembly_resolve import matmul, translate
from ..jaw_contact import _patch
from .row_contact import _faces
from .step_pair import _bounds, _cross, _mounted
from .step_scene import EPS
from .translation import _distance, check_translation


def _end_faces(body, station, sign):
    local = _mounted(body, translate(0., 0., -station)[:3])
    return list(_faces(local, sign))


def _stop_patch(plate, stops, direction):
    side = int(direction > 0)
    plane = _bounds(plate)[side][2]
    limits = [_bounds(s)[1-side][2] for s in stops]
    station = (min if side else max)(limits)
    gap = (station-plane)*direction
    if gap < -EPS:
        raise ValueError("stop overlaps the plate projection at the reference position")
    pads = _end_faces(plate, plane, direction)
    tips = [(i, _end_faces(body, station, -direction)) for i, body in enumerate(stops)
            if abs(limits[i]-station) <= EPS]
    if len(tips) != 1 or not pads or not tips[0][1] or len(pads)*len(tips[0][1]) > 128:
        raise ValueError("require a unique planar stop and an opposing plate face")
    i, faces = tips[0]
    hit = _patch(pads, faces)
    if hit["area_mm2"] <= EPS:
        raise ValueError("no transverse overlap on the stop face")
    return dict(gap_mm=max(0., gap), plate_plane_mm=plane, stop_plane_mm=station,
                stop_body_index=i, patch_mm2=hit["area_mm2"])


def _bolt_seat(bolt, nut, bracket, sign):
    """Look down the bolt from its tip. Leave the locknut seated against the bracket."""
    from ..installed_tools import _faces as faces_x
    from ..installed_trial import explain_ring
    from ..traverse_trial import _walls

    holes = _walls(nut, 2)
    if len(holes) != 1:
        raise ValueError("require one axial locknut hole")
    u, v = holes[0][:2]
    frame = [[0., 0., sign, 0.], [1., 0., 0., -u], [0., sign, 0., -sign*v]]
    bolt, nut, bracket = [_mounted(s, frame) for s in (bolt, nut, bracket)]
    front, face = [p[0] for p in _bounds(nut)]
    seat, back = [p[0] for p in _bounds(bracket)]
    if abs(seat-face) > EPS or _distance(bracket, nut, (0., 0., 0.))[1]:
        raise ValueError("locknut must remain seated on bracket")
    patch = _patch(faces_x(nut, face), faces_x(bracket, face))
    if patch["area_mm2"] <= EPS:
        raise ValueError("missing locknut seat")
    walls = [w for w in _walls(bolt, 0, inner=False) if math.hypot(*w[:2]) < EPS
             and w[3] <= front+EPS and w[4] >= back-EPS]
    if len(walls) != 1:
        raise ValueError("straight shank must span nut and stop bracket")
    _, _, diameter, lo, hi = walls[0]
    result = dict(seat_area_mm2=patch["area_mm2"], shank_mm=diameter,
                  straight_margins_mm=[front-lo, hi-back], thread_verified=False)
    for label, obj, a, b in (("nut", nut, front, face), ("bracket", bracket, seat, back)):
        bores = [w for w in _walls(obj, 0) if math.hypot(*w[:2]) < EPS]
        if len(bores) != 1 or not 0 < bores[0][2] < diameter:
            raise ValueError("expected a single coaxial pilot smaller than shank")
        _, _, pilot, start, end = bores[0]
        ring = explain_ring(bolt, obj, a, b, diameter, pilot)
        if not ring["confined_to_ring"]:
            raise ValueError("unexpected stop material intersection")
        result[label] = dict(pilot_mm=pilot, straight_wall_mm=end-start, ring=ring)
    return result


def check_fork_guide(q, drive, rail, block, stops, plate, *, bracket=None, alternative=None, load=None):
    g = q.guide
    z, x = drive["extension_direction"], q.fork.fork_joint.opening
    frame = [[*v, 0.] for v in (x, _cross(z, x), z)]+[[0., 0., 0., 1.]]

    def place(s, pose):
        return _mounted(s, matmul(frame, pose)[:3])

    # Earlier pair Booleans can change edge tolerances in OCCT. Use independent
    # copies of the source solids for the section and swept-volume check.
    if g.profile_check:
        profile_rail = place(rail, g.backing_from_rail_mm)
        profile_blocks = [place(block, m) for m in g.backing_from_blocks_mm]
    rail = place(rail, g.backing_from_rail_mm)
    blocks = [place(block, m) for m in g.backing_from_blocks_mm]
    stops = [place(s, g.backing_from_stop_mm) for s in stops]
    plate = _mounted(plate, frame[:3])
    direction = -1 if g.toward == "retract" else 1
    hit = _stop_patch(plate, stops, direction)
    mount = None
    if g.stop_mount:
        if bracket is None or len(stops) != 2:
            raise ValueError("missing stop mount or nut")
        bracket = place(bracket, g.stop_mount.backing_from_part_mm)
        i = hit["stop_body_index"]
        advance = g.stop_mount.advance_mm
        before = _bolt_seat(stops[i], stops[1-i], bracket, direction)
        stops[i] = _mounted(stops[i], translate(0., 0., -direction*advance)[:3])
        current = _bolt_seat(stops[i], stops[1-i], bracket, direction) if advance else before
        mount = dict(original_gap_mm=hit["gap_mm"], advance_mm=advance,
                     bracket_sha256=g.stop_mount.sha256, original=before, trial=current)
        hit = _stop_patch(plate, stops, direction)
        if hit["stop_body_index"] != i or abs(hit["gap_mm"]+advance-mount["original_gap_mm"]) > EPS:
            raise ValueError("stop adjustment changed the contacting body")
        stops.append(bracket)
    bounds = _bounds(rail)
    ends = [v[2] for v in bounds]
    if any(not _end_faces(rail, t, sign) for t, sign in zip(ends, (-1, 1))):
        raise ValueError("rail end planes not perpendicular to travel")
    spans, pairs = [], []
    for i, s in enumerate(blocks):
        box = _bounds(s)
        if any(min(bounds[1][k], box[1][k])-max(bounds[0][k], box[0][k]) <= EPS for k in (0, 1)):
            raise ValueError("block misses rail cross section")
        a, b = (v[2] for v in box)
        if any(min(b, end)-max(a, start) > EPS for start, end in spans):
            raise ValueError("overlapping block spans on one rail")
        spans.append([a, b])
        seat, penetration = _distance(s, plate, (0., 0., 0.))
        if penetration or seat > EPS:
            raise ValueError("block must seat on moving plate")
        gap, overlap = _distance(s, rail, (0., 0., 0.))
        pairs.append(dict(block=i, rail_gap_mm=gap, rail_overlap_mm3=overlap))
    limits = guide_limits(q, drive, ends, spans, hit["gap_mm"])
    issues = list(limits["issues"])
    if mount is not None:
        window = limits["stop_side_gap_range_mm"]
        front, rear = mount["original"]["straight_margins_mm"]
        original = mount["original_gap_mm"]
        adjustment = None
        if window:
            low = max(-front, original-window[1])
            high = min(rear, original-window[0])
            if high-low > EPS:
                adjustment = dict(advance_range_mm=[low, high], midpoint_mm=(low+high)/2,
                                  reference="original_bolt_pose", requires_recheck=True)
        mount["stop_side_trial"] = adjustment
        if not adjustment:
            issues.append("no_stop_adjustment_width")
    if any(r["rail_overlap_mm3"] for r in pairs):
        issues.append("block_rail_model_intersection")
    # Include the blocks, which may reach a different part of the stop before
    # the plate. Allow intentional plate contact only at the measured station.
    start = min(q.travel_mm[0], limits["worst_stop_mm"])
    finish = max(q.travel_mm[1], limits["worst_stop_mm"])
    if g.profile_check and "block_rail_model_intersection" in issues:
        from .rail_overlap import explain_rail_pairs

        explain_rail_pairs(profile_blocks, profile_rail, pairs, [start, finish], g.profile_check)
    path = check_translation({f"block{i}": s for i, s in enumerate(blocks)},
                             {f"stop{i}": s for i, s in enumerate(stops)},
                             [(0., 0., start), (0., 0., finish)], EPS, 256)
    if path["status"] != "clear":
        issues.append("block_stop_clearance_unverified")
    trial = {}

    def check_stop(revised):
        after = _stop_patch(revised, stops[:g.stop_body_count], direction)
        if any(abs(after[k]-v) > EPS for k, v in hit.items()):
            raise ValueError("groove trial changed the stop interface")
        return after

    if shoulder := g.shoulder_trial:
        from .guide_shoulder import trial_shoulder

        fixed = {"rail": rail, **{f"stop{i}": s for i, s in enumerate(stops)}}
        trial["shoulder_trial"] = trial_shoulder(shoulder, plate, blocks, fixed, [start, finish],
                                                 stop_check=check_stop)
    if option := g.twin_refit:
        from .twin_guide import twin_trial
        from .twin_load import load_context

        if alternative is None:
            raise ValueError("missing support or replacement guide pair")
        support, new_block, new_rail = alternative

        trial["twin_refit"] = twin_trial(option, rail, blocks, plate, place(support, option.backing_from_support_mm),
                                        new_block, new_rail, stops, [start, finish],
                                        g.guide_reserve_mm+g.guide_error_mm,
                                        stop_check=check_stop,
                                        context=load_context(q, drive, frame, load) if option.loads else None)
    return dict(**trial, basis=g.basis, rail_mm=ends, block_spans_mm=spans, stop=hit, mount=mount, limits=limits,
                reference_pairs=pairs, block_stop_path=path, issues=issues,
                sources={k: getattr(g, k).sha256 for k in ("rail", "block", "stop")} | {"plate": g.sha256},
                scope="single_rail_one_stop_declared_poses", limits_only=True,
                guide_motion_verified=False, production_release=False)
