"""Declared cutting envelopes on a centred X-axis turned body, in millimetres."""
import hashlib
import math
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Source
from .tap_process import TapProcess

Size = Annotated[float, Field(strict=True, ge=.001, le=10000)]
Position = Annotated[float, Field(strict=True, ge=-10000, le=10000)]


class MillFlat(Strict):
    side: Literal["-Z", "+Z"]
    start_mm: Position
    end_mm: Position
    radius_mm: Size


class DrillBand(Strict):
    diameter_mm: Size
    length_mm: Size


class PortTap(Strict):
    basis: Source
    thread_depth_mm: Size
    major_max_mm: Size
    process: TapProcess


class Port(Strict):
    name: Source
    tap: PortTap | None = None
    side: Literal["-X", "+X", "-Z", "+Z"]
    x_mm: Position | None = None
    bands: list[DrillBand] = Field(min_length=1, max_length=12)
    point_deg: float = Field(strict=True, ge=30, le=180)


class DrillPair(Strict):
    first: Source
    second: Source
    intent: Literal["connect", "isolate"]
    minimum_web_mm: Size | None = None
    junction_diameter_mm: Size | None = None


class PortBody(Strict):
    basis: Source
    diameter_mm: Size
    length_mm: Size
    chamfer_mm: float = Field(strict=True, ge=0, le=10000)
    flats: list[MillFlat] = Field(default_factory=list, max_length=12)
    ports: list[Port] = Field(min_length=2, max_length=10)
    pairs: list[DrillPair] = Field(min_length=1, max_length=45)

    @model_validator(mode="after")
    def check_geometry(self):
        r, l, c = self.diameter_mm/2, self.length_mm/2, self.chamfer_mm
        if c >= min(r, l):
            raise ValueError("chamfers consume stock")
        for i, f in enumerate(self.flats):
            if not (-l+c < f.start_mm < f.end_mm < l-c and f.radius_mm < r):
                raise ValueError("invalid flat limits")
            if any(g.side == f.side and g.start_mm <= f.end_mm and g.end_mm >= f.start_mm
                   for g in self.flats[:i]):
                raise ValueError("overlapping flats")
        names = {p.name for p in self.ports}
        if len({n.strip().casefold() for n in names}) != len(self.ports):
            raise ValueError("duplicate port")
        if len({(p.side, p.x_mm) for p in self.ports}) != len(self.ports):
            raise ValueError("combine coaxial cuts from the same entry into bands")
        for p in self.ports:
            if p.tap and (len(p.bands) != 1 or p.tap.major_max_mm <= p.bands[0].diameter_mm):
                raise ValueError("tap needs a single pilot smaller than its major envelope")
            if p.side.endswith("X"):
                if p.x_mm is not None or p.bands[0].diameter_mm >= 2*(r-c):
                    raise ValueError("invalid axial entry")
            else:
                self.entry_radius(p)
        keys = set()
        for pair in self.pairs:
            key = frozenset((pair.first, pair.second))
            if len(key) != 2 or not key <= names or key in keys:
                raise ValueError("unknown or repeated pair")
            if (pair.intent == "isolate") != (pair.minimum_web_mm is not None):
                raise ValueError("only isolation requires a minimum web")
            if pair.junction_diameter_mm is not None:
                if pair.intent != "connect" or len({p.side[-1] for p in self.ports if p.name in key}) != 2:
                    raise ValueError("junction diameter requires a perpendicular connection")
            keys.add(key)
        if len(keys) != len(names)*(len(names)-1)//2:
            raise ValueError("declare every port pair")
        return self

    def spec_digest(self):
        # Preserve the digest of existing plain-hole specifications.
        empty = {i: {"tap"} for i, p in enumerate(self.ports) if p.tap is None}
        payload = self.model_dump_json(exclude={"ports": empty})
        return hashlib.sha256(payload.encode()).hexdigest()

    def entry_radius(self, port):
        x, radius = port.x_mm, port.bands[0].diameter_mm/2
        for f in self.flats:
            if (x is not None and port.side == f.side and f.start_mm < x-radius and x+radius < f.end_mm
                    and f.radius_mm**2+radius**2 < (self.diameter_mm/2)**2):
                return f.radius_mm
        raise ValueError("expected radial opening inside one flat")

    def port_profile(self, port):
        sign = 1 if port.side.startswith("-") else -1
        if port.side.endswith("X"):
            origin = [-sign*self.length_mm/2, 0, 0]
            direction = [sign, 0, 0]
        else:
            origin = [port.x_mm, 0, -sign*self.entry_radius(port)]
            direction = [0, 0, sign]
        stations, depth = [], 0.
        for band in port.bands:
            radius = band.diameter_mm/2
            stations.extend([(depth, radius), (depth+band.length_mm, radius)])
            depth += band.length_mm
        tip = 0 if port.point_deg == 180 else radius/math.tan(math.radians(port.point_deg/2))
        if tip:
            stations.append((depth+tip, 0.))
        end = [a+(depth+tip)*b for a, b in zip(origin, direction)]
        return origin, direction, stations, dict(entry_mm=origin, depth_mm=depth, tip_mm=tip, end_mm=end)


def junction_limit(req, pair):
    """Diameter of the largest ball at the axis crossing inside both straight cuts."""
    first, second = (next(p for p in req.ports if p.name == name)
                     for name in (pair.first, pair.second))
    axial, radial = (first, second) if first.side.endswith("X") else (second, first)
    if not axial.side.endswith("X") or not radial.side.endswith("Z"):
        raise ValueError("junction diameter requires perpendicular axes")
    center = (radial.x_mm, 0., 0.)
    radii = []
    for port in (axial, radial):
        origin, direction, _, info = req.port_profile(port)
        depth = sum((v-w)*n for v, w, n in zip(center, origin, direction, strict=True))
        radii.extend([depth, info["depth_mm"]-depth])
        start = 0.
        for band in port.bands:
            end = start+band.length_mm
            offset = max(0., start-depth, depth-end)
            radii.append(math.hypot(offset, band.diameter_mm/2))
            start = end
    return 2*max(0., min(radii))
