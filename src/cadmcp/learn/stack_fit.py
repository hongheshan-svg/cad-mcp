"""Offline stacked plate placement hypotheses from two independent hole patterns."""
from itertools import combinations, product
import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..plate_layout import _rotate
from .step_pair import _bounds
from .step_scene import EPS, Number, _StepSources


class Member(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80)
    role: Literal["support", "plate", "bridge", "shim"]
    file: str = Field(pattern=r"^[^/\\:]+\.[sS][tT][eE]?[pP]$")
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    # Positive outward increments in local STEP coordinates, not the sheet frame.
    growth_mm: tuple[Number, Number, Number, Number] = (0., 0., 0., 0.)


class ShimEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    drop_mm: Number = Field(gt=EPS, le=10000)
    outside_mm: Number = Field(gt=EPS, le=10000)
    support_gap_mm: Number = Field(ge=0, le=10000)
    bypass_mm: Number | None = Field(default=None, gt=EPS, le=10000)

    @model_validator(mode="after")
    def margins(self):
        if min(self.drop_mm, self.outside_mm) <= self.support_gap_mm+EPS:
            raise ValueError("drop and exterior margin must exceed the screening gap")
        return self


class StackAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")
    shim_entry: ShimEntry | None = None
    shim_bore_mm: Number = Field(gt=EPS, le=10000)
    upper_diameter_mm: Number = Field(gt=EPS, le=10000)
    upper_reach_mm: Number = Field(gt=EPS, le=10000)
    lower_diameter_mm: Number = Field(gt=EPS, le=10000)
    lower_reach_mm: Number = Field(gt=EPS, le=10000)


class StackStudy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["stack_fit"]
    parts: list[Member] = Field(min_length=5, max_length=11)
    access: StackAccess | None = None
    pilot_mm: Number = Field(gt=0)
    clearance_mm: Number = Field(gt=0)
    window_mm: Number = Field(gt=0)

    @model_validator(mode="after")
    def validate_stack(self):
        counts = [sum(p.role == role for p in self.parts) for role in ("support", "plate", "bridge")]
        if counts not in ([2, 2, 1], [4, 4, 2]) or len(set(p.id for p in self.parts)) != len(self.parts):
            raise ValueError("expected two supports and plates per bridge with distinct identifiers")
        if sum(p.role == "shim" for p in self.parts) != int(self.access is not None):
            raise ValueError("stack access requires exactly one shim template")
        if not self.pilot_mm < self.clearance_mm < self.window_mm:
            raise ValueError("expected increasing pilot, clearance and access diameters")
        for p in self.parts:
            if min(p.growth_mm) < 0 or max(p.growth_mm) > 10000 or (p.role != "plate" and any(p.growth_mm)):
                raise ValueError("expected nonnegative plate extensions only")
        return self


def _points(geometry, diameter, z, span=None, blind=False):
    result = []
    for (pt, axis, radius), wall in zip(*geometry, strict=True):
        if abs(2*radius-diameter) > EPS or abs(pt[2]-z) > EPS or abs(abs(axis[2])-1) > EPS:
            continue
        if blind and (not wall["pilot"] or wall["pilot"]["inward"][2] > -1+EPS):
            continue
        if span is not None and abs(wall.get("length_mm", 0)-span) > EPS:
            continue
        if not wall.get("length_mm"):
            continue
        result.append(pt[:2])
    return result


def _center(points):
    return tuple(sum(col)/len(points) for col in zip(*points))


def _pose(turn, source, target, dz):
    a, b = _rotate((1, 0), turn)
    x, y = _rotate(source, turn)
    return ((a, -b, 0, target[0]-x), (b, a, 0, target[1]-y), (0, 0, 1, dz))


def _xy(pose, pt):
    return tuple(row[0]*pt[0]+row[1]*pt[1]+row[3] for row in pose[:2])


def _same(a, b):
    if len(a) != len(b):
        return False
    hits = [[i for i, pt in enumerate(b) if math.dist(pt, x) <= EPS] for x in a]
    return all(len(h) == 1 for h in hits) and len({h[0] for h in hits}) == len(b)


def _register(supports, plates, bridges):
    # Supports already share their fixture frame. No XY flips or Z inversion.
    candidates = {k: [] for k in bridges}
    mates = []
    for sid, (sp, sz) in supports.items():
        for pid, (pp, windows, low, high) in plates.items():
            for turn in range(4):
                pose = _pose(turn, _center(pp), _center(sp), sz-low)
                if _same([_xy(pose, p) for p in pp], sp):
                    mates.append((sid, pid, pose, [_xy(pose, p) for p in windows], sz+high-low))
    for first, second in combinations(mates, 2):
        if first[0] == second[0] or first[1] == second[1] or abs(first[4]-second[4]) > EPS:
            continue
        top = first[3]+second[3]
        for bid, (holes, low) in bridges.items():
            for turn in range(4):
                pose = _pose(turn, _center(holes), _center(top), first[4]-low)
                if _same([_xy(pose, p) for p in holes], top):
                    candidates[bid].append(dict(bridge=bid, supports=[first[0], second[0]],
                                                plates=[first[1], second[1]],
                                                poses={first[1]: first[2], second[1]: second[2], bid: pose}))
    return candidates


