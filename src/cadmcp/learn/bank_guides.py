"""Verify mounted, co-registered Z guides against the actual floating follower range."""
import math

from ..ir.assembly_resolve import invert_rigid, matmul, same_frame, translate
from ..traverse_trial import _walls
from .bank_stroke import EPS, ZERO, _moving
from .guide_travel import check_guide_travel
from .port_bank import _read
from .rest_slide import block_pattern
from .step_access import _cylinder
from .step_pair import _bounds, _common, _mounted
from .translation import _box_gap, _distance


def _openings(part, diameter, y, top):
    return [(x, z) for x, z, d, a, b in _walls(part, 1)
            if abs(d-diameter) <= EPS and abs((b if top else a)-y) <= EPS]


def _aligned(centers, targets, limit):
    unused = set(targets)
    matches = []
    for center in centers:
        hits = [p for p in targets if math.dist(center, p) <= limit+EPS]
        if len(hits) != 1 or hits[0] not in unused:
            raise ValueError("guide installation hole missing, reused or ambiguous")
        unused.remove(hits[0])
        matches.append(dict(center_mm=center, mating_mm=hits[0], offset_mm=math.dist(center, hits[0])))
    return matches


def _rail_centers(spec, rail):
    # A relief groove may interrupt the small cylindrical wall at the backing.
    # Measure the straight bore behind the shoulder and test the open core separately.
    lo, hi = _bounds(rail)
    if abs(lo[1]) > EPS:
        raise ValueError("rail backing plane must be at local Y=0")
    centers = []
    for x, z, d, y, end in _walls(rail, 1):
        if abs(d-spec.rail_counterbore_mm) > EPS or abs(end-hi[1]) > EPS:
            continue
        if y <= EPS:
            raise ValueError("missing rail shoulder")
        radius = spec.rail_clearance_mm/2
        core = _cylinder((x, 0., z), (0., 1., 0.), radius-EPS, -1., y+EPS)
        if _common(rail, core) > EPS:
            raise ValueError("obstructed rail bore")
        # Check a full ring of material just behind the counterbore.
        depth = min(.1, y/2)
        outer = min(radius+.1, (radius+d/2)/2)
        probe = _cylinder((x, 0., z), (0., 1., 0.), outer, y-depth, y)
        expected = math.pi*(outer**2-radius**2)*depth
        if not math.isclose(_common(rail, probe), expected, rel_tol=1e-5, abs_tol=1e-6):
            raise ValueError("rail bore does not match shoulder ring")
        centers.append((x, z))
    if len(centers) != spec.rail_count:
        raise ValueError("wrong rail mounting count")
    return centers


def _intervals(origin, sign, axis, work, block, rail, reserve):
    """All offsets are on the local Z axis. The input block is at the working reference."""
    lower, upper = _bounds(block)
    lo, hi = _bounds(rail)
    left, right = lo[2]-lower[2], hi[2]-upper[2]
    windows = {}
    for key, span in (("working", (0., work)),
                      ("driven", (axis["follower_at_retract_mm"], axis["follower_at_extend_mm"])),
                      ("free", axis["follower_range_mm"])):
        start, stop = sorted(origin+sign*x for x in span)
        gaps = [start-left, right-stop]
        windows[key] = dict(block_z_mm=[start, stop], end_gaps_mm=gaps,
                            shortfall_mm=[max(0., reserve-v) for v in gaps])
    # A cylinder position must be safe for both shoulders, even under external force.
    if left+reserve > right-reserve:
        return dict(windows, rod_window_mm=None)
    a, b = sorted(sign*(x-origin) for x in (left+reserve, right-reserve))
    start = a-axis["follower_range_mm"][0]
    stop = b-axis["follower_at_retract_mm"]
    windows["rod_window_mm"] = [start, stop] if start <= stop else None
    return windows


