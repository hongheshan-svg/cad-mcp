"""Find solid interference witnesses for straight removal of a rigid group."""
import math

from .contact_sweep import TOL, PrismMismatch, box_separation, contact_sweep, swept_bounds
from .step_pair import _bounds


class GroupWithdrawal:
    """One local assembly, shared by alternative groupings at the same pose."""

    def __init__(self, bodies, inventory):
        self.bodies = bodies
        self.boxes = {k: _bounds(shape) for k, shape in bodies.items()}
        self.inventory = inventory
        self.start = {}
        self.paths = {}

    def _pair(self, k, other, delta):
        key = k, other
        if key in self.start:
            return self.start[key]
        try:
            row = contact_sweep(self.bodies[k], self.bodies[other], delta)
        except PrismMismatch:
            row = contact_sweep(self.bodies[other], self.bodies[k], tuple(-d for d in delta))
            row["reverse_frame"] = True
        if row.get("at") == "start":
            row = dict(status="initial_overlap", overlap_mm3=row["overlap_mm3"])
            self.start[key] = row
        return row

    def screen(self, moving, delta):
        """A positive witness rules out this straight segment. No early acceptance."""
        moving = set(moving)
        if (not moving or not moving < self.bodies.keys() or len(delta) != 3 or not any(delta)
                or not all(math.isfinite(d) for d in delta)):
            raise ValueError("require a moving group and a nonzero translation")
        delta = tuple(delta)
        others = self.bodies.keys()-moving
        distance = math.hypot(*delta)
        axis = tuple(d/distance for d in delta)

        def support(key, far):
            bounds = self.boxes[key]
            return math.fsum(d*bounds[int((d > 0) == far)][i] for i, d in enumerate(axis))

        # A positive projection gap proves that the entire moving set is
        # outside the other boxes at the endpoint, regardless of path hits.
        outside_gap = (distance + min(support(k, False) for k in moving)
                       - max(support(k, True) for k in others))
        candidates = []
        for k in sorted(moving):
            sweep = swept_bounds(self.boxes[k], delta)
            for other in sorted(others):
                if box_separation(sweep, self.boxes[other]) <= TOL:
                    candidates.append((k, other))
        evidence = []
        blocked = unknown = False
        for k, other in candidates:
            key = k, other, delta
            if self.inventory[k]["proxy"] or self.inventory[other]["proxy"]:
                row = dict(status="needs_exports")
            elif key in self.paths:
                row = self.paths[key]
            elif len(self.paths) >= 256:
                row = dict(status="unresolved", reason="pair_limit")
            else:
                try:
                    row = self._pair(k, other, delta)
                except (ValueError, RuntimeError) as exc:
                    row = dict(status="unresolved", reason=str(exc))
                self.paths[key] = row
            evidence.append(dict(moving=k, fixed=other, **row))
            if row["status"] == "overlap":
                blocked = True
                break
            if row["status"] not in ("no_nominal_overlap", "box_separated"):
                unknown = True
        return dict(status="blocked" if blocked else "unresolved" if unknown else "no_nominal_overlap",
                    displacement_mm=delta, pairs_screened=len(moving)*len(others), candidates=len(candidates),
                    end_box_projection_gap_mm=outside_gap, end_beyond_boxes=outside_gap > TOL,
                    stopped_early=len(evidence)<len(candidates), evidence=evidence,
                    clearance_verified=False, mounting_route_verified=False, motion_authorized=False)
