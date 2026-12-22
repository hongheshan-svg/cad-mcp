"""Enumerate mutually exclusive workpiece states at fixed rotary stations."""
import math
from itertools import product

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_loads import CarriedPart, _cross, _sub, _unit_vector
from .joint_preload import Source
from .rotary_comparison import RotaryComparison, compare_rotary_groups
from .rotary_drive import RotaryDrive


class PayloadStation(Strict):
    station: Source
    parts: list[CarriedPart] = Field(min_length=1, max_length=128)
    exclusive_groups: list[list[Source]] = Field(default_factory=list, max_length=128,
                                                description="同一组中每个状态最多出现一个替代件")
    states: dict[Source, list[Source]] = Field(min_length=1, max_length=64,
                                              description="每个状态列出同时存在的工件实例名，空列表表示空载")

    @model_validator(mode="after")
    def complete(self):
        names = {p.instance for p in self.parts}
        if {name for group in self.states.values() for name in group} != names:
            raise ValueError("unknown or unused payload instance")
        if any(len(set(g)) != len(g) for g in self.states.values()):
            raise ValueError("duplicate instance in one station state")
        if len({frozenset(g) for g in self.states.values()}) != len(self.states):
            raise ValueError("duplicate load state")
        for group in self.exclusive_groups:
            variants = set(group)
            if len(group) < 2 or len(variants) != len(group) or not variants <= names:
                raise ValueError("invalid alternative group")
            if any(len(variants.intersection(g)) > 1 for g in self.states.values()):
                raise ValueError("mutually exclusive payloads present together")
        return self


class PayloadStudy(Strict):
    comparison: RotaryComparison
    stations: list[PayloadStation] = Field(min_length=1, max_length=128)
    basis: Source

    @model_validator(mode="after")
    def bounded(self):
        if len({s.station.strip().casefold() for s in self.stations}) != len(self.stations):
            raise ValueError("duplicate station")
        count = math.prod(len(s.states) for s in self.stations)
        if count > 512:
            raise ValueError("use at most 512 combinations")
        parts = [p for s in self.stations for p in s.parts]
        for base in (self.comparison.baseline, self.comparison.candidate):
            # Validate even mutually exclusive readings together to catch aliasing across stations.
            _loaded(base, parts)
        return self


def _loaded(base, parts):
    return RotaryDrive(basis=base.basis, axis=base.axis, gravity_m_s2=base.gravity_m_s2,
                       origin_mm=base.origin_mm, states=[], parts=[*base.parts, *parts],
                       moving_instances=[*base.moving_instances, *(p.instance for p in parts)])


def compare_rotary_payloads(request: PayloadStudy) -> dict:
    study = request.comparison
    axis = _unit_vector(study.baseline.axis)
    by_name = {p.instance: p for s in request.stations for p in s.parts}
    rows = []
    for choices in product(*(s.states for s in request.stations)):
        stations = list(zip(request.stations, choices, strict=True))
        parts = [by_name[name] for s, key in stations for name in s.states[key]]
        trial = study.model_copy(update=dict(baseline=_loaded(study.baseline, parts),
                                             candidate=_loaded(study.candidate, parts)))
        result = compare_rotary_groups(trial)
        offset = _sub(result["candidate_center_mm"], trial.candidate.origin_mm)
        rows.append(dict(states={s.station: key for s, key in stations},
                         payload_mass_kg=math.fsum(p.frame.mass_kg for p in parts),
                         candidate_radial_center_mm=math.hypot(*_cross(axis, offset)),
                         **{k: result[k] for k in ("baseline_inertia_kg_m2", "candidate_inertia_kg_m2",
                                                   "mass_change_kg", "inertia_change_kg_m2",
                                                   "status", "reduction_lower_fraction",
                                                   "additional_common_budget_kg_m2")}))
    failed = sum(r["status"] == "target_unproven" for r in rows)
    status = "target_unproven" if failed else rows[0]["status"]
    return dict(status=status, production_release=False,
                basis=request.basis, comparison_basis=study.basis, target_fraction=study.minimum_reduction_fraction,
                baseline_scope=study.baseline.basis, candidate_scope=study.candidate.basis,
                failed_count=failed, cases=rows,
                max_inertia_index=max(range(len(rows)), key=lambda i: rows[i]["candidate_inertia_kg_m2"][1]),
                max_offset_index=max(range(len(rows)), key=lambda i: rows[i]["candidate_radial_center_mm"]))
