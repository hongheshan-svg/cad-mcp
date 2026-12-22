"""Check a possible cylindrical side locator against a trimmed outer support plane."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from .ir.common import Strict
from .ir.assembly_resolve import apply, invert_rigid, matmul
from .pair_regions import PairMember, Scalar

Vector = tuple[Scalar, Scalar, Scalar]
Length = Annotated[float, Field(strict=True, gt=0, le=1e5)]
EPS = 1e-5  # geometry comparison in mm, never a manufacturing allowance


def dot(a, b):
    return math.fsum(x*y for x, y in zip(a, b, strict=True))


def sub(a, b):
    return tuple(x-y for x, y in zip(a, b, strict=True))


def advance(origin, direction, d):
    return tuple(x+d*y for x, y in zip(origin, direction, strict=True))


class LocatorGeometry(Strict):
    basis: str = Field(pattern=r"\S", max_length=512)
    mouths_mm: list[Vector] = Field(min_length=1, max_length=16, description="底件局部坐标中的平底盲孔口圆心")
    outward: Vector = Field(description="从孔底指向孔外的单位向量，底件坐标")
    toward: Vector = Field(description="从销轴指向相邻件外侧平面的单位向量，底件坐标")
    trial_diameter_mm: Length
    projection_mm: Length = Field(description="从孔口向外的假设伸出量，不含埋入长度")
    distance_error_mm: float | None = Field(None, strict=True, ge=0, le=1e5, description="轴线到侧面总距离的双向极限偏差")
    diameter_limits_mm: tuple[Length, Length] | None = None

    @model_validator(mode="after")
    def geometry(self):
        if (any(abs(math.hypot(*v)-1) > 1e-10 for v in (self.outward, self.toward))
                or abs(dot(self.outward, self.toward)) > 1e-10):
            raise ValueError("require perpendicular unit vectors")
        for i, a in enumerate(self.mouths_mm):
            for b in self.mouths_mm[:i]:
                if abs(dot(sub(a, b), self.outward)) > EPS or math.dist(a, b) <= self.trial_diameter_mm:
                    raise ValueError("require separate trial cylinders on one mounting plane")
        if self.diameter_limits_mm and not self.diameter_limits_mm[0] <= self.trial_diameter_mm <= self.diameter_limits_mm[1]:
            raise ValueError("limits must bracket the trial diameter")
        return self


class InstalledLocatorPair(Strict):
    assembly_file: str = Field(pattern=r"\S")
    assembly_configuration: str = Field(pattern=r"\S")
    base_instance: str = Field(pattern=r"\S", max_length=256)
    mate_instance: str = Field(pattern=r"\S", max_length=256)

    def members(self, structure, paths):
        if structure.get("ok") is not True or structure["configuration"] != self.assembly_configuration:
            raise ValueError("unexpected active assembly configuration")
        members = []
        for name, path in zip((self.base_instance, self.mate_instance), paths, strict=True):
            rows = [r for r in structure["locations"] if r["path"] == name.split("/")]
            if len(rows) != 1 or any(name.split("/")[:len(s)] == s for s in structure["suppressed"]):
                raise ValueError(f"missing, suppressed or ambiguous instance {name}")
            row, = rows
            file, configuration = row["definition"].rsplit("|", 1)
            if file != str(path):
                raise ValueError(f"{name} does not reference the requested workspace part")
            members.append(PairMember(instance=name, configuration=configuration, pose=row["matrix_mm"],
                                      sha256=structure["native_sha256"][file]))
        return dict(base=members[0], mate=members[1])

    def bind(self, structure, paths):
        return LocatorPair(**self.members(structure, paths))


class InstalledSideLocator(LocatorGeometry, InstalledLocatorPair):
    def bind(self, structure, paths):
        return SideLocator(**self.members(structure, paths), **self.model_dump(include=set(LocatorGeometry.model_fields)))


class LocatorPair(Strict):
    base: PairMember
    mate: PairMember

    @model_validator(mode="after")
    def distinct(self):
        if self.base.instance.casefold() == self.mate.instance.casefold():
            raise ValueError("require two different occurrences")
        return self

    def mate_from_base(self):
        return matmul(invert_rigid(self.mate.pose), self.base.pose)


class SideLocator(LocatorGeometry, LocatorPair):
    def in_mate(self):
        m = self.mate_from_base()
        return ([apply(m, p) for p in self.mouths_mm],
                tuple(dot(r[:3], self.outward) for r in m[:3]),
                tuple(dot(r[:3], self.toward) for r in m[:3]))


def _wall(site, axis, walls):
    matches = []
    for wall in walls:
        start, end = sorted(wall["rims"], key=lambda rim: math.dist(site, rim["center_mm"]))
        if math.dist(site, start["center_mm"]) > EPS:
            continue
        depth = dot(sub(start["center_mm"], end["center_mm"]), axis)
        radius = start["radius_mm"]
        if (not depth > EPS or not radius > EPS or start["disk"] or not end["disk"]
                or math.dist(advance(start["center_mm"], axis, -depth), end["center_mm"]) > EPS
                or any(math.dist(r["normal"], axis) > 1e-7 or abs(r["radius_mm"]-radius) > EPS
                       or abs(abs(dot(r["axis"], axis))-1) > 1e-8 for r in (start, end))
                or not math.isclose(wall["area_mm2"], 2*math.pi*radius*depth, rel_tol=1e-6)):
            continue
        matches.append(dict(diameter_mm=2*radius, straight_depth_mm=depth, floor_mm=end["center_mm"]))
    if len(matches) != 1:
        raise ValueError(f"no unique complete flat-bottom bore at {site}")
    return matches[0]


def trimmed_spans(origin, axis, normal, length, lines, circles, closest):
    """Partition the projected generator by all trim crossings, then test each open interval."""
    transverse = tuple(axis[i-2]*normal[i-1]-axis[i-1]*normal[i-2] for i in range(3))
    cuts = {0., length}
    coincident = []

    def uv(p):
        delta = sub(p, origin)
        if abs(dot(delta, normal)) > EPS:
            raise ValueError("nonplanar trim")
        return dot(delta, axis), dot(delta, transverse)

    for a, b in lines:
        u, v = uv(a)
        x, y = uv(b)
        if max(abs(v), abs(y)) <= EPS:
            coincident.append(sorted((u, x)))
            cuts.update((u, x))
        elif min(v, y) <= 0 <= max(v, y):
            cuts.add(u-v*(x-u)/(y-v))
    # Full supporting circles can add harmless extra cuts for arcs.
    for center, radius in circles:
        u, v = uv(center)
        if abs(v) <= radius:
            offset = math.sqrt(max(0., radius**2-v**2))
            cuts.update((u-offset, u+offset))
    cuts = sorted(c for c in cuts if 0 <= c <= length)
    intervals = []
    for lo, hi in zip(cuts, cuts[1:]):
        mid = (lo+hi)/2
        if hi-lo <= EPS or any(a <= mid <= b for a, b in coincident):
            continue
        point = advance(origin, axis, mid)
        if math.dist(point, closest(point)) <= EPS:
            intervals.append([lo, hi])
    return intervals


def review(request, walls, support):
    mouths, _, toward = request.in_mate()
    results = []
    if not support["body_count"] or not math.isfinite(support["extreme_mm"]):
        raise ValueError("missing solid support evidence")
    for site, mouth, pieces in zip(request.mouths_mm, mouths, support["spans_mm"], strict=True):
        bore = _wall(site, request.outward, walls)
        distance = support["extreme_mm"] - dot(mouth, toward)
        gap = distance - request.trial_diameter_mm/2
        if not math.isfinite(distance) or distance <= 0:
            raise ValueError("requested axis is not outside the adjacent part's supporting plane")
        spans = []
        for lo, hi in sorted(pieces):
            if not 0 <= lo < hi <= request.projection_mm:
                raise ValueError("invalid face interval")
            if spans and lo <= spans[-1][1]+1e-9:
                spans[-1][1] = max(spans[-1][1], hi)
            else:
                spans.append([lo, hi])
        limits = None
        if request.distance_error_mm is not None and request.diameter_limits_mm:
            lower, upper = request.diameter_limits_mm
            limits = [distance-request.distance_error_mm-upper/2, distance+request.distance_error_mm-lower/2]
        state = ("no_projected_face" if not spans else "gap" if gap > EPS else
                 "crosses_support_plane" if gap < -EPS else "nominal_tangency")
        results.append(dict(mouth_mm=site, bore=bore, center_to_plane_mm=distance,
                            plane_gap_mm=gap, plane_gap_limits_mm=limits, status=state,
                            projected_spans_mm=spans, projected_length_mm=sum(b-a for a, b in spans),
                            mouth_projection_in_mate_mm=advance(mouth, toward, distance),
                            trial_minus_bore_mm=request.trial_diameter_mm-bore["diameter_mm"]))
    return dict(ok=True, basis=request.basis, trial_diameter_mm=request.trial_diameter_mm,
                projection_mm=request.projection_mm, mate_solid_count=support["body_count"],
                sites=results, purpose_confirmed=False, fit_verified=False, purchase_authorized=False,
                production_release=False, assembly_pose_verified=False)
