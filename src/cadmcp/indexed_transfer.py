"""Plan oriented transfers on a quarter-index table in a common world frame."""
from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, model_validator

from .drawing_delivery import Label
from .drawing_scope import spec_digest
from .ir import AssemblySpec
from .ir.assembly_resolve import apply, matmul, rotate_xyz, same_frame, translate
from .ir.common import Strict

Heading = Literal["+X", "+Y", "-X", "-Y"]
_Marker = Literal["+X", "+Y", "-X", "-Y", "+Z", "-Z"]
_HEADINGS = ("+X", "+Y", "-X", "-Y")


class _Input(Strict):
    model_config = ConfigDict(revalidate_instances="always")


class Feed(_Input):
    """Local direction marking the common functional end, and observed incoming direction."""
    component: Label
    marker: _Marker
    incoming: Heading | None
    basis: Label


class IndexStep(_Input):
    station: Label
    basis: Label
    index_deg: Annotated[int, Field(strict=True, ge=-270, le=270, multiple_of=90)]
    feeds: list[Feed] = Field(default_factory=list)
    saved: Heading | None = None
    required: Heading | None = None
    requirement_basis: Label | None = None
    checks: list[Label] = Field(min_length=1)


class IndexRoute(_Input):
    project: Label
    revision: Label
    configuration: Label
    basis: Label
    start_options: list[Heading] = Field(min_length=1, max_length=4)
    steps: list[IndexStep] = Field(min_length=1)

    @model_validator(mode="after")
    def check_route(self):
        if self.steps[0].index_deg or not self.steps[0].feeds:
            raise ValueError("start at the first feed with zero index")
        if len(set(self.start_options)) != len(self.start_options):
            raise ValueError("duplicate starting direction")
        stations, components = set(), set()
        for stage in self.steps:
            if stage.station in stations or len(set(stage.checks)) != len(stage.checks):
                raise ValueError("duplicate station or check")
            stations.add(stage.station)
            if (stage.required is None) != (stage.requirement_basis is None):
                raise ValueError("a required end direction must have its own evidence")
            for feed in stage.feeds:
                if feed.component in components:
                    raise ValueError("a carried component may be introduced only once")
                components.add(feed.component)
        return self


def _turn(before, after):
    turns = (_HEADINGS.index(after) - _HEADINGS.index(before)) % 4
    return -90 if turns == 3 else turns * 90


def plan_indexed_transfer(request: IndexRoute | dict) -> dict:
    """Propagate one shared end direction. A saved pose is an observation, never a mandate."""
    route = IndexRoute.model_validate(request)
    candidates = []
    for start in route.start_options:
        angle = _HEADINGS.index(start)
        steps, blocked, turns, unknown = [], [], [], []
        carried = {}
        previous = spec_digest(route.model_dump(mode="json", exclude={"steps", "start_options"}))
        for stage in route.steps:
            angle += stage.index_deg // 90
            heading = _HEADINGS[angle % 4]
            for feed in stage.feeds:
                carried[feed.component] = feed.marker
                if feed.incoming is None:
                    unknown.append(feed.component)
                elif delta := _turn(feed.incoming, heading):
                    turns.append(dict(station=stage.station, component=feed.component, turn_deg=delta))
            if stage.required and heading != stage.required:
                blocked.append(stage.station)
            # Downstream evidence is conditional on every preceding handoff.
            previous = spec_digest(dict(upstream=previous, step=stage.model_dump(mode="json"), start=start))
            steps.append(dict(station=stage.station, heading=heading, markers=carried.copy(),
                              turn_from_saved_deg=None if not stage.saved else _turn(stage.saved, heading),
                              checks=list(stage.checks), basis_sha256=previous))
        candidates.append(dict(start=start, steps=steps, feed_turns=turns, unknown_feeds=unknown,
                               conflicts=blocked, preserves_feeds=not turns and not unknown))
    return dict(status="hold", production_release=False, request_sha256=spec_digest(route.model_dump(mode="json")),
                candidates=candidates, no_turn_trials=[c["start"] for c in candidates
                                                       if c["preserves_feeds"] and not c["conflicts"]])


def trial_assembly(request: IndexRoute | dict, start: Heading, station: str, saved: AssemblySpec,
                   pivot_mm: tuple[float, float, float], *, name: str, part_no: str) -> AssemblySpec:
    """Rotate all carried components about the same vertical line. Never rotate the fixture."""
    report = plan_indexed_transfer(request)
    option, = [row for row in report["candidates"] if row["start"] == start]
    step, = [row for row in option["steps"] if row["station"] == station]
    turn = step["turn_from_saved_deg"]
    if turn is None or option["conflicts"]:
        raise ValueError("need a saved heading and a route compatible with the requirements")
    if len(pivot_mm) != 3 or not all(type(v) in (int, float) and math.isfinite(v) for v in pivot_mm):
        raise ValueError("expected a finite pivot")
    if saved.mounting_sites or saved.insert_sites or saved.parameter_links:
        raise ValueError("use an isolated static trial without linked sites")
    trial = AssemblySpec.model_validate(saved.model_dump())
    trial.name, trial.part_no = name, part_no
    if name.casefold() == saved.name.casefold() or part_no.casefold() == saved.part_no.casefold():
        raise ValueError("use a distinct study identity")
    members = step["markers"]
    if not members.keys() <= {c.id for c in trial.components}:
        raise ValueError("missing carried component")
    around = matmul(translate(*pivot_mm), matmul(rotate_xyz(0, 0, turn), translate(*(-x for x in pivot_mm))))
    for comp in trial.components:
        p = comp.place
        if (comp.array or not p or p.mode != "fixed" or p.align != "CS_Origin" or p.to != "ASM.CS_Origin"
                or not all(type(v) in (int, float) and math.isfinite(v) for v in (*p.rotate, *p.offset))):
            raise ValueError("trial requires explicit fixed numeric placements in the assembly frame")
        if comp.id not in members:
            continue
        marker = members[comp.id]
        unit = tuple((1 if marker[0] == "+" else -1) if marker[1] == a else 0 for a in "XYZ")
        original = matmul(translate(*p.offset), rotate_xyz(*p.rotate))
        moved = matmul(around, original)
        p.offset = apply(around, p.offset)
        x, y, z = p.rotate
        p.rotate = (x, y, (z+turn+180) % 360-180)
        direction = apply(rotate_xyz(*p.rotate), unit)
        goal = ((1, 0, 0), (0, 1, 0), (-1, 0, 0), (0, -1, 0))[_HEADINGS.index(step["heading"])]
        if (math.dist(direction, goal) > 1e-7
                or not same_frame(moved, matmul(translate(*p.offset), rotate_xyz(*p.rotate)), 1e-7)):
            raise ValueError(f"saved direction or placement mismatch for {comp.id}")
    trial.properties.update(ReviewStatus="HOLD，方向试装，禁止投产", RouteBasis=step["basis_sha256"])
    return AssemblySpec.model_validate(trial.model_dump())
