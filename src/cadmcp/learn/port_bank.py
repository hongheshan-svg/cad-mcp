"""Reconcile paired ports, then search for mutually compatible indexed elbows and straight hoses."""
import base64
import hashlib
import math
from dataclasses import replace
from itertools import combinations, product

from ..channel_plate import FittingOrientation
from ..ir.assembly_resolve import apply, invert_rigid, matmul
from .bench_export import _match, _roundtrip
from .fitting_index import EPS, _rings, _rotation, bind_fitting, check_outlet, index_fitting
from .port_clearance import BankClearance, Member
from .step_leaf import _measure
from .step_pair import _bounds, _cross, _mounted
from .translation import _box_gap, _distance

ZERO = (0., 0., 0.)


def _rotate(p, axis, degrees):
    return _rotation(p, axis, degrees)+[[0., 0., 0., 1.]]


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b))


def _radial(point, q):
    v = [x-y for x, y in zip(point, q.axis_point_mm)]
    along = _dot(v, q.axis_direction)
    return [x-along*n for x, n in zip(v, q.axis_direction)]


def _align(q, drive, rings, shoulder):
    """Every shoulder must be reachable by the same pure housing roll."""
    local = invert_rigid(drive.pose_mm)
    evidence = []
    used = set()
    for port in drive.ports:
        hits = [(i, r) for i, r in enumerate(rings) if math.dist(port.port_mm, r["point_mm"]) <= EPS]
        if len(hits) != 1 or hits[0][0] in used:
            raise ValueError("expected a distinct measured port per fitting")
        i, ring = hits[0]
        used.add(i)
        center = ring["point_mm"]
        target = apply(port.fitting_pose_mm, shoulder["point_mm"])
        a, b = _radial(center, q), _radial(apply(local, target), q)
        if min(math.hypot(*a), math.hypot(*b)) <= EPS:
            raise ValueError("cannot infer roll from an axial port")
        angle = math.degrees(math.atan2(_dot(q.axis_direction, _cross(a, b)), _dot(a, b)))
        if not evidence:
            roll = angle
            pose = matmul(drive.pose_mm, _rotate(q.axis_point_mm, q.axis_direction, roll))
        error = math.dist(apply(pose, center), target)
        if error > EPS:
            raise ValueError("shoulders cannot be seated with one common housing roll")
        evidence.append(dict(fitting=port.occurrence, original_error_mm=math.dist(apply(drive.pose_mm, center), target),
                             required_roll_deg=angle, residual_mm=error))
    return dict(occurrence=drive.occurrence, seat=drive.seat, roll_deg=roll, pose_mm=pose, ports=evidence)


def _check_hosts(q, fixed, groups):
    prior = {f"base/{k}": s for k, s in fixed.items()}
    contacts, failures = [], []
    for d, group in zip(q.drives, groups, strict=True):
        seat = "base/"+d.seat
        seated = False
        for k, s in group.items():
            box = _bounds(s)
            for name, other in prior.items():
                if _box_gap(box, _bounds(other), ZERO, ZERO) > EPS:
                    continue
                gap, overlap = _distance(s, other, ZERO)
                if gap <= EPS or overlap:
                    contacts.append(dict(member=k, other=name, gap_mm=gap, overlap_mm3=overlap))
                    if overlap or name != seat:
                        failures.append([k, name])
                    else:
                        seated = True
        if not seated:
            failures.append([d.occurrence, "missing_seat_contact"])
        prior.update(group)
    return dict(contacts=contacts, failures=failures, support_verified=False)


def _scene(q, d, port, group, fitting, fixed):
    # Only the matching stem/pilot intersection can be exempt from external clearance.
    # Other fittings are tested separately with both angular errors accumulated.
    cfg = FittingOrientation(basis=q.basis, host_path=d.occurrence, fitting_path=port.occurrence,
                             stem_mm=q.stem_mm, angle_error_deg=q.angle_error_deg,
                             neighbor_gap_mm=q.neighbor_gap_mm, outlet=q.outlet)
    bodies = {**fixed, "valve": fitting}
    inventory = {k: dict(path=None, proxy=False) for k in bodies}
    for k in group:
        inventory[k]["path"] = d.occurrence
    inventory["valve"]["path"] = port.occurrence
    obstacles = [(k, s, _bounds(s)) for k, s in bodies.items()]
    binding = bind_fitting(cfg, obstacles, inventory)
    return dict(obstacles=obstacles, registration=dict(inventory=inventory), fitting=binding)


