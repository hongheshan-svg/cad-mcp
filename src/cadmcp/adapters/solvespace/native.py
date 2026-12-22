"""Write constrained SolveSpace documents and read the solver's native entities."""
from __future__ import annotations

import math
from collections.abc import Iterator
from enum import IntEnum

from ...errors import CAPABILITY_UNSUPPORTED, CadError
from ...ir.resolve import ResolvedPart

HEADER = b"\xb1\xb2\xb3SolveSpaceREVa"
REFERENCE_XY = 0x00010000
REFERENCE_YZ = 0x00020000
REFERENCE_ZX = 0x00030000
SKETCH_PLANE = 0x80020000
EXTRUDE_VECTOR = 0x80030000
EXTRUDE_TOP_POINT = 0x80030001


class Group(IntEnum):
    REFERENCE = 5000
    SKETCH = 5001
    EXTRUDE = 5100


class Request(IntEnum):
    WORKPLANE = 100
    POINT = 101
    LINE = 200
    CIRCLE = 400


class Constraint(IntEnum):
    COINCIDENT = 20
    DISTANCE = 30
    PLANE_DISTANCE = 31
    MIDPOINT = 70
    HORIZONTAL = 80
    VERTICAL = 81
    DIAMETER = 90
    EQUAL_RADIUS = 130


def _record(name: str, fields: dict[str, object]) -> str:
    return "\n".join([*(f"{name}.{key}={value}" for key, value in fields.items()), f"Add{name}", ""])


def _handle(value: int) -> str:
    return f"{value:08x}"


def records(data: bytes) -> Iterator[tuple[str, dict[str, str]]]:
    """Iterate stored native records. Entity caches are excluded from the input compiler."""
    if data.split(b"\n", 1)[0].rstrip(b"\r") != HEADER:
        raise ValueError("Unrecognized SolveSpace document header")
    fields: dict[str, str] = {}
    for line in data.decode("latin-1").splitlines():
        if line.startswith("Add"):
            yield line[3:], fields
            fields = {}
        elif "=" in line:
            name, value = line.split("=", 1)
            _, _, key = name.partition(".")
            fields[key] = value


def _by_handle(items):
    return {int(item["h.v"], 16): item for item in items}


