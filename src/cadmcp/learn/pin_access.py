"""Continuous axial withdrawal of verified flat-ended cylindrical STEP pins."""
import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .step_scene import EPS, Number, Occurrence, _enclosing_box, _near, _Placed, _StepSources
from .step_pair import _common, _mounted, _volume


class PinEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    component: str = Field(min_length=1)
    diameter_mm: Number = Field(gt=0, le=1e5)
    length_mm: Number = Field(gt=0, le=1e5)


class PinAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["pin_access"]
    parts: list[Occurrence] = Field(min_length=2, max_length=256)
    pins: list[PinEnvelope] = Field(min_length=1, max_length=64)
    outside_mm: Number = Field(gt=EPS, le=1e5)
    radial_growth_mm: Number = Field(default=0., ge=0, le=1e4)

    @model_validator(mode="after")
    def references(self):
        ids = {p.id for p in self.parts}
        pins = {p.component for p in self.pins}
        if len(ids) != len(self.parts) or len(pins) != len(self.pins) or not pins <= ids:
            raise ValueError("expected unique pin and part IDs with known references")
        if len(ids)*len(pins) > 4096:
            raise ValueError("split oversized pin access study")
        return self


def _route(scene, pin, shapes, bounds, origin, direction, growth):
    # Start at the trailing end. The pin has exited when this end is past
    # every component, including its own initial position.
    def extent(box):
        return math.fsum((box[int(n > 0)][i]-origin[i])*n for i, n in enumerate(direction))

    stroke = max(extent(box) for box in bounds.values()) + scene.outside_mm
    return _sweep_band(pin.component, pin, shapes, bounds, origin, direction, growth, stroke)


def _sweep_band(component, section, shapes, bounds, origin, direction, growth, stroke):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from .step_access import _check, _cylinder
    from .step_axial_stock import _local_frame

    axis = gp_Ax2(gp_Pnt(*origin), gp_Dir(*direction))
    frame = _local_frame(axis)
    swept = _cylinder(origin, direction, section.diameter_mm/2+growth, 0., section.length_mm+stroke)
    # A seam coincident with a face boundary can cause a missed Boolean intersection.
    x, y = axis.XDirection().Coord(), axis.YDirection().Coord()
    alternate = gp_Ax2(axis.Location(), axis.Direction(), gp_Dir(*(a+b for a, b in zip(x, y))))
    rotated = BRepPrimAPI_MakeCylinder(alternate, section.diameter_mm/2+growth, section.length_mm+stroke).Shape()
    envelope = _enclosing_box(swept)
    hits = []
    for key, box in bounds.items():
        if key == component or not _near(envelope, box):
            continue
        trials = [_check(tool, shapes[key], tool, frame, 0., section.length_mm, stroke)
                  for tool in (swept, rotated)]
        priority = {"blocked": 0, "unresolved": 1, "contact": 2, "clear": 3}
        hit = min(trials, key=lambda h: (priority[h["status"]], h.get("first_contact_mm", math.inf))
                  if h else (3, math.inf))
        if hit:
            statuses = [t["status"] if t else "clear" for t in trials]
            hits.append(dict(component=key, seam_checks=statuses, **hit))
    hits.sort(key=lambda h: h.get("first_contact_mm", math.inf))
    blocked = [h["component"] for h in hits if h["status"] == "blocked"]
    uncertain = any(h["status"] == "unresolved" or h.get("timing") == "unresolved" for h in hits)
    status = "unresolved" if uncertain else "blocked" if blocked else "contact" if hits else "clear"
    return dict(direction=direction, travel_mm=stroke, radial_growth_mm=growth, status=status,
                blockers=blocked, hits=hits)


def _placed_scene(root, scene, allowed):
    cache = _StepSources()
    shapes = _Placed(cache)
    bounds = {}
    for part in scene.parts:
        path = (root/part.file).resolve()
        if path.parent != root.resolve() or path not in allowed:
            raise ValueError("STEP path changed after authorization")
        key = path, part.sha256
        shapes.sources[part.id] = key, part.pose
        bounds[part.id] = _enclosing_box(_mounted(cache[key], part.pose, copy=False))
    return shapes, bounds


def check_pin_access(root, scene, allowed):
    from .step_access import _cylinder

    shapes, bounds = _placed_scene(root, scene, allowed)
    results = []
    for pin in scene.pins:
        _, pose = shapes.sources[pin.component]
        tail = tuple(row[3] for row in pose)
        axis = tuple(row[2] for row in pose)
        tip = tuple(t+n*pin.length_mm for t, n in zip(tail, axis))
        cylinder = _cylinder(tail, axis, pin.diameter_mm/2, 0., pin.length_mm)
        actual = shapes[pin.component]
        volume = math.pi*(pin.diameter_mm/2)**2*pin.length_mm
        if volume <= 1e-6 or not all(math.isclose(v, volume, rel_tol=1e-9, abs_tol=1e-9)
                                    for v in (_volume(actual), _common(cylinder, actual))):
            raise ValueError(f"{pin.component} differs from the declared local +Z cylinder")
        paths = {}
        for name, origin, direction in (("tip_first", tail, axis),
                                        ("tail_first", tip, tuple(-n for n in axis))):
            paths[name] = _route(scene, pin, shapes, bounds, origin, direction, 0.)
            if scene.radial_growth_mm:
                paths[name]["expanded"] = _route(scene, pin, shapes, bounds, origin, direction, scene.radial_growth_mm)
        results.append(dict(component=pin.component, tail_mm=tail, tip_mm=tip, **paths))
    clear = all(any(row[k].get("expanded", row[k])["status"] == "clear" and row[k]["status"] == "clear"
                    for k in ("tip_first", "tail_first")) for row in results)
    return dict(kind="pin_access", status="screened" if clear else "review", pins=results,
                production_release=False, removal_sequence_verified=False)
