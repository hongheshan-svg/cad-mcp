"""Generate a rigid, equally spaced station group in assembly coordinates."""
import math
from pathlib import PureWindowsPath

from pydantic import Field, model_validator

from .ir.assembly import AssemblySpec, ComponentSpec, Placement
from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, same_frame, translate
from .ir.common import Strict
from .joint_loads import Row, Vector, _unit_vector, _cross, _sub
from .joint_preload import Source
from .stepped_joint import _rigid_matrix, _unit


class LayoutMember(Strict):
    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
    source: Source
    assembly_from_part_mm: tuple[Row, Row, Row, Row]

    @model_validator(mode="after")
    def valid(self):
        _rigid_matrix(self.assembly_from_part_mm)
        kind, _, ref = self.source.partition(":")
        if kind not in {"part", "asm", "lib", "file"} or not ref.strip():
            raise ValueError("expected a named assembly source")
        if kind == "file" and (PureWindowsPath(ref).anchor or ".." in PureWindowsPath(ref).parts or ":" in ref):
            raise ValueError("file source must stay in the change workspace")
        return self


class RotaryLayout(Strict):
    basis: Source
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,47}$")
    part_no: Source
    title: Source
    origin_mm: Vector
    axis: Vector
    direction: int = Field(strict=True, ge=-1, le=1)
    stations: int = Field(strict=True, ge=2, le=2000)
    first_station: list[LayoutMember] = Field(min_length=1, max_length=1000)
    once: list[LayoutMember] = Field(default_factory=list, max_length=2000)

    @model_validator(mode="after")
    def valid(self):
        _unit(self.axis)
        if not self.direction or len(self.once) + len(self.first_station)*self.stations > 2000:
            raise ValueError("expected signed travel and at most 2000 components")
        if not any(math.hypot(*_cross(self.axis, _sub([r[3] for r in m.assembly_from_part_mm[:3]], self.origin_mm))) > 1e-6
                   for m in self.first_station):
            raise ValueError("need an off-axis station marker")
        return self


def _index_transform(axis, origin, angle):
    x, y, z = axis
    c, s = math.cos(angle), math.sin(angle)
    t = 1 - c
    rotation = [[c+x*x*t, x*y*t-z*s, x*z*t+y*s, 0.],
                [y*x*t+z*s, c+y*y*t, y*z*t-x*s, 0.],
                [z*x*t-y*s, z*y*t+x*s, c+z*z*t, 0.],
                [0., 0., 0., 1.]]
    return matmul(translate(*origin), matmul(rotation, translate(*(-v for v in origin))))


def plan_rotary_layout(req: RotaryLayout) -> dict:
    axis = _unit_vector(req.axis)
    components, ids, stations = [], set(), []

    def add(member, name, matrix):
        if name.casefold() in ids or name.casefold() == "asm":
            raise ValueError("duplicate or reserved instance id: " + name)
        ids.add(name.casefold())
        offset = [round(r[3], 9) for r in matrix[:3]]
        angles = euler_xyz(matrix)
        if not same_frame(matrix, matmul(translate(*offset), rotate_xyz(*angles)), tol=1e-7):
            raise ValueError("placement lost precision: " + name)
        place = Placement(mode="offset_csys", offset=offset, rotate=angles)
        components.append(ComponentSpec(id=name, source=member.source, place=place))

    for member in req.once:
        add(member, member.id, member.assembly_from_part_mm)
    for index in range(req.stations):
        angle = req.direction * math.tau * index / req.stations
        transform = _index_transform(axis, req.origin_mm, angle)
        names = []
        for member in req.first_station:
            name = f"{member.id}_{index+1}"
            add(member, name, matmul(transform, member.assembly_from_part_mm))
            names.append(name)
        stations.append(dict(angle_rad=angle, instances=names))
    assembly = AssemblySpec(name=req.name, part_no=req.part_no, title=req.title, components=components,
                            properties={"Designer": "AI", "ReviewStatus": "布局复核，禁止投产"})
    return dict(status="review_only", production_release=False, basis=req.basis,
                assembly=assembly.model_dump(mode="json", exclude_none=True), stations=stations,
                pending=["source_configuration", "native_poses", "mounting", "interference", "motion_clearance"])
