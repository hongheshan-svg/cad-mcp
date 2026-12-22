"""Verify the same oriented product through extraction, transfer, landing and optional seating."""
import base64
import gzip
import hashlib
import math
from itertools import combinations

from ..cylinder_trial import match_bodies, signature
from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import apply, invert_rigid, matmul, rotate_xyz, same_frame, translate
from ..jaw_contact import _patch
from ..jaw_pickup import _planes
from .bench_export import _roundtrip
from .contact_sweep import contact_sweep
from .step_pair import _bounds, _common, _mounted
from .translation import _box_gap, check_translation

ZERO = (0., 0., 0.)
EPS = 1e-5


def _unit(label):
    return tuple((1 if label[0] == "+" else -1) if c == label[1] else 0 for c in "XYZ")


def _locations(site, stage):
    if stage["turn_from_saved_deg"] is None or stage["markers"].keys() != site.saved_mm.keys():
        raise ValueError("missing saved heading or incomplete carried component set")
    turn = rotate_xyz(0., 0., stage["turn_from_saved_deg"])
    placed = {}
    for key, m in site.saved_mm.items():
        pose = placed[key] = matmul(turn, m)
        # Only rotate the marker. A local datum may be far from the station center.
        direction = [x-r[3] for x, r in zip(apply(pose, _unit(stage["markers"][key])), pose)]
        if math.dist(direction, _unit(stage["heading"])) > 1e-7:
            raise ValueError("functional end disagrees with saved station heading")
    return placed


def _frames(spec, option):
    steps = option["steps"]
    indices = {s["station"]: i for i, s in enumerate(steps)}
    start, end = indices.get(spec.start.station, -1), indices.get(spec.finish.station, -1)
    if not 0 <= start < end or any(s["heading"] != steps[start]["heading"] for s in steps[start:end+1]):
        raise ValueError("require ordered stations without a turn during handoff")
    a = _locations(spec.start, steps[start])
    b = _locations(spec.finish, steps[end])
    if any(not same_frame(a[k], b[k]) for k in a):
        raise ValueError("carried component poses differ after heading alignment")
    return a, steps[end]["basis_sha256"]


def _move(shape, vector):
    return _mounted(shape, translate(*vector)[:3], copy=False)


def _face_frame(toward):
    # Express the approach as +Y for the common planar patch integrator.
    y = _unit(toward)
    x = (0., 1., 0.) if y[0] else (1., 0., 0.)
    z = tuple(x[i-2]*y[i-1]-x[i-1]*y[i-2] for i in range(3))
    return [[*r, 0.] for r in (x, y, z)]+[[0., 0., 0., 1.]]


def _contact(body, support, direction):
    frame = _face_frame(direction)
    part, seat = [_mounted(s, frame[:3]) for s in (body, support)]
    y = _bounds(part)[1][1]
    front, pads = list(_planes(part, 1, y)), list(_planes(seat, -1, y))
    if len(front)*len(pads) > 256:
        raise ValueError("too many planar contact faces")
    patch = _patch(front, pads)
    return dict(area_mm2=patch["area_mm2"],
                center_mm=apply(invert_rigid(frame), patch["center_mm"]) if patch["area_mm2"] else None)


def _stop_delta(stop, product, fixture):
    frame = _face_frame(stop.toward)
    a, b = [_mounted(s, frame[:3]) for s in (product[stop.component], fixture[stop.fixture])]
    travel = _bounds(b)[0][1]-_bounds(a)[1][1]
    if not EPS < travel <= stop.limit_mm:
        raise ValueError("end planes not separated within requested slide limit")
    return tuple(travel*v for v in _unit(stop.toward))


def _leg(product, fixed, offset, contacts, budget):
    # Start at the seated pose for both vertical sweeps. Reversing the segment
    # leaves its swept set unchanged. Relative fixture motion simplifies pockets.
    pairs = []
    for key, part in product.items():
        for name, tool in fixed.items():
            lower = _box_gap(_bounds(part), _bounds(tool), ZERO, offset)
            if lower > EPS:
                check = dict(status="box_separated", lower_mm=lower)
            elif (key, name) in contacts:
                check = contact_sweep(tool, part, tuple(-d for d in offset), curve_budget=budget)
            else:
                check = check_translation({key: part}, {name: tool}, [ZERO, offset], EPS, budget)
            pairs.append(dict(product=key, fixture=name, check=check))
    clear = all(r["check"]["status"] in ("no_nominal_overlap", "box_separated", "clear") for r in pairs)
    return dict(status="no_nominal_overlap" if clear else "review", sweep_from_seat_mm=offset, pairs=pairs)


