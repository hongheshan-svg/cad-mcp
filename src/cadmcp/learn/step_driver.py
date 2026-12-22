"""Sweep stepped driver envelopes outwards from flat STEP gauge heads."""
import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .pin_access import _placed_scene, _sweep_band
from .step_scene import AccessSection, EPS, Number, Occurrence
from .step_pair import _bounds, _common


class Driver(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"\S", max_length=128)
    sections: list[AccessSection] = Field(min_length=1, max_length=8)
    radial_growth_mm: Number = Field(ge=0, le=1e4)


class DriverAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["driver_access"]
    parts: list[Occurrence] = Field(min_length=2, max_length=256)
    heads: list[str] = Field(min_length=1, max_length=64)
    drivers: list[Driver] = Field(min_length=1, max_length=16)
    gauges: dict[str, Annotated[list[AccessSection], Field(min_length=1, max_length=8)]] | None = None
    outside_mm: Number = Field(gt=EPS, le=1e5)
    basis: str = Field(pattern=r"\S", max_length=1024)

    @model_validator(mode="after")
    def references(self):
        ids = {p.id for p in self.parts}
        if (len(ids) != len(self.parts) or len(set(self.heads)) != len(self.heads)
                or not set(self.heads) <= ids or len({d.name for d in self.drivers}) != len(self.drivers)):
            raise ValueError("expected unique part, driver and referenced head IDs")
        if self.gauges is not None and set(self.gauges) != set(self.heads):
            raise ValueError("gauge sections required for exactly the named heads")
        bands = len(self.heads)*sum(len(d.sections) for d in self.drivers)
        if len(ids)*(bands + 3*sum(map(len, (self.gauges or {}).values()))) > 65536:
            raise ValueError("split oversized driver study")
        return self


def _gauge_path(component, sections, shapes, bounds, origin, direction, travel):
    """Prove the full stepped solid before using rotationally invariant sweeps."""
    from .step_access import _cylinder
    from .step_pair import _volume

    source, _ = shapes.sources[component]
    shape = shapes.loader[source]
    depth, volume = 0., 0.
    for section in sections:
        end = depth + section.length_mm
        radius = section.diameter_mm/2
        probe = _cylinder((0, 0, 0), (0, 0, 1), radius, depth, end)
        expected = math.pi*radius**2*section.length_mm
        if expected <= 1e-6 or not math.isclose(_common(probe, shape), expected, rel_tol=1e-8):
            raise ValueError(f"{component} differs from declared gauge sections")
        volume += expected
        depth = end
    if not math.isclose(volume, _volume(shape), rel_tol=1e-9):
        raise ValueError(f"{component} has unmodeled material")

    # The innermost tip must exit too. A tool-only stroke stops at the head.
    stroke = travel + depth
    bands = []
    start = 0.
    for section in sections:
        start += section.length_mm
        point = tuple(x-start*n for x, n in zip(origin, direction))
        band = _sweep_band(component, section, shapes, bounds, point, direction, 0., stroke)
        # Diagnostic subpaths never erase initial contact. Re-sweep past the
        # starting face, then beyond the section's entire original axial span.
        probes = []
        if band["status"] == "contact":
            for lift in (.01, section.length_mm+.01):
                if lift >= stroke:
                    break
                shifted = tuple(x+lift*n for x, n in zip(point, direction))
                remaining = _sweep_band(component, section, shapes, bounds, shifted, direction, 0., stroke-lift)
                probes.append(dict(lift_mm=lift, **remaining))
                if remaining["status"] == "clear":
                    break
                if remaining["status"] != "contact":
                    break
        bands.append(dict(name=section.name, depth_mm=start, subpaths=probes, **band))
    states = {check["status"] for band in bands for check in (band, *band["subpaths"])}
    status = next(s for s in ("unresolved", "blocked", "contact", "clear") if s in states)
    return dict(component=component, travel_mm=stroke, status=status, sections=bands)


def check_driver_access(root, scene, allowed):
    from .step_access import _cylinder

    shapes, bounds = _placed_scene(root, scene, allowed)
    results = []
    withdrawals = []
    checked = set()
    for component in scene.heads:
        source, pose = shapes.sources[component]
        if source not in checked:
            # Exclude only the target, whose entire solid must be behind the tool plane.
            # The central witness is for flat trial heads, not socket engagement.
            shape = shapes.loader[source]
            low, high = _bounds(shape)
            radius = min(.5, high[0], high[1], -low[0], -low[1])
            if abs(low[2]) > 1e-7 or radius < .05 or high[2] < .05:
                raise ValueError("expected a flat gauge head at local Z=0")
            witness = _cylinder((0, 0, 0), (0, 0, 1), radius, 0, .05)
            if not math.isclose(_common(witness, shape), math.pi*radius**2*.05, rel_tol=1e-6):
                raise ValueError("missing central gauge face")
            checked.add(source)
        origin = tuple(row[3] for row in pose)
        direction = tuple(-row[2] for row in pose)
        travel = scene.outside_mm + max(0., max(
            math.fsum((box[int(n > 0)][i]-origin[i])*n for i, n in enumerate(direction))
            for box in bounds.values()))
        if scene.gauges:
            path = _gauge_path(component, scene.gauges[component], shapes, bounds, origin, direction, travel)
            withdrawals.append(path)
            travel = path["travel_mm"]
        for driver in scene.drivers:
            start = 0.
            bands = []
            for section in driver.sections:
                point = tuple(x+start*n for x, n in zip(origin, direction))
                band = _sweep_band(component, section, shapes, bounds, point, direction,
                                   driver.radial_growth_mm, travel)
                bands.append(dict(name=section.name, start_mm=start, **band))
                start += section.length_mm
            results.append(dict(component=component, origin_mm=origin, driver=driver.name, sections=bands,
                                clear=all(s["status"] == "clear" for s in bands)))
    passing = [d.name for d in scene.drivers if all(r["clear"] for r in results if r["driver"] == d.name)]
    gauge_clear = all(p["status"] == "clear" for p in withdrawals)
    screened = gauge_clear and all(r["clear"] for r in results)
    return dict(kind=scene.kind, basis=scene.basis, results=results, clear_for_all_heads=passing,
                withdrawals=withdrawals, joint_clear_drivers=passing if withdrawals and gauge_clear else [],
                status="screened" if screened else "review",
                engagement_verified=False, removal_sequence_verified=False, production_release=False)