class NativePart:
    """The supported SolveSpace document family, with optional solved entity caches."""

    def __init__(self, data: bytes):
        self.data = data
        self.groups = []
        self.requests = []
        self.constraints = []
        entities = []
        kinds = {"Group": self.groups, "Request": self.requests, "Constraint": self.constraints, "Entity": entities}
        for kind, fields in records(data):
            if kind in kinds:
                kinds[kind].append(fields)
        self.entities = _by_handle(entities)
        if [int(g["type"]) for g in self.groups] != list(Group) or any(g.get("impFileRel") for g in self.groups):
            raise ValueError("Expected a standalone SolveSpace sketch with one extrusion")
        if any(int(r["type"]) not in Request._value2member_map_ or r.get("file") for r in self.requests):
            raise ValueError("Expected SolveSpace line, point and circle sketch entities")
        if any(int(c["type"]) not in Constraint._value2member_map_ for c in self.constraints):
            raise ValueError("The SolveSpace sketch contains a constraint outside the supported set")

    @property
    def dimensions(self) -> list[dict]:
        result = []
        for item in self.constraints:
            kind = int(item["type"])
            if kind not in (Constraint.DISTANCE, Constraint.PLANE_DISTANCE, Constraint.DIAMETER):
                continue
            label = item.get("comment", "")
            name = label.removeprefix("CADMCP:") if label.startswith("CADMCP:") else f"Constraint-{int(item['h.v'], 16)}"
            result.append({"name": name, "native_id": item["h.v"], "value": float(item.get("valA", 0)), "unit": "mm",
                           "kind": "signed" if kind == Constraint.PLANE_DISTANCE and int(item["group.v"], 16) == 2 else "length",
                           "driven": item.get("reference") == "1"})
        if len({d["name"] for d in result}) != len(result):
            raise ValueError("SolveSpace document has duplicate dimension names")
        return result

    def point(self, handle: int) -> tuple[float, float, float]:
        entity = self.entities[handle]
        return tuple(float(entity.get(f"actPoint.{axis}", 0)) for axis in "xyz")

    def _line(self, handle: int):
        entity = self.entities[handle]
        return [self.point(int(entity[f"point[{i}].v"], 16)) for i in (0, 1)]

    def _circle(self, handle: int) -> tuple[float, float, float]:
        entity = self.entities[handle]
        center = self.point(int(entity["point[0].v"], 16))
        distance = self.entities[int(entity["distance.v"], 16)]
        return center[0], center[1], float(distance["actDistance"])

    def verify_constraints(self):
        for item in self.constraints:
            if item.get("reference") == "1":
                continue
            value = float(item.get("valA", 0))
            kind = Constraint(int(item["type"]))

            def handle(key):
                return int(item[f"{key}.v"], 16)

            match kind:
                case Constraint.DISTANCE | Constraint.COINCIDENT:
                    actual = math.dist(self.point(handle("ptA")), self.point(handle("ptB")))
                case Constraint.PLANE_DISTANCE:
                    axis = {REFERENCE_XY: 2, REFERENCE_YZ: 0, REFERENCE_ZX: 1}[handle("entityA")]
                    actual = self.point(handle("ptA"))[axis]
                case Constraint.DIAMETER:
                    actual = 2 * self._circle(handle("entityA"))[2]
                case Constraint.EQUAL_RADIUS:
                    actual = self._circle(handle("entityA"))[2] - self._circle(handle("entityB"))[2]
                case Constraint.HORIZONTAL | Constraint.VERTICAL:
                    a, b = self._line(handle("entityA"))
                    axis = 1 if kind == Constraint.HORIZONTAL else 0
                    actual = a[axis] - b[axis]
                case Constraint.MIDPOINT:
                    a, b = self._line(handle("entityA"))
                    actual = math.dist([(u + v) / 2 for u, v in zip(a, b)], self.point(handle("ptA")))
            if not math.isclose(actual, value, rel_tol=1e-7, abs_tol=1e-6):
                raise ValueError(f"SolveSpace did not satisfy {item.get('comment') or item['h.v']}: {actual:g} vs {value:g}")

    def profile(self) -> dict:
        sketch = [r for r in self.requests if r.get("group.v") == "00000002" and r.get("construction") != "1"]
        lines = [self._line(int(r["h.v"], 16) << 16) for r in sketch if int(r["type"]) == Request.LINE]
        circles = [self._circle(int(r["h.v"], 16) << 16) for r in sketch if int(r["type"]) == Request.CIRCLE]
        if len(lines) == 4:
            xs, ys, _ = zip(*(point for line in lines for point in line))
            bounds = min(xs), max(xs), min(ys), max(ys)
            width, height = bounds[1] - bounds[0], bounds[3] - bounds[2]
            corners = {(round(x, 6), round(y, 6)) for x in bounds[:2] for y in bounds[2:]}
            if {(round(x, 6), round(y, 6)) for x, y in zip(xs, ys)} != corners:
                raise ValueError("The solved outline is not an axis-aligned rectangle")
            area = width * height
            outer = None
        elif not lines and circles:
            outer = circles.pop(0)
            x, y, radius = outer
            bounds = x - radius, x + radius, y - radius, y + radius
            area = math.pi * radius ** 2
        else:
            raise ValueError("Expected a rectangular or circular native profile")

        for i, (x, y, radius) in enumerate(circles):
            gap = min(x - bounds[0], bounds[1] - x, y - bounds[2], bounds[3] - y)
            if outer:
                gap = outer[2] - math.dist(outer[:2], (x, y))
            if not 0 < radius < gap - 1e-7:
                raise ValueError(f"Hole centered at ({x:g}, {y:g}) crosses the plate edge")
            if any(math.dist((x, y), h[:2]) <= radius + h[2] + 1e-7 for h in circles[:i]):
                raise ValueError(f"Hole centered at ({x:g}, {y:g}) intersects another hole")
        thickness = self.point(EXTRUDE_TOP_POINT)[2]
        if thickness <= 0:
            raise ValueError("The SolveSpace extrusion thickness must be positive")
        return {"bounds": (*bounds, 0.0, thickness), "thickness": thickness, "outer_circle": outer, "holes": circles,
                "volume_mm3": (area - math.pi * sum(r ** 2 for _, _, r in circles)) * thickness}

    def edit_dimensions(self, edits: dict[str, float]) -> bytes:
        by_name = {item["name"]: item for item in self.dimensions if not item["driven"]}
        replacements = {by_name[k]["native_id"]: value for k, value in edits.items()}
        output = []
        constraint_id = None
        for line in self.data.splitlines(keepends=True):
            if line.startswith(b"Constraint.h.v="):
                constraint_id = line.partition(b"=")[2].strip().decode("ascii")
            if line.startswith(b"Constraint.valA=") and constraint_id in replacements:
                continue
            if line.rstrip() == b"AddConstraint" and constraint_id in replacements:
                output.append(f"Constraint.valA={replacements[constraint_id]:.16f}\n".encode("ascii"))
            output.append(line)
        return b"".join(output)