def _trial(scene, angle, clearance=None, h=None, seat=None):
    if clearance is not None:
        # The seat is checked separately on both sides of the split plane.
        scene = dict(scene, obstacles=[row for row in scene["obstacles"] if row[0] != seat])
    turned = index_fitting(scene, angle)
    valve = turned["fitting_report"]
    tube, shape = check_outlet(turned, None)
    fit = next(s for k, s, _ in turned["obstacles"] if k == "valve")
    cfg = scene["fitting"]["request"]
    row = dict(valve=valve, tube=tube, failures=valve["failures"]+tube["failures"])
    if clearance is None:
        return row, (Member(fit, valve["angular_loss_mm"], cfg.neighbor_gap_mm),
                     Member(shape, tube["angular_loss_mm"], cfg.outlet.gap_mm))
    pair = (clearance.member(h, fit, valve["angular_loss_mm"], cfg.neighbor_gap_mm),
            clearance.member(h, shape, tube["angular_loss_mm"], cfg.outlet.gap_mm))
    for key, item, report in zip(("valve", "tube"), pair, (valve, tube)):
        detail = clearance.check(item, seat, valve, report["radius_bound_mm"], stem=key == "valve")
        row[key+"_fit"] = detail
        row["failures"].extend(key+"_"+reason for reason in detail["failures"])
    return row, pair


def _conflicts(left, right):
    for (a, first), (b, second) in product(enumerate(left), enumerate(right)):
        required = first.required(second)
        s, t = first.shape, second.shape
        if _box_gap(_bounds(s), _bounds(t), ZERO, ZERO) > required+EPS:
            continue
        separation, overlap = _distance(s, t, ZERO)
        if separation < required+(EPS if first.owner is not None else 0.) or overlap:
            return dict(left=("valve", "tube")[a], right=("valve", "tube")[b], gap_mm=separation,
                        overlap_mm3=overlap, required_mm=required)


def _select(choices):
    cache = {}
    rejected = []
    viable = [[i for i, (row, _) in enumerate(group) if not row["failures"]] for group in choices]
    for pick in product(*viable):
        for a, b in combinations(range(len(pick)), 2):
            key = (a, pick[a], b, pick[b])
            if key not in cache:
                clash = _conflicts(choices[a][pick[a]][1], choices[b][pick[b]][1])
                cache[key] = clash
                if clash:
                    rejected.append(dict(port_and_option_indices=key, **clash))
            if cache[key]:
                break
        else:
            return pick, rejected
    return None, rejected


def _read(count, data):
    bodies = []
    _measure(count, data, _capture=bodies)
    return bodies


def _readback(q, objects, groups, ports, selected, alignment):
    restored, data = _roundtrip(objects)
    base = {k: restored["base/"+k] for k in q.bounds_mm}
    hosts = [{k: restored[k] for k in group} for group in groups]
    contact = _check_hosts(q, base, hosts)
    if contact["failures"]:
        raise ValueError("host contact changed on STEP readback")
    fixed = {k: restored[k] for k in objects if k.startswith(("base/", "host/"))}
    clearance = BankClearance(q, alignment, hosts, fixed) if q.fit else None
    fits = []
    checked = []
    for i, (h, p) in enumerate(ports):
        scene = _scene(q, q.drives[h], p, hosts[h], restored[f"valve/{i}"], fixed)
        report, pair = _trial(scene, 0, clearance, h, "base/"+q.drives[h].seat)
        actual = restored[f"tube/{i}"]
        if report["failures"] or math.dist(sum(_bounds(pair[1].shape), ()), sum(_bounds(actual), ())) > EPS:
            raise ValueError("fitting clearance or hose registration changed on STEP readback")
        old = selected[i][0]["valve"]["trial_overlap_mm3"]
        if not math.isclose(report["valve"]["trial_overlap_mm3"], old, abs_tol=EPS):
            raise ValueError("pilot overlap changed on STEP readback")
        if clearance:
            fits.append(dict(valve=report["valve_fit"], tube=report["tube_fit"]))
        checked.append((pair[0], replace(pair[1], shape=actual)))
    if any(_conflicts(a, b) for a, b in combinations(checked, 2)):
        raise ValueError("cross-port clearance lost on STEP readback")
    return dict(sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                bounds_mm={k: _bounds(s) for k, s in restored.items()}, solid_count=len(restored),
                readback=True, readback_fits=fits, production_release=False)


