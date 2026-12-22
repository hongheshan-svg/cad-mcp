"""Match archived cylindrical rim pairs in the common assembly coordinate frame."""
import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .ir.assembly_resolve import apply, invert_rigid, matmul, identity, same_frame
from .nominal_mounting import _span, _stock

_Vector = Annotated[list[float], Field(min_length=3, max_length=3)]
_Row = Annotated[list[float], Field(min_length=4, max_length=4)]
_Direction = Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
_EPS = 1e-6  # coordinate comparison in mm, not a manufacturing tolerance


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Rim(_Record):
    center_mm: _Vector
    radius_mm: float = Field(gt=0)
    axis: _Vector


class Wall(_Record):
    origin_mm: _Vector | None = None
    area_mm2: float | None = Field(None, gt=0)
    radius_mm: float = Field(gt=0)
    axis: _Vector
    circular_rims: list[Rim]


class Member(_Record):
    instance: str = Field(pattern=r"\S")
    configuration: str = Field(pattern=r"\S")
    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    suppressed: bool
    arm_from_part_mm: list[_Row] = Field(min_length=4, max_length=4)
    bounds_mm: list[float] = Field(min_length=6, max_length=6)
    cylinders: list[Wall] = Field(min_length=1)


class RunnerReadback(_Record):
    assembly_configuration: str = Field(pattern=r"\S")
    across: _Direction
    along: _Direction
    inward: _Direction
    axis_zero_mm: float
    plate: Member
    runner: Member
    runner_bore_mm: float = Field(gt=0)


class Shoulder(_Record):
    center_mm: _Vector
    normal: _Vector
    inner_diameter_mm: float = Field(gt=0)
    outer_diameter_mm: float = Field(gt=0)
    area_mm2: float = Field(gt=0)


class RunnerTrialReadback(RunnerReadback):
    assembly_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    plate_annuli: list[Shoulder] = Field(min_length=1)


def _coord(direction):
    return "XYZ".index(direction[1]), 1 if direction[0] == "+" else -1


def _bounds(member, direction):
    k, sign = _coord(direction)
    return sorted(sign*v for v in member.bounds_mm[2*k:2*k+2])


def _check(member):
    m = member.arm_from_part_mm
    det = sum(m[0][i] * (m[1][(i+1)%3]*m[2][(i+2)%3] - m[1][(i+2)%3]*m[2][(i+1)%3]) for i in range(3))
    if (abs(det-1) > 1e-8 or member.suppressed or any(a >= b for a, b in zip(member.bounds_mm[::2], member.bounds_mm[1::2]))
            or any(abs(v) > 1e9 for row in m for v in row)
            or m[3] != [0, 0, 0, 1] or not same_frame(matmul(m, invert_rigid(m)), identity(), tol=1e-8)):
        raise ValueError("expected enabled member, ordered XYZ limit pairs and rigid pose")


def _segments(member, directions):
    m = member.arm_from_part_mm
    axes = [_coord(d) for d in directions]

    def point(v):
        p = apply(m, v)
        return [s*p[k] for k, s in axes]

    def parallel(v):
        k, _ = axes[2]
        return abs(math.hypot(*v)-1) < 1e-8 and abs(abs(sum(a*b for a, b in zip(m[k][:3], v)))-1) < 1e-10

    for wall in member.cylinders:
        diameter = wall.radius_mm*2
        if not parallel(wall.axis) or len(wall.circular_rims) != 2:
            continue
        origin = point(wall.origin_mm or wall.circular_rims[0].center_mm)
        ends = []
        for rim in wall.circular_rims:
            center = point(rim.center_mm)
            if (not parallel(rim.axis) or abs(rim.radius_mm*2-diameter) > _EPS
                    or math.dist(center[:2], origin[:2]) > _EPS):
                break
            ends.append(center)
        if len(ends) == 2:
            start, end = sorted(ends, key=lambda v: v[2])
            if end[2]-start[2] > _EPS:
                yield start, end, wall.area_mm2, diameter