class _Sketch:
    def __init__(self):
        self.requests = [_record("Request", {"h.v": _handle(i), "type": Request.WORKPLANE,
                                                "group.v": _handle(1)}) for i in range(1, 4)]
        self.params: list[str] = []
        self.constraints: list[str] = []

    def parameter(self, handle: int, value: float) -> None:
        self.params.append(_record("Param", {"h.v.": _handle(handle), "val": f"{value:.16f}"}))

    def request(self, kind: Request, points, *, construction: bool = False, radius: float | None = None) -> int:
        index = len(self.requests) + 1
        handle = index << 16
        self.requests.append(_record("Request", {"h.v": _handle(index), "type": kind, "group.v": _handle(2),
                                                 "workplane.v": _handle(SKETCH_PLANE), "construction": int(construction)}))
        for i, (x, y) in enumerate(points):
            self.parameter(handle + 16 + 3 * i, x)
            self.parameter(handle + 17 + 3 * i, y)
        if radius is not None:
            self.parameter(handle + 64, radius)
        return handle

    def constraint(self, kind: Constraint, handles: dict[str, int], value: float = 0, *,
                   group: int = 2, offset=(0, 0, 0), label: str = "") -> None:
        fields = {"h.v": _handle(len(self.constraints) + 1), "type": kind, "group.v": _handle(group),
                  "workplane.v": _handle(SKETCH_PLANE if group == 2 else 0), "valA": f"{value:.16f}"}
        fields.update({f"{key}.v": _handle(handle) for key, handle in handles.items()})
        fields.update({f"disp.offset.{axis}": f"{component:.16f}" for axis, component in zip("xyz", offset)})
        if label:
            fields["comment"] = f"CADMCP:{label}"
        self.constraints.append(_record("Constraint", fields))

    def locate(self, handle: int, point: tuple[float, float], label: str) -> None:
        x, y = point
        self.constraint(Constraint.PLANE_DISTANCE, {"ptA": handle, "entityA": REFERENCE_YZ}, x,
                        offset=(0, -6, 0), label=f"{label}.X")
        self.constraint(Constraint.PLANE_DISTANCE, {"ptA": handle, "entityA": REFERENCE_ZX}, y,
                        offset=(6, 0, 0), label=f"{label}.Y")

    def rectangle(self, bounds: tuple[float, float, float, float]) -> int:
        x0, x1, y0, y1 = bounds
        points = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        lines = [self.request(Request.LINE, (a, b)) for a, b in zip(points, points[1:] + points[:1])]
        for i, line in enumerate(lines):
            self.constraint(Constraint.COINCIDENT, {"ptA": line + 2, "ptB": lines[(i + 1) % 4] + 1})
            self.constraint(Constraint.HORIZONTAL if i % 2 == 0 else Constraint.VERTICAL, {"entityA": line})
        self.constraint(Constraint.DISTANCE, {"ptA": lines[0] + 1, "ptB": lines[0] + 2}, x1 - x0,
                        offset=(0, -9, 0), label="Width")
        self.constraint(Constraint.DISTANCE, {"ptA": lines[1] + 1, "ptB": lines[1] + 2}, y1 - y0,
                        offset=(9, 0, 0), label="Height")
        diagonal = self.request(Request.LINE, (points[0], points[2]), construction=True)
        self.constraint(Constraint.COINCIDENT, {"ptA": diagonal + 1, "ptB": lines[0] + 1})
        self.constraint(Constraint.COINCIDENT, {"ptA": diagonal + 2, "ptB": lines[2] + 1})
        center = ((x0 + x1) / 2, (y0 + y1) / 2)
        datum = self.request(Request.POINT, (center,), construction=True) if center != (0, 0) else REFERENCE_XY + 1
        if datum != REFERENCE_XY + 1:
            self.locate(datum, center, "ProfileCenter")
        self.constraint(Constraint.MIDPOINT, {"ptA": datum, "entityA": diagonal})
        return lines[0] + 1

    def circle(self, center, diameter: float, label: str, *, diameter_label: str | None = None,
               equal_to: int | None = None) -> int:
        circle = self.request(Request.CIRCLE, (center,), radius=diameter / 2)
        self.locate(circle + 1, center, label)
        if equal_to is None:
            self.constraint(Constraint.DIAMETER, {"entityA": circle}, diameter, offset=(diameter, diameter, 0),
                            label=diameter_label or f"{label}.Diameter")
        else:
            self.constraint(Constraint.EQUAL_RADIUS, {"entityA": equal_to, "entityB": circle})
        return circle

    def extrude(self, anchor: int, thickness: float) -> bytes:
        self.parameter(EXTRUDE_VECTOR + 2, thickness / 2)
        self.constraint(Constraint.PLANE_DISTANCE, {"ptA": EXTRUDE_TOP_POINT, "entityA": REFERENCE_XY},
                        thickness, group=3, offset=(8, 8, 0), label="Thickness")
        groups = [
            _record("Group", {"h.v": "00000001", "type": Group.REFERENCE, "name": "#references", "visible": 0}),
            _record("Group", {"h.v": "00000002", "type": Group.SKETCH, "order": 1, "name": "Plate profile",
                              "activeWorkplane.v": _handle(SKETCH_PLANE), "subtype": 6000, "predef.q.w": 1,
                              "predef.origin.v": _handle(REFERENCE_XY + 1), "visible": 0, "scale": 1}),
            _record("Group", {"h.v": "00000003", "type": Group.EXTRUDE, "order": 2, "name": "Plate thickness",
                              "opA.v": "00000002", "subtype": 7000, "color": "00b0b0b0",
                              "predef.entityB.v": _handle(SKETCH_PLANE), "visible": 1, "scale": 1,
                              "remap": f"{{\n    1 {_handle(anchor)} 1001\n}}"}),
        ]
        return HEADER + b"\n\n" + "\n".join([*groups, *self.params, *self.requests, *self.constraints]).encode("ascii")