def _sections(spec, product, slide):
    """Measure section spans without assuming circularity or inferring a fit."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Section
    from OCP.gp import gp_Dir, gp_Pln, gp_Pnt
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer

    shape = product[spec.component]
    axis = "XYZ".index(spec.axis)
    normal = _unit("+"+spec.axis)
    samples = []
    for x in spec.stations_mm:
        point = [u+x*v for u, v in zip(slide, normal)]
        section = BRepAlgoAPI_Section(shape, gp_Pln(gp_Pnt(*point), gp_Dir(*normal)))
        if not section.IsDone() or not TopExp_Explorer(section.Shape(), TopAbs_EDGE).More():
            raise ValueError("missing requested product section")
        lo, hi = _bounds(section.Shape())
        spans = {k: hi[i]-lo[i] for i, k in enumerate("XYZ") if i != axis}
        if min(spans.values()) <= EPS or not all(map(math.isfinite, spans.values())):
            raise ValueError("degenerate product section")
        samples.append(dict(station_mm=x, spans_mm=spans))
    return samples


def _scene(product, fixture, q):
    objects = {**product, **fixture}
    reopened, raw = _roundtrip(objects)
    for key, shape in objects.items():
        match_bodies([shape], [signature(reopened[key])])
    packed = gzip.compress(raw, compresslevel=6, mtime=0)
    if len(packed) > 3 << 20:
        raise ValueError("local landing trial exceeds export limit")
    return reopened, dict(step_gzip_base64=base64.b64encode(packed).decode("ascii"),
                          sha256=hashlib.sha256(raw).hexdigest(), bounds_mm={k: _bounds(s) for k, s in reopened.items()},
                          origin_world_mm=q.finish.origin_world_mm, production_release=False)


def _trial(q, option, frames, digest, products, start, finish, travel, moving):
    product = {k: _mounted(products[k], m[:3]) for k, m in frames.items()}
    raised = tuple(-x*q.lift_mm for x in _unit(q.down))
    fixed = {f"start/{k}": v for k, v in start.items()}
    fixed.update({f"finish/{k}": _move(v, travel) for k, v in finish.items()})
    at_finish = {f"finish/{k}": v for k, v in finish.items()}
    at_finish.update({f"start/{k}": _move(v, tuple(-x for x in travel)) for k, v in start.items()})
    stationary = at_finish.copy()
    fixed.update({f"pusher/{k}": _move(v, travel) for k, v in moving.items()})
    at_finish.update({f"pusher/{k}": v for k, v in moving.items()})
    legs, patches = {}, {}
    for label, site, tools in (("start", q.start, fixed), ("finish", q.finish, at_finish)):
        pad = label+"/"+site.support
        patches[label] = _contact(product[q.supported], tools[pad], q.down)
        contacts = {(q.supported, pad)}
        legs[label] = _leg(product, tools, raised, contacts, q.curve_budget)
    legs["traverse"] = check_translation(product, fixed, [raised, tuple(x+y for x, y in zip(raised, travel))],
                                         EPS, q.curve_budget)
    issues = [label+"_path" for label, leg in legs.items() if leg["status"] not in ("no_nominal_overlap", "clear")]
    internal = [dict(pair=[k, n], overlap_mm3=_common(product[k], product[n])) for k, n in combinations(product, 2)]
    if any(v["overlap_mm3"] for v in internal):
        issues.append("internal_product_overlap")
    sections = _sections(q.section, product, ZERO) if q.section else None
    slide = ZERO
    pusher = None
    if stop := q.slide:
        slide = _stop_delta(stop, product, finish)
        contacts = {(q.supported, "finish/"+q.finish.support), (stop.component, "finish/"+stop.fixture)}
        legs["slide"] = _leg(product, stationary, slide, contacts, q.curve_budget)
        if legs["slide"]["status"] != "no_nominal_overlap":
            issues.append("slide_path")
        if moving:
            from .landing_pusher import _inspect

            pusher, moving = _inspect(q, product, stationary, moving, slide)
            issues.extend(pusher["issues"])
        product = {k: _move(v, slide) for k, v in product.items()}
        patches["after_slide"] = _contact(product[q.supported], finish[q.finish.support], q.down)
        patches["end_stop"] = _contact(product[stop.component], finish[stop.fixture], stop.toward)
    if any(patch["area_mm2"] <= EPS for patch in patches.values()):
        issues.append("missing_planar_contact")
    heading = next(s["heading"] for s in option["steps"] if s["station"] == q.finish.station)
    result = dict(start=option["start"], heading=heading, preserves_feeds=option["preserves_feeds"],
                  stage_sha256=digest, issues=issues, legs=legs, patches=patches, slide_mm=slide,
                  internal=internal, sections=sections, motion_authorized=False, production_release=False,
                  seal_verified=False)
    if pusher:
        result["pusher"] = pusher
        if "stop_offset_mm" not in pusher:
            return result
    if q.export_step:
        reopened, report = _scene(product, {**finish, **moving}, q)
        if pusher:
            from .landing_pusher import _recheck

            report["pusher"] = _recheck(pusher, reopened, q.pusher.probe_mm)
        checks = {"after_slide" if stop else "finish": (q.supported, q.finish.support, q.down)}
        if stop:
            checks["end_stop"] = (stop.component, stop.fixture, stop.toward)
        for name, (k, n, direction) in checks.items():
            patch = _contact(reopened[k], reopened[n], direction)
            before = patches[name]
            if (not math.isclose(patch["area_mm2"], before["area_mm2"], abs_tol=1e-4, rel_tol=1e-6)
                    or (patch["center_mm"] is None) != (before["center_mm"] is None)
                    or patch["center_mm"] and math.dist(patch["center_mm"], before["center_mm"]) > 1e-4):
                raise ValueError("contact patch changed on STEP readback")
            report.setdefault("patches", {})[name] = patch
        if q.section:
            report["sections"] = _sections(q.section, reopened, slide)
            for a, b in zip(sections, report["sections"], strict=True):
                if math.dist(a["spans_mm"].values(), b["spans_mm"].values()) > EPS:
                    raise ValueError("section spans changed on STEP readback")
        result["diagnostic"] = report
    return result


def check_landing(q, plan, load, *, turn_check=None):
    options = [(c, *_frames(q, c)) for c in plan["candidates"] if not c["conflicts"]]
    if not options:
        raise ValueError("no direction compatible with declared process requirements")
    products = {k: load(part) for k, part in q.products.items()}

    def fixed(site):
        return {k: _mounted(load(v.source), v.pose_mm[:3]) for k, v in site.fixed.items()}

    start, finish = fixed(q.start), fixed(q.finish)
    moving = {k: _mounted(load(v.source), v.pose_mm[:3]) for k, v in q.pusher.parts.items()} if q.pusher else {}
    travel = tuple(y-x for x, y in zip(q.start.origin_world_mm, q.finish.origin_world_mm))
    tools = {f"start/{k}": v for k, v in start.items()}
    tools.update({f"finish/{k}": _move(v, travel) for k, v in finish.items()})
    overlaps = []
    for (k, a), (n, b) in combinations(tools.items(), 2):
        if _box_gap(_bounds(a), _bounds(b), ZERO, ZERO) <= EPS and (volume := _common(a, b)):
            overlaps.append(dict(pair=[k, n], overlap_mm3=volume))
    extra = {}
    if q.pusher and q.pusher.thread:
        from .pusher_thread import plan_thread

        stationary = {f"finish/{k}": v for k, v in finish.items()}
        stationary.update({f"start/{k}": _move(v, tuple(-x for x in travel)) for k, v in start.items()})
        thread, moving = plan_thread(q, options, products, moving, finish, stationary, turn_check=turn_check)
        extra.update(thread=thread, trial_frame="adjusted" if thread["trial"] else "saved")
    trials = [_trial(q, *option, products, start, finish, travel, moving) for option in options]
    return dict(status="hold", basis=q.basis, landing_sha256=spec_digest(q.model_dump(mode="json")),
                fixed_overlaps=overlaps, **extra,
                transfer_mm=travel, trials=trials, scope="registered_rigid_workpieces_and_fixtures_only",
                tool_clearance_verified=False, seal_verified=False, motion_authorized=False, production_release=False)
