"""Place identical seats on disjoint rows of blind pilots in one backing STEP."""
import base64
import hashlib
import math
from itertools import combinations

from ..ir.assembly_resolve import invert_rigid
from .mount_support import check_mount_support
from .step_pair import _bounds, _cross, _mounted, _read
from .step_scene import EPS, _local_geometry
from .translation import _distance


def _dot(a, b):
    return math.fsum(x*y for x, y in zip(a, b, strict=True))


def _rows(q, pilots):
    ref = q.backing_layout
    x, z = ref.opening, ref.outward
    if (any(abs(math.hypot(*v)-1) > 1e-10 for v in (x, z)) or abs(_dot(x, z)) > 1e-10):
        raise ValueError("opening and outward must be perpendicular unit vectors")
    y = _cross(z, x)
    inward = [-n for n in z]
    hits = [p for p in pilots if math.dist(p["inward"], inward) <= 1e-8
            and abs(p["pilot_diameter_mm"]-q.pilot_mm) <= EPS]
    if len(hits) != ref.expected_rows*q.count:
        raise ValueError("blind pilot count differs from the required complete layout")
    if len({p["plane_face"] for p in hits}) != 1:
        raise ValueError("require a single backing face for all rows")
    if any(abs(p["straight_depth_mm"]-q.drill_depth_mm) > EPS for p in hits):
        raise ValueError("backing pilot depth differs from the mounting specification")

    points = [p["rim_center_mm"] for p in hits]
    rows = []
    # The smallest remaining Y cannot be an interior point of any valid row.
    # Matching the whole vector prevents bridging parallel banks at the same pitch.
    while points:
        start = min(points, key=lambda pt: (_dot(y, pt), _dot(x, pt)))
        row = []
        for i in range(q.count):
            target = [v+i*q.pitch_mm*n for v, n in zip(start, y)]
            matches = [j for j, pt in enumerate(points) if math.dist(pt, target) <= EPS]
            if len(matches) != 1:
                raise ValueError("missing or ambiguous pilot in the requested opening direction")
            row.append(points.pop(matches[0]))
        center = [math.fsum(coord)/q.count for coord in zip(*row)]
        pose = [list(v) for v in zip(x, y, z, center)] + [[0., 0., 0., 1.]]
        rows.append(dict(center_mm=center, entries_mm=row, backing_from_mount_mm=pose))
    return rows


def prepare_layout(q, data, load=None):
    ref = q.backing_layout
    if hashlib.sha256(data).hexdigest() != ref.sha256:
        raise ValueError("backing STEP digest changed")
    _, walls = _local_geometry(data)
    rows = _rows(q, [w["pilot"] for w in walls if w.get("pilot")])
    registration = dict(basis=ref.basis, sha256=ref.sha256, rows=rows, pilot_count=q.count*len(rows),
                        thread_verified=False, native_assembly_verified=False)
    neighbors, cache, records = {}, {}, {}
    mounts, pilots, occupied = {}, {}, set()
    if any(n.through_mount for n in ref.neighbors):
        from .neighbor_mount import register_mount, through_pilots
        from .step_counterbores import counterbores_from_bytes

        backing_holes = counterbores_from_bytes(data)
        required = {(n.step, n.sha256) for n in ref.neighbors if n.through_mount}
    else:
        required = set()
    total = 0
    for i, n in enumerate(ref.neighbors, 1):
        key = f"Neighbor{i}"
        source = (n.step, n.sha256)
        if source not in cache:
            if load is None:
                raise ValueError("backing neighbors require a verified STEP source")
            raw = load(n)
            total += len(raw)
            if total > 32 << 20:
                raise ValueError("backing neighbors exceed 32 MiB")
            if hashlib.sha256(raw).hexdigest() != n.sha256:
                raise ValueError("backing neighbor STEP digest changed")
            cache[source] = _read(raw)
            if source in required:
                pilots[source] = through_pilots(raw)
        neighbors[key] = _mounted(cache[source], n.backing_from_part_mm[:3])
        records[key] = n.model_dump(mode="json", exclude={"step", "saved_coupler"}, exclude_none=True)
        if n.through_mount:
            mount = register_mount(n, backing_holes, pilots[source])
            faces = {s["shoulder_face"] for s in mount["sites"]}
            if faces & occupied:
                raise ValueError("multiple neighbors claim the same backing fastener")
            occupied.update(faces)
            mounts[key] = mount
    if records:
        registration["neighbors"] = records
    return dict(backing=_read(data), neighbors=neighbors, registration=registration, mounts=mounts)


def _placed(layout, solid):
    return {f"Seat{i}": _mounted(solid, row["backing_from_mount_mm"][:3])
            for i, row in enumerate(layout["registration"]["rows"], 1)}


