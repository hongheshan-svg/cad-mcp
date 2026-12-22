"""Prioritize changed relationships across module boundaries at two static placements."""
import math
from pathlib import Path

from ..ir.assembly_resolve import invert_rigid, matmul


def _valid(box):
    return (isinstance(box, list) and len(box) == 6
            and all(type(x) in (float, int) and math.isfinite(x) for x in box)
            and all(box[i] < box[i+3] for i in range(3)))


def _gaps(bodies, distance):
    # Sweep in the assembly frame. A role can own several disconnected solids.
    active, pairs, visits = [], {}, 0
    for box, role in sorted(bodies):
        active = [(b, r) for b, r in active if box[0]-b[3] <= distance]
        visits += len(active)
        if visits > 2_000_000:
            raise ValueError("split dense neighbor screen into smaller assemblies")
        for other, name in active:
            if name == role:
                continue
            gap = math.hypot(*(max(0., box[k]-other[k+3], other[k]-box[k+3]) for k in range(3)))
            if gap <= distance:
                key = tuple(sorted((name, role)))
                pairs[key] = min(gap, pairs.get(key, math.inf))
                if len(pairs) > 20_000:
                    raise ValueError("split dense neighbor screen into smaller assemblies")
        active.append((box, role))
    return pairs


def body_inventory(snapshot, occurrences, roles):
    boxes = snapshot.get("part_bounds_mm")
    parts = {p for p, (f, _, _) in occurrences.items() if Path(f).suffix.lower() == ".sldprt"}
    if not isinstance(boxes, dict) or set(boxes) != parts:
        raise ValueError("need bounds for every active part and no other members")
    definitions, matrices, bodies, bounds = {}, {}, [], {}
    for path in parts:
        file, config, matrix = occurrences[path]
        role = roles[path]
        rows = boxes[path]
        if (not isinstance(rows, list) or not rows or len(rows)+len(bodies) > 16384
                or not all(_valid(b) for b in rows)):
            raise ValueError("invalid or excessive solid bounds")
        definitions[role] = (snapshot["native_sha256"][file], config, len(rows))
        matrices[role] = matrix
        bounds[role] = rows
        bodies.extend((b, role) for b in rows)
    return definitions, matrices, bodies, bounds


def nearby(snapshot, occurrences, roles, distance):
    definitions, matrices, bodies, bounds = body_inventory(snapshot, occurrences, roles)
    return definitions, matrices, _gaps(bodies, distance), bounds


def compare_neighbors(previous, current, distance, pose_key):
    old, a, left, _ = previous
    new, b, right, _ = current
    changed = []
    for pair in sorted(left.keys() | right.keys()):
        x, y = pair
        reasons = []
        if pair not in left:
            reasons.append("only_current_screen")
        if pair not in right:
            reasons.append("only_previous_screen")
        if any(old.get(r) != new.get(r) for r in pair):
            reasons.append("member_definition")
        elif pose_key(matmul(invert_rigid(a[x]), a[y])) != pose_key(matmul(invert_rigid(b[x]), b[y])):
            reasons.append("relative_pose")
        if reasons:
            changed.append(dict(roles=list(pair), reasons=reasons,
                                before_box_gap_mm=left.get(pair), after_box_gap_mm=right.get(pair)))
    return dict(screen_distance_mm=distance, previous_pairs=len(left), current_pairs=len(right),
                unchanged_pairs=len(left.keys() | right.keys())-len(changed), review_pairs=changed,
                scope="two_static_assembly_axis_aligned_body_boxes", clearance_verified=False,
                motion_verified=False)


class PairChecks:
    """Cache a verified local solid set once per definition, never per instance name."""

    def __init__(self, exports, load):
        self.refs = {(e.native_sha256, e.configuration): e for e in exports}
        if len(self.refs) != len(exports):
            raise ValueError("provide a single export per component definition")
        self.load = load
        self.solids = {}
        self.remaining = 256

    def all_used(self):
        return self.refs.keys() == self.solids.keys()

    def placed(self, scene, role):
        from ..installed_tools import _check_bounds
        from .step_leaf import _measure
        from .step_pair import _mounted

        definitions, matrices, _, bounds = scene
        key = definitions[role][:2]
        if key not in self.solids:
            solids = []
            _measure(len(bounds[role]), self.load(self.refs[key]), _capture=solids)
            self.solids[key] = solids
        _check_bounds(self.solids[key], matrices[role], bounds[role])
        return [_mounted(s, matrices[role][:3]) for s in self.solids[key]]

    def _measure_pair(self, scene, pair):
        from OCP.BRepExtrema import BRepExtrema_DistShapeShape
        from .step_pair import ConflictingZero, _common

        definitions = scene[0]
        if not all(r in definitions and definitions[r][:2] in self.refs for r in pair):
            return None
        self.remaining -= math.prod(definitions[r][2] for r in pair)
        if self.remaining < 0:
            raise ValueError("split solid comparison at 256 body pairs")
        a, b = (self.placed(scene, r) for r in pair)
        gap, peak = math.inf, 0.
        conflicts = []
        for i, x in enumerate(a, 1):
            for j, y in enumerate(b, 1):
                op = BRepExtrema_DistShapeShape(x, y)
                if not op.IsDone() or not math.isfinite(op.Value()) or op.Value() < 0:
                    raise ValueError("invalid solid distance")
                gap = min(gap, op.Value())
                try:
                    peak = max(peak, _common(x, y))
                except ConflictingZero as exc:
                    conflicts.append(dict(body_indices=[i, j], witness=exc.witness))
        status = "overlap" if peak else "near_zero" if gap <= 1e-6 else "separated"
        return dict(status="conflicting_zero" if conflicts else status, distance_mm=gap,
                    largest_body_overlap_mm3=None if conflicts else peak, conflicts=conflicts,
                    step_sha256=[self.refs[definitions[r][:2]].sha256 for r in pair])

    def inspect(self, neighbors, previous, current):
        for row in neighbors["review_pairs"]:
            # Check both placements even when the old/new pair was outside one screen.
            old = self._measure_pair(previous, row["roles"])
            new = self._measure_pair(current, row["roles"])
            if old or new:
                row["static_solids"] = dict(before=old, after=new)