def measure_station(data, axis, part, seats):
    """Baseline only. Signed assembly axes correspond to plate +X, +Y and inward -Z."""
    directions = (data.across, data.along, data.inward)
    if len({d[1] for d in directions}) != 3:
        raise ValueError("expected distinct axes for travel, transverse and drilling directions")
    (i, a), (j, b), (k, c) = map(_coord, directions)
    if a*b*c != (-1 if (i+1)%3 == j else 1):
        raise ValueError("plate coordinates must be right handed with inward along negative Z")
    plate, runner = data.plate, data.runner
    _check(plate)
    _check(runner)
    if plate.instance == runner.instance:
        raise ValueError("plate and runner must be distinct occurrences")
    travel = _bounds(runner, data.along)
    interval = [v-data.axis_zero_mm for v in travel]
    if math.dist(interval, axis.carriage_mm) > _EPS:
        raise ValueError("archived runner ends disagree with station axis")
    centers = []
    for d, width in zip(directions[:2], (part.profile.data["width"], part.profile.data["height"])):
        lo, hi = _bounds(plate, d)
        if abs(hi-lo-width) > _EPS:
            raise ValueError("plate extent disagrees with the baseline")
        centers.append((lo+hi)/2)
    top, bottom = _bounds(plate, data.inward)
    stock = _stock(part)
    if not stock or abs(bottom-top-part.thickness) > _EPS:
        raise ValueError("expected rectangular baseline stock")
    entry = _bounds(runner, data.inward)[0]
    if data.runner_bore_mm >= seats.drill:
        raise ValueError("expected runner bore smaller than the plate clearance hole")
    plate_segments = list(_segments(plate, directions))
    groups = [(plate_segments, seats.cbore[0]), (plate_segments, seats.drill),
              (list(_segments(runner, directions)), data.runner_bore_mm)]
    results = []
    for inst in seats.instances:
        location = [u+v for u, v in zip(centers, inst.xyz[:2])]
        ends = []
        for group, diameter in groups:
            aligned = [pair for pair in group if math.dist(pair[0][:2], location) <= _EPS]
            hits = [pair for pair in aligned if abs(pair[3]-diameter) <= _EPS]
            if len(hits) != 1:
                found = ", ".join(f"{row[3]:g}" for row in aligned) or "none"
                raise ValueError(f"{seats.name}[{inst.index}] expected one diameter {diameter:g} mm, "
                                 f"aligned diameters (mm): {found}")
            group.remove(hits[0])
            start, end, area, _ = hits[0]
            if isinstance(data, RunnerTrialReadback):
                expected_area = math.pi * diameter * (end[2]-start[2])
                if area is None or not math.isclose(area, expected_area, rel_tol=1e-6, abs_tol=1e-6):
                    raise ValueError("trial cylinder area disagrees with full wall")
            ends.extend((start, end))
        span = _span(stock, inst, seats.drill/2)
        if span is None:
            raise ValueError("unknown hole exit")
        expected = [top, top+seats.cbore[1], top+seats.cbore[1], top+span, entry]
        if (any(math.dist(p, [*location, depth]) > _EPS for p, depth in zip(ends, expected))
                or math.dist(ends[3], ends[4]) > _EPS or math.dist(ends[5][:2], location) > _EPS):
            raise ValueError("non-contiguous or displaced mounting stack")
        if ends[5][2] > _bounds(runner, data.inward)[1]+_EPS:
            raise ValueError("cylindrical wall beyond runner")
        if isinstance(data, RunnerTrialReadback):
            _shoulder(data, seats, directions, ends[1])
        results.append(dict(index=inst.index, along_mm=ends[4][1]-data.axis_zero_mm,
                            grip_mm=ends[3][2]-ends[2][2], runner_wall_length_mm=ends[5][2]-ends[4][2]))
    rows = [r["along_mm"] for r in results]
    offsets = [min(rows)-interval[0], interval[1]-max(rows)]
    if min(offsets) < data.runner_bore_mm/2:
        raise ValueError("mounting row outside runner")
    return dict(assembly_configuration=data.assembly_configuration,
                members=[m.model_dump(include={"instance", "configuration", "sha256"}) for m in (plate, runner)],
                holes=results, end_to_row_mm=offsets,
                hole_center_minus_envelope_center_mm=(min(rows)+max(rows)-sum(interval))/2,
                thread_verified=False, trial_verified=False)


def _shoulder(data, seats, directions, location):
    matrix = data.plate.arm_from_part_mm
    k, sign = _coord(data.inward)
    matches = []
    for annulus in data.plate_annuli:
        point = apply(matrix, annulus.center_mm)
        center = [s*point[i] for i, s in map(_coord, directions)]
        if math.dist(center, location) <= _EPS:
            matches.append(annulus)
    if len(matches) != 1:
        raise ValueError("missing or ambiguous trial shoulder")
    face = matches[0]
    expected = math.pi*(seats.cbore[0]**2-seats.drill**2)/4
    normal = sign*sum(a*b for a, b in zip(matrix[k][:3], face.normal))
    if (abs(math.hypot(*face.normal)-1) > 1e-8 or abs(normal+1) > 1e-8
            or abs(face.inner_diameter_mm-seats.drill) > _EPS
            or abs(face.outer_diameter_mm-seats.cbore[0]) > _EPS
            or not math.isclose(face.area_mm2, expected, rel_tol=1e-6, abs_tol=1e-6)):
        raise ValueError("trial shoulder is incomplete or reversed")


def measure_trial(req, selected, part, seats, baseline):
    axes = {req.station: req.axis, **req.shared_axes}
    if not baseline or set(req.trial_readbacks) != set(axes):
        raise ValueError("require baseline and trial for every station")
    if len({t.plate.sha256.lower() for t in req.trial_readbacks.values()}) != 1:
        raise ValueError("expected one common trial plate revision")
    delta = selected["runner_delta_mm"][1]
    reports = {}
    for name, trial in req.trial_readbacks.items():
        prior = req.readbacks[name]
        if (trial.runner.sha256.lower() != prior.runner.sha256.lower()
                or trial.runner.configuration != prior.runner.configuration
                or trial.runner_bore_mm != prior.runner_bore_mm
                or trial.plate.sha256.lower() == prior.plate.sha256.lower()):
            raise ValueError("unexpected runner revision, configuration or unchanged plate")
        axis = axes[name]
        moved = axis.model_copy(update={"carriage_mm": [v+delta for v in axis.carriage_mm]})
        try:
            report = measure_station(trial, moved, part, seats)
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc
        for old, new in zip(baseline[name]["holes"], report["holes"], strict=True):
            if (abs(new["along_mm"]-old["along_mm"]-delta) > _EPS
                    or abs(new["runner_wall_length_mm"]-old["runner_wall_length_mm"]) > _EPS):
                raise ValueError("runner wall or hole displacement mismatch")
        report.update(assembly_sha256=trial.assembly_sha256, matched_shoulders=len(report["holes"]),
                      interface_geometry_matched=True, shift_mm=delta)
        reports[name] = report
    return reports