def _rear_trim(seat, pieces, min_rear, rear_chamfer):
    """Bound contact surviving ANY straight rear trim at fixed holes, width and chamfers."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    from .pad_support import _area, _boolean

    low, high = _bounds(seat)
    # Exclude the side strips swept by the two rear chamfers. Material in
    # the central rectangle cannot be removed while retaining the wall.
    y0, y1 = low[1]+rear_chamfer, high[1]-rear_chamfer
    area = 0.
    if y1-y0 > EPS:
        core = BRepPrimAPI_MakeBox(gp_Pnt(-min_rear, y0, -1.), min_rear, y1-y0, 2.).Solid()
        area = math.fsum(_area(_boolean(BRepAlgoAPI_Common(face, core))) for face in pieces)
    return dict(min_rear_mm=min_rear, trim_upper_mm=max(0., -low[0]-min_rear),
                retained_patch_lower_mm2=area, status="cannot_clear" if area > EPS else "needs_rebuild")


def _neighbor_checks(layout, seats, backing, neighbors, failures, min_rear, rear_chamfer):
    from .row_contact import _patch

    checks = []
    registration = layout["registration"]
    for key, shape in neighbors.items():
        ref = registration["neighbors"][key]
        required = ref["min_seat_gap_mm"]
        _, overlap = _distance(backing, shape, (0., 0., 0.))
        if overlap:
            failures.add("neighbor_penetrates_backing")
        check = dict(member=key, instance=ref["instance"], backing_overlap_mm3=overlap,
                     required_seat_gap_mm=required, seats={})
        if key in layout["mounts"]:
            from .neighbor_mount import gauge_mount

            mount = layout["mounts"][key]
            check["source_mount"] = mount
            failures.update(mount["failures"])
            check["mount_gauges"] = gauge_mount(ref["through_mount"], mount, backing, shape)
            failures.update(check["mount_gauges"]["failures"])
        if "fork_joint" in ref:
            from ..fork_joint import ForkJoint
            from .fork_joint import check_fork

            joint = ForkJoint.model_validate(ref["fork_joint"])
            others = {"Backing": backing, **seats, **{k: v for k, v in neighbors.items() if k != key}}
            check["fork_joint"] = check_fork(shape, joint, layout["mounts"].get(key), neighbors=others)
            failures.update(check["fork_joint"]["failures"])
        for name, row in zip(seats, registration["rows"], strict=True):
            gap, volume = _distance(seats[name], shape, (0., 0., 0.))
            item = dict(gap_mm=gap, overlap_mm3=volume, margin_mm=gap-required)
            if volume:
                item["status"] = "penetration"
                failures.add("seat_neighbor_penetration")
            elif gap <= EPS:
                local = invert_rigid(row["backing_from_mount_mm"])[:3]
                seat = _mounted(seats[name], local)
                pieces = []
                area, limits = _patch(_mounted(shape, local), seat, pieces=pieces, allow_empty=True)
                item.update(status="mount_patch" if area else "unresolved_contact",
                            mount_patch_mm2=area, mount_x_limits_mm=limits)
                if area and limits[0] < 0:
                    item["rear_trim"] = _rear_trim(seat, pieces, min_rear, rear_chamfer)
                failures.add("extra_mount_contact" if area else "seat_neighbor_contact")
            elif gap < required:
                item["status"] = "insufficient_gap"
                failures.add("seat_neighbor_clearance")
            else:
                item["status"] = "clear"
            check["seats"][name] = item
        checks.append(check)
    return checks


def _review(q, layout, seats, backing, neighbors, min_rear):
    failures, supports, pairs = set(), {}, []
    for i, row in enumerate(layout["registration"]["rows"], 1):
        name = f"Seat{i}"
        to_local = invert_rigid(row["backing_from_mount_mm"])[:3]
        m = check_mount_support(_mounted(seats[name], to_local), q, _mounted(backing, to_local))
        supports[name] = m
        failures.update(m["failures"])
    for first, second in combinations(seats, 2):
        gap, overlap = _distance(seats[first], seats[second], (0., 0., 0.))
        ok = overlap == 0 and gap >= q.backing_layout.min_gap_mm
        if not ok:
            failures.add("backing_seat_clearance")
        pairs.append(dict(first=first, second=second, gap_mm=gap, overlap_mm3=overlap, ok=ok))
    result = dict(scope="backing_and_seats_only", seats=supports, pairs=pairs,
                  min_gap_mm=q.backing_layout.min_gap_mm, production_release=False, motion_authorized=False)
    if neighbors:
        result.update(scope="backing_seats_and_declared_static_neighbors",
                      neighbors=_neighbor_checks(layout, seats, backing, neighbors, failures,
                                                 min_rear, q.rear_chamfer_mm),
                      neighbor_pairs_verified=False)
    if q.backing_layout.sweep:
        from ..linear_sweep import sweep_report
        from .translation import check_translation

        if failures:
            result["sweep"] = dict(status="not_run", reason="static_checks", motion_authorized=False)
        else:
            group = {"Backing": backing, **seats}
            group.update({layout["registration"]["neighbors"][k]["instance"]: v for k,v in neighbors.items()})
            report = result["sweep"] = sweep_report(q.backing_layout.sweep, group, check_translation)
            if report["status"] != "clear":
                failures.add("backing_sweep_"+report["status"])
    return dict(result, failures=sorted(failures))


def check_layout(q, layout, solid, min_rear):
    return _review(q, layout, _placed(layout, solid), layout["backing"], layout["neighbors"], min_rear)


def export_layout(q, layout, solid, min_rear):
    from .bench_export import _roundtrip

    restored, data = _roundtrip({"Backing": layout["backing"], **_placed(layout, solid), **layout["neighbors"]})
    bounds = {k: _bounds(body) for k, body in restored.items()}
    backing = restored.pop("Backing")
    neighbors = {key: restored.pop(key) for key in layout["neighbors"]}
    check = _review(q, layout, restored, backing, neighbors, min_rear)
    if check["failures"]:
        raise ValueError("failed backing layout after STEP readback")
    return dict(scope=check["scope"], sha256=hashlib.sha256(data).hexdigest(),
                step_base64=base64.b64encode(data).decode("ascii"), bounds_mm=bounds,
                readback=check, production_release=False, motion_authorized=False)