def compile_part(part: ResolvedPart) -> bytes:
    profile = part.profile
    if (part.base_type != "extrude" or profile is None or not part.thickness or profile.shape not in {"rect", "circle"}
            or profile.data.get("corner_radius") or part.bosses or part.pockets or part.finishes or part.casting or part.gear):
        raise CadError(CAPABILITY_UNSUPPORTED, "SolveSpace supports flat rectangular or circular extrusions")
    if any(h.face not in {"top", "bottom"} or h.type not in {"simple", "clearance"} or not h.through
           or h.at is not None or h.slot or h.cbore or h.csink for h in part.holes):
        raise CadError(CAPABILITY_UNSUPPORTED, "SolveSpace supports round through holes normal to the plate")
    if any(not ref.auto for ref in part.references.values()):
        raise CadError(CAPABILITY_UNSUPPORTED, "SolveSpace supports the built-in datum planes and origin")

    sketch = _Sketch()
    if profile.shape == "rect":
        anchor = sketch.rectangle(profile.bbox2d)
    else:
        anchor = sketch.circle(profile.data["center"], profile.data["diameter"], "ProfileCenter",
                               diameter_label="Diameter") + 1
    for index, hole in enumerate(part.holes, 1):
        first = None
        for number, instance in enumerate(hole.instances, 1):
            # Bottom views store a mirrored V coordinate. The native sketch is in global XY.
            circle = sketch.circle(instance.xyz[:2], hole.drill, f"Hole{index}.{number}",
                                   diameter_label=f"Hole{index}.Diameter", equal_to=first)
            first = first or circle
    return sketch.extrude(anchor, part.thickness)