def screen_bank(q, base_data, cylinder_data, fitting_data):
    base = _read(len(q.bounds_mm), base_data)
    indices = _match(base, [sum(box, ()) for box in q.bounds_mm.values()])
    fixed = {k: base[i] for k, i in zip(q.bounds_mm, indices, strict=True)}
    cylinder = _read(q.body_count, cylinder_data)
    fitting, = _read(1, fitting_data)
    shoulders = [r for r in _rings(fitting) if abs(r["inner_mm"]-q.stem_mm) <= EPS]
    if len(shoulders) != 1:
        raise ValueError("expected one measured fitting shoulder")
    rings = [r for s in cylinder for r in _rings(s)]
    alignment = [_align(q, d, rings, shoulders[0]) for d in q.drives]
    groups = [{f"host/{h}/{i}": _mounted(s, row["pose_mm"][:3]) for i, s in enumerate(cylinder)}
              for h, row in enumerate(alignment)]
    contact = _check_hosts(q, fixed, groups)
    result = dict(status="hold", basis=q.basis, alignment=alignment, housing_contact=contact,
                  scope="declared_poses_and_static_clearance_only", trial_indices=None, motion_authorized=False,
                  production_release=False, purchase_authorized=False, thread_and_seal_verified=False,
                  request_sha256=hashlib.sha256(q.model_dump_json().encode()).hexdigest())
    if contact["failures"]:
        return result
    solids = {f"base/{k}": s for k, s in fixed.items()}
    for group in groups:
        solids.update(group)
    clearance = BankClearance(q, alignment, groups, solids) if q.fit else None
    if q.fit:
        result["fit"] = q.fit.model_dump(mode="json")
        result["housing_motion_verified"] = False
    ports = [(h, p) for h, d in enumerate(q.drives) for p in d.ports]
    choices = []
    for h, p in ports:
        original = _mounted(fitting, p.fitting_pose_mm[:3])
        scene = _scene(q, q.drives[h], p, groups[h], original, solids)
        choices.append([_trial(scene, a, clearance, h, "base/"+q.drives[h].seat) for a in p.turns_deg])
    pick, rejected = _select(choices)
    result.update(choices=[[row for row, _ in group] for group in choices], cross_conflicts=rejected,
                  trial_indices=pick)
    if pick is not None:
        selected = [group[j] for group, j in zip(choices, pick, strict=True)]
        poses = []
        for i, ((_, p), (row, pair)) in enumerate(zip(ports, selected, strict=True)):
            solids[f"valve/{i}"], solids[f"tube/{i}"] = pair[0].shape, pair[1].shape
            delta = row["valve"]["assembly_delta"]+[[0., 0., 0., 1.]]
            poses.append(dict(occurrence=p.occurrence, turn_deg=p.turns_deg[pick[i]],
                              fitting_pose_mm=matmul(delta, p.fitting_pose_mm)))
        result["trial_fittings"] = poses
        if q.export_step:
            result["step_trial"] = _readback(q, solids, groups, ports, selected, alignment)
        if clearance:
            # An axis-aligned envelope may grow on reimport in the indexed pose.
            # Report the weaker certificate for each seat, not just the first one.
            limits = []
            for i, (row, _) in enumerate(selected):
                for kind in ("valve", "tube"):
                    proofs = [row[kind+"_fit"]["seat"]]
                    if q.export_step:
                        proofs.append(result["step_trial"]["readback_fits"][i][kind]["seat"])
                    margin = min(proof["margin_mm"] for proof in proofs)
                    limits.append(dict(occurrence=ports[i][1].occurrence, member=kind,
                                       gap_lower_mm=min(proof["gap_lower_mm"] for proof in proofs),
                                       margin_mm=margin))
            result["seat_limits"] = limits
    return result
