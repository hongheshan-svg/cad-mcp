"""Check sampled planar walls of one internal hex in part coordinates."""
import math

from pydantic import Field, TypeAdapter, model_validator

from .ir.common import Strict
from .slot_layout import Length, Position
from .socket_access import SocketAccess, plan_socket_access, rank_access

Vector = tuple[Position, Position, Position]


class SocketProbe(Strict):
    mouth_mm: Vector = Field(description="零件坐标中的内六角口面中心")
    inward: Vector = Field(description="从口面指向孔底的单位向量")
    depths_mm: list[Length] = Field(min_length=2, max_length=32, description="完整直壁内严格递增的抽样深度")
    radius_mm: Length = Field(description="搜索壁面的最大半径，须覆盖全部六面")

    @model_validator(mode="after")
    def check(self):
        if abs(math.hypot(*self.inward)-1) > 1e-9 or any(a >= b for a, b in zip(self.depths_mm, self.depths_mm[1:])):
            raise ValueError("expected a unit inward axis and increasing depths")
        return self

    def centers(self):
        return [[p + depth*n for p, n in zip(self.mouth_mm, self.inward)] for depth in self.depths_mm]


class Wall(Strict):
    normal: Vector
    hits_mm: list[Vector] = Field(min_length=2, max_length=32)


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b, strict=True))


_points = TypeAdapter(list[Vector])


def _check_boundaries(probe, normals, points, request, rows):
    """Look for a material point inside the straight hex tip's swept volume."""
    depth_limit = request.insertion_mm + request.depth_error_mm
    phase = math.radians(request.phase_error_deg)
    witnesses = []
    for point in points:
        delta = [a-b for a, b in zip(point, probe.mouth_mm)]
        depth = _dot(delta, probe.inward)
        if depth < -1e-7 or depth > depth_limit + 1e-7:
            continue
        radial = [q-depth*n for q, n in zip(delta, probe.inward)]
        radius = math.hypot(*radial)
        # Fold around the nearest flat normal. Rotation towards the nearest
        # vertex minimizes distance until that vertex is aligned with the point.
        nearest = max(normals, key=lambda n: _dot(radial, n))
        norm = math.hypot(*nearest)
        projection = _dot(radial, nearest) / norm
        perpendicular = math.dist(radial, [projection*v/norm for v in nearest])
        angle = min(math.pi/6, math.atan2(perpendicular, projection) + phase)
        witnesses.append((point, depth, radius*math.cos(angle), radius*math.sin(angle)))
    for driver, row in zip(request.drivers, rows, strict=True):
        half = driver.flats_max_mm/2
        # In this 30 degree sector the nearest point is on the flat or its
        # end vertex. Apply the radial error as a disk, not an enlarged hex.
        worst = None
        for point, depth, x, y in witnesses:
            gap = math.hypot(max(0., x-half), max(0., y-half/math.sqrt(3))) - request.centering_mm
            if gap <= 1e-7 and (worst is None or gap < worst["distance_margin_mm"]):
                worst = dict(point_mm=point, depth_mm=depth, distance_margin_mm=gap)
        if worst is not None:
            row["boundary_witness"] = worst
            for stage in ("preassembly", "installed"):
                row[stage]["failures"].append("socket_boundary")
                row[stage]["feasible"] = False
    return len(witnesses)


def check_socket(probe: SocketProbe, walls, access: SocketAccess | None = None, *, boundary_points=()):
    """Only shrink trial dimensions. Six sampled wall centers cannot certify a continuous passage."""
    centers = probe.centers()
    normals, radii, hits = [], [], []
    nearest_parallel = math.inf
    for raw in walls:
        wall = Wall.model_validate(raw)
        n = wall.normal
        if abs(math.hypot(*n)-1) > 1e-7:
            raise ValueError("invalid face normal")
        if len(wall.hits_mm) != len(centers):
            raise ValueError("incomplete wall samples")
        if abs(_dot(n, probe.inward)) > 1e-7:
            continue
        # A clipped inner wall must not disappear behind a wider, full-depth
        # set of planes when a recess changes width between samples.
        nearest_parallel = min(nearest_parallel, *(math.dist(c, q) for c, q in zip(centers, wall.hits_mm)))
        distances = []
        for center, hit in zip(centers, wall.hits_mm, strict=True):
            delta = [x-y for x, y in zip(center, hit)]
            radius = _dot(n, delta)
            if (not 0 < radius <= probe.radius_mm
                    or math.dist(delta, [radius*v for v in n]) > 1e-5):
                break
            distances.append(radius)
        else:
            if max(distances)-min(distances) > 1e-5:
                raise ValueError("inconsistent wall distance")
            normals.append(n)
            radii.append(min(distances))
            hits.append(wall.hits_mm)
    if len(normals) != 6:
        raise ValueError("expected six inward-facing planar walls at every sampled depth")
    for n in normals:
        dots = sorted(_dot(n, other) for other in normals)
        if any(abs(a-b) > 1e-6 for a, b in zip(dots, (-1., -.5, -.5, .5, .5, 1.))):
            raise ValueError("wall normals do not form a regular hexagon")
    if nearest_parallel < min(radii)-1e-5:
        raise ValueError("closer partial wall inside sampled hex")
    if max(radii)-min(radii) > 1e-5:
        raise ValueError("off-axis or unequal hex wall distances")
    # Round down to a micrometre fraction, never up to a nominal catalogue width.
    width = math.floor(2*min(radii)*1e7)/1e7
    if width <= 0:
        raise ValueError("unresolved hex width")
    report = dict(ok=True, geometry_only=True, production_release=False, continuous_wall_verified=False,
                  probe=probe.model_dump(mode="json"), sampled_flats_mm=width, wall_radii_mm=radii,
                  normals=normals, hits_mm=hits, status="review_only",
                  pending=["mouth_and_bottom", "between_samples", "manufacturing_limits", "torque_and_load"])
    if access is not None:
        limits = dict(socket_flats_min_mm=min(width, access.socket_flats_min_mm),
                      straight_start_mm=max(probe.depths_mm[0], access.straight_start_mm),
                      straight_end_mm=min(probe.depths_mm[-1], access.straight_end_mm))
        report["input_access"] = access.model_dump(mode="json")
        if limits["straight_start_mm"] >= limits["straight_end_mm"]:
            return dict(report, status="hold", reason="no_common_depth", access=None)
        request = SocketAccess.model_validate({**report["input_access"], **limits})
        trial = plan_socket_access(request)
        points = _points.validate_python(boundary_points)
        if points:
            rows = trial["candidates"]
            report["boundary_points_checked"] = _check_boundaries(probe, normals, points, request, rows)
            trial = rank_access(request, rows)
        report.update(status=trial["status"], access=trial)
    return report