def _box(bounds, pose, growth):
    lo, hi = bounds
    corners = [_xy(pose, p) for p in product((lo[0]-growth[0], hi[0]+growth[1]),
                                             (lo[1]-growth[2], hi[1]+growth[3]))]
    return tuple((min(col), max(col)) for col in zip(*corners))+((lo[2]+pose[2][3], hi[2]+pose[2][3]),)


def _screen(parts, bounds, poses):
    boxes, expanded = {}, {}
    for part in parts:
        key = part.id
        pose = poses[key]
        boxes[key] = _box(bounds[key], pose, (0.,)*4)
        expanded[key] = _box(bounds[key], pose, part.growth_mm)
    checks = []
    for a, b in combinations(boxes, 2):
        def gap(data):
            return [max(x[0], y[0])-min(x[1], y[1]) for x, y in zip(data[a], data[b])]
        old, new = gap(boxes), gap(expanded)
        classify = lambda axes: ("separated" if max(axes) > EPS else
                                 "contact_band" if max(axes) >= -EPS else "possible_overlap")
        distance = lambda axes: math.hypot(*(max(0., value) for value in axes))
        checks.append(dict(pair=[a, b], before=classify(old), after=classify(new),
                           gap_before_mm=distance(old), gap_after_mm=distance(new)))
    return checks


def fit_stack(root, study, allowed_files):
    cache = _StepSources()
    supports, plates, bridges, bounds, keys = {}, {}, {}, {}, {}
    for p in study.parts:
        path = (root / p.file).resolve()
        if path.parent != root.resolve() or path not in allowed_files:
            raise ValueError("unapproved stack file")
        key = keys[p.id] = path, p.sha256
        bounds[p.id] = _bounds(cache[key])
        lo, hi = (xyz[2] for xyz in bounds[p.id])
        geo = cache.geometry[key]
        if p.role == "shim":
            continue
        if p.role == "support":
            points = _points(geo, study.pilot_mm, hi, blind=True)
            supports[p.id] = points, hi
        elif p.role == "plate":
            points = _points(geo, study.clearance_mm, lo)
            windows = _points(geo, study.window_mm, lo, hi-lo)
            if len(windows) != 2 or not _same(windows, _points(geo, study.window_mm, hi, hi-lo)):
                raise ValueError(f"{p.id}: expected two through access holes")
            plates[p.id] = points, windows, lo, hi
        else:
            points = _points(geo, study.pilot_mm, lo, hi-lo)
            if not _same(points, _points(geo, study.pilot_mm, hi, hi-lo)):
                raise ValueError(f"{p.id}: expected through pilots")
            bridges[p.id] = points, lo
        if len(points) != 4 or not _same(points, points):
            raise ValueError(f"{p.id}: expected four distinct interface holes")
    candidates = _register(supports, plates, bridges)
    solutions = []
    for group in product(*candidates.values()):
        if (len({s for g in group for s in g["supports"]}) != len(supports)
                or len({s for g in group for s in g["plates"]}) != len(plates)):
            continue
        if len(solutions) >= 64:
            raise ValueError("excessive stack ambiguity")
        poses = {key: _pose(0, (0, 0), (0, 0), 0) for key in supports}
        for g in group:
            poses.update(g["poses"])
        pairs = _screen([p for p in study.parts if p.role != "shim"], bounds, poses)
        gaps = [r["gap_after_mm"] for r in pairs if r["before"] == "separated"]
        summary = dict(pair_count=len(pairs), minimum_previously_separated_gap_mm=min(gaps, default=None),
                       newly_close=[r["pair"] for r in pairs if r["before"] == "separated"
                                    and r["after"] != "separated"],
                       possible_overlaps=[r["pair"] for r in pairs if r["after"] == "possible_overlap"],
                       contact_band=[r["pair"] for r in pairs if r["after"] == "contact_band"])
        solutions.append(dict(summary=summary, groups=[{k: v for k, v in g.items() if k != "poses"} for g in group],
                              poses=poses, envelope_pairs=pairs))
    report = dict(status="hold", production_release=False, assembly_verified=False, selected=None,
                mode="stack_fit", solution_count=len(solutions), assumptions=["shared_support_frame", "flush_z_stack", "quarter_turns_only",
                                               "concentric_access", "bounding_boxes_only"],
                candidate_counts={k: len(v) for k, v in candidates.items()}, solutions=solutions)
    if study.access:
        from .stack_access import check_stack_access

        report["access"] = check_stack_access(study, solutions, cache, keys, bounds, plates)
        report["assumptions"].extend(["shim_under_each_window", "shim_axes_follow_plate"])
    return report
