"""Screen loaded, fixed-orientation translations after the contact trial is verified."""
from fractions import Fraction
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir.common import Strict
from .jaw_motion import RouteMechanism, check_groups, mount_bodies, prepare_groups
from .jaw_pickup import Coordinate, Length, Pose
from .learn.translation import check_translation
from .selection_order import screening_only
from .stepped_joint import _rigid_matrix

Offset = tuple[Coordinate, Coordinate, Coordinate]
ORIGIN = (0., 0., 0.)


class FixedObstacle(Strict):
    source: RouteExport
    bodies: int = Field(default=1, strict=True, ge=1, le=8)
    drive_from_obstacle_mm: Pose
    basis: Label = Field(description="固定件位姿来源及保持静止的依据，试摆须注明假设")

    @model_validator(mode="after")
    def rigid(self):
        _rigid_matrix(self.drive_from_obstacle_mm)
        return self


class LiftGrid(Strict):
    axis: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
    increment_mm: Length
    steps: int = Field(strict=True, ge=1, le=12, description="逐档先抬再移再落，最高抬升为档数乘步长")


class JawRoute(Strict):
    basis: Label = Field(description="固定姿态、动作、净距和综合误差依据。试算条件需明示")
    obstacles: dict[Label, FixedObstacle] = Field(min_length=1, max_length=12)
    offsets_mm: list[Offset] = Field(min_length=1, max_length=12,
        description="以取料气爪坐标系给出各拐点及终点的累计平移量，省略起点零向量")
    clearance_mm: Length
    error_mm: Length = Field(description="相对位姿、产品、路径跟随和模型误差导致的净距损失上界")
    lift: LiftGrid | None = None
    mechanism: RouteMechanism | None = None
    checks_per_path: int = Field(default=256, strict=True, ge=1, le=512)

    @model_validator(mode="after")
    def path(self):
        if any(math.dist(a, b) < .001 for a, b in zip([ORIGIN, *self.offsets_mm], self.offsets_mm)):
            raise ValueError("zero or sub-micron translation")
        if self.mechanism:
            used = {k for p in self.offsets_mm for k, v in zip("XYZ", p) if v}
            if self.lift:
                used.add(self.lift.axis[1])
            if not used <= self.mechanism.axes.keys():
                raise ValueError("missing mechanism axis for path or lift")
            if self.mechanism.members.keys() & self.obstacles.keys():
                raise ValueError("same occurrence cannot be moving and fixed")
        if self.lift:
            axis = "XYZ".index(self.lift.axis[1])
            if any(p[axis] for p in self.offsets_mm):
                raise ValueError("automatic lift must be transverse to the path")
        return self


def _paths(route):
    yield 0., [ORIGIN, *route.offsets_mm]
    if lift := route.lift:
        axis = "XYZ".index(lift.axis[1])
        sign = 1 if lift.axis[0] == "+" else -1
        for i in range(1, lift.steps+1):
            distance = float(i*Fraction(str(lift.increment_mm)))
            raised = []
            for p in [ORIGIN, *route.offsets_mm]:
                row = list(p)
                row[axis] = sign*distance
                raised.append(tuple(row))
            yield distance, [ORIGIN, *raised, route.offsets_mm[-1]]


@screening_only
def review_route(route, moving, obstacles, assembly_sha256, *, members=None, diagnose_transfer=False):
    if not obstacles or set(route.obstacles) != set(obstacles):
        raise ValueError("require every fixed obstacle in the declared scene")
    fixed = {}
    for key, item in route.obstacles.items():
        for label, part in mount_bodies(key, obstacles[key], item.bodies, item.drive_from_obstacle_mm):
            if label in fixed:
                raise ValueError("ambiguous fixed body name")
            fixed[label] = part
    required = route.clearance_mm + route.error_mm
    paths = []
    extra = {}
    mechanism = route.mechanism
    if mechanism:
        groups, overlaps = prepare_groups(mechanism, moving, fixed, members)
        extra = dict(rigid_overlaps=overlaps, moving_groups={k: list(v) for k, v in groups.items() if k})
    def evaluate(points, budget):
        if mechanism:
            return check_groups(mechanism, groups, overlaps, points, required, budget)
        return check_translation(moving, fixed, points, required, budget)

    for height, points in _paths(route):
        result = evaluate(points, route.checks_per_path)
        if diagnose_transfer and height and result["status"] != "clear":
            # Seated workpieces may touch a fixture at the endpoints. Diagnose
            # the raised traverse without allowing it to clear either approach.
            middle = evaluate(points[1:-1], route.checks_per_path-result["distance_checks"])
            result["traverse_only"] = middle
            result["total_distance_checks"] = result["distance_checks"]+middle["distance_checks"]
        paths.append(dict(result, lift_mm=height))
    return dict(scope="registered_solids_fixed_orientation_translation_only",
                assembly_sha256=assembly_sha256, source=route.model_dump(mode="json"),
                moving=list(moving), required_gap_mm=required, paths=paths,
                clear_indices=[i for i, path in enumerate(paths) if path["status"] == "clear"],
                motion_authorized=False, **extra)
