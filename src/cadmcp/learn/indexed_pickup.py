"""Review no-wrist candidates with stationary tools and a second pickup after seating."""

from ..indexed_pickup import oriented_surface
from ..ir.assembly_resolve import invert_rigid, matmul, translate
from ..pickup_reselection import search_cups
from .bank_pickup import _registration
from .indexed_landing import _frames
from .pickup_surface import _pattern, _support, check_surface
from .pickup_vacuum import _payload
from .step_pair import _mounted


def _regrip(q, solids, shift):
    head = q.destination
    pitch, frame = _pattern(head, q.tolerance_mm)
    pose = head.contact.target_world_mm
    local = matmul(frame, matmul(invert_rigid(pose), matmul(translate(*shift), pose)))
    face = _mounted(solids[head.contact.name], local[:3])
    pitches = [pitch, *q.pitch_trials_mm]
    supports = _support(face, pitches, q)
    trials = [dict(pitch_mm=p, each_shift_mm=(p-pitch)/2, source=s, destination=s)
              for p, s in zip(pitches, supports, strict=True)]
    second = q.model_copy(update=dict(source=head))
    mass, _, _, _ = _payload(second, solids, local)
    screen = search_cups(second, trials, mass)["scenarios"]["registered"]
    return face, dict(slide_world_mm=shift, mass=mass, registered=screen,
                      scope="stationary_second_head_after_slide_same_duty", motion_authorized=False)


def _offset_trial(q, solids, seat, alternate, slide, increment):
    # Only move holes and bosses, never the plate, fixture, travel or workpiece.
    axis = [r[0] for r in q.seat_trial.destination_world_mm[:3]]
    dx = round(sum(a*b for a, b in zip(axis, slide, strict=True))/increment)*increment
    if not dx:
        return None
    shift = [dx*a for a in axis]
    residual = [a-b for a, b in zip(slide, shift, strict=True)]
    grip = _regrip(q, solids, residual)
    result = check_surface(q, solids, seat=seat, alternate=alternate, regrip=grip, second_shift=dx)
    options = result["redesign"]["options"]
    return dict(second_hole_shift_x_mm=dx, tool_offset_world_mm=shift, residual_world_mm=residual,
                second_center_mass=grip[1]["mass"], second=grip[1]["registered"], options=options,
                seat_candidates=[name for name, o in options.items() if o.get("second_seat_trial")],
                requires_distinct_seats=True, fixture_clearance_verified=False,
                downstream_position_verified=False, production_release=False, motion_authorized=False)


def review_pickup(pickup, landing, offsets, plan, load):
    q = pickup.surface
    solids = {name: load(v) for name, v in q.products.items()}
    seat = load(q.seat_trial.seat)
    ref = q.vacuum.total_reference
    alternate = load(ref.alternative.source) if ref and ref.alternative else None
    # Verify the saved reference independently before remapping the lip points.
    saved = check_surface(q.model_copy(update=dict(redesign=None, seat_trial=None)), solids, alternate=alternate)
    trials = []
    receiver = load(pickup.discharge.receiver.source) if pickup.discharge else None
    candidates = {c["start"]: c for c in plan["candidates"]}
    for landing_trial in plan["landing"]["trials"]:
        start = landing_trial["start"]
        route = candidates[start]
        frames, digest = _frames(landing, route)
        if digest != landing_trial["stage_sha256"]:
            raise ValueError("different landing and pickup route")
        revised = oriented_surface(pickup, landing, frames, offsets)
        regrip = _regrip(revised, solids, landing_trial["slide_mm"])
        result = check_surface(revised, solids, seat=seat, alternate=alternate, regrip=regrip)
        if result["rotation_deg"] > 1e-5 or any(_registration(h, q.tolerance_mm) > 1e-5
                                                for h in (revised.source, revised.destination)):
            raise ValueError("oriented product still requires rotation")
        if any(c["difference"] for c in result["components"].values()):
            raise ValueError("translated product differs from the oriented landing")
        options = result["redesign"]["options"]
        issues = list(landing_trial["issues"])
        if plan["landing"]["fixed_overlaps"]:
            issues.append("fixed_fixture_overlap")
        offset = None
        if not any(o["seat_trial"] for o in options.values()):
            issues.append("no_common_pickup_seat")
            if pickup.offset_increment_mm and landing.slide:
                offset = _offset_trial(revised, solids, seat, alternate, landing_trial["slide_mm"],
                                       pickup.offset_increment_mm)
        extra = {}
        if pickup.discharge:
            from .indexed_discharge import discharge_trial

            extra["discharge"] = discharge_trial(pickup, landing, frames, landing_trial["slide_mm"],
                                                  offset, solids, receiver)
        trials.append(dict(**extra, start=start, heading=landing_trial["heading"], stage_sha256=digest,
            turns_from_saved_deg={s["station"]: s["turn_from_saved_deg"] for s in route["steps"]
                                  if s["station"] in (landing.start.station, landing.finish.station)},
            feed_turns=route["feed_turns"], unknown_feeds=route["unknown_feeds"],
            preserves_feeds=route["preserves_feeds"], translation_rotation_deg=result["rotation_deg"],
            target_world_mm={h.station: {r.name: r.target_world_mm for r in [h.contact, *h.witnesses]}
                             for h in (revised.source, revised.destination)},
            contact_points_mm={h.station: {c.name: c.product_local_mm for c in h.cups}
                               for h in (revised.source, revised.destination)},
            translation=result["components"], pickup_issues=result["issues"], issues=issues,
            first=result["vacuum"]["reselection"]["scenarios"]["registered"], regrip=regrip[1],
            offset_trial=offset, options=options, motion_authorized=False, production_release=False))
    return dict(status="hold", basis=pickup.basis, saved_rotation_deg=saved["rotation_deg"],
                saved_issues=saved["issues"], saved_components=saved["components"],
                offsets_mm=offsets, trials=trials,
                feed_preserving_translation_trials=[t["start"] for t in trials if t["preserves_feeds"]],
                tool_clearance_verified=False, sequence_verified=False, rotation_axis_required=None,
                motion_authorized=False, purchase_authorized=False, production_release=False)