def _verify(spec, mount, drive, axis, items, extended):
    pose = mount.rail_pose_mm
    inverse = invert_rigid(pose)
    relative = matmul(inverse, mount.block_pose_mm)
    origin = relative[2][3]
    # Allow STEP coordinate roundoff, but test the actual installed solid without snapping.
    if not same_frame(relative, translate(0., 0., origin)) or any(
            abs(relative[i][j]-int(i == j)) > 1e-10 for i in range(3) for j in range(3)):
        raise ValueError("guide requires a co-registered block translating on local Z")
    z = [row[2] for row in pose[:3]]
    sign = 1 if math.sumprod(z, drive["axis"]) > 0 else -1
    if math.dist(z, [sign*u for u in drive["axis"]]) > 1e-9:
        raise ValueError("rail and cylinder must be parallel")

    def local(key):
        return _mounted(items[key], inverse[:3])

    rail = local(drive["rail"])
    backing = local(mount.backing)
    fork = local(drive["fork"])
    installed = local(drive["block"])
    shift = origin+sign*(axis["follower_at_extend_mm"] if extended else 0.)
    block = _mounted(installed, translate(0., 0., -shift)[:3])
    pattern = block_pattern(block, spec.block_bore_mm)
    for first, second in [(rail, backing), (installed, fork)]:
        gap, overlap = _distance(first, second, ZERO)
        if gap > EPS or overlap:
            raise ValueError("guide or block does not seat on mounting member")
    rail_holes = _aligned(_rail_centers(spec, rail), _openings(backing, spec.backing_pilot_mm, 0., True),
                          spec.max_offset_mm)
    face = pattern["face_y_mm"]
    block_holes = _aligned(_openings(installed, spec.block_bore_mm, face, True),
                           _openings(fork, spec.fork_clearance_mm, face, False), spec.max_offset_mm)
    if len(block_holes) != 4:
        raise ValueError("expected four block mounting holes")
    windows = _intervals(origin, sign, axis, drive["working_range_mm"][1]-drive["working_range_mm"][0],
                         block, rail, spec.end_reserve_mm)
    path = check_guide_travel(block, rail, *windows["free"]["block_z_mm"], spec.end_reserve_mm)
    return dict(occurrence=drive["occurrence"], rail=drive["rail"], block=drive["block"], backing=mount.backing,
                direction=sign, reference_z_mm=origin, rail_holes=rail_holes, block_holes=block_holes,
                ranges=windows, profile=path, fastening_verified=False, load_verified=False)


def fit_guides(spec, sources, items, drives, axes, *, extended=False):
    by_name = {m.occurrence: m for m in spec.mounts}
    if not extended:
        rail, block = (_read(1, data)[0] for data in sources)
        cylinder_members = {d[k] for d in drives for k in ("nut", "rod", "housing")}
        for i, d in enumerate(drives):
            mount = by_name[d["occurrence"]]
            if mount.backing in cylinder_members:
                raise ValueError("cannot use a cylinder member as rail backing")
            d.update(rail=f"rail/{i}", block=f"block/{i}", followers=[*d["followers"], f"block/{i}"])
            items[d["rail"]] = _mounted(rail, mount.rail_pose_mm[:3])
            items[d["block"]] = _mounted(block, mount.block_pose_mm[:3])
    fixed = items.keys()-{k for d in drives for k in _moving(d)}
    rows = []
    for d, axis in zip(drives, axes, strict=True):
        mount = by_name[d["occurrence"]]
        rail = items[d["rail"]]
        for k in sorted(fixed-{mount.backing, d["rail"]}):
            if _box_gap(_bounds(rail), _bounds(items[k]), ZERO, ZERO) <= EPS:
                if _distance(rail, items[k], ZERO)[0] <= EPS:
                    raise ValueError(f"unintended rail contact with {k}")
        rows.append(_verify(spec, mount, d, axis, items, extended))
    return dict(basis=spec.basis, rail_sha256=spec.rail.sha256, block_sha256=spec.block.sha256,
                axes=rows, nominal_clear=all(x["profile"]["continuous_nonpenetration"] for x in rows))
