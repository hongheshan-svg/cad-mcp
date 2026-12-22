"""Compare proposed linear actuators for one duty, for engineering review only.

Each source identifies evidence supplied by the caller. The comparison neither
authenticates those records nor authorizes purchase, installation or production.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from .pneumatic_screen import Nonnegative, Positive, Source, screen
from .selection_order import Priorities, shortlist


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False,
                              str_strip_whitespace=True, revalidate_instances="always")


class Demand(_Strict):
    """One occurrence's required net forces, travel and operating pressure bounds."""

    occurrence: Source
    duty_source: Source | None = None
    required_stroke_mm: Positive | None = None
    required_push_N: Nonnegative | None = None
    required_pull_N: Nonnegative | None = None
    supply_min_MPa: Positive | None = None
    exhaust_max_MPa: Nonnegative | None = None

    @model_validator(mode="after")
    def _load(self):
        if self.required_push_N == self.required_pull_N == 0:
            raise ValueError("at least one direction needs a positive force requirement")
        return self


class Review(_Strict):
    """An explicit verdict for this model in this application."""

    source: Source
    verdict: Literal["preferred", "acceptable", "rejected"]


_REVIEWS = ("safety_review", "manufacturing_review", "installation_review")
_COST = ("cost_cny", "cost_source")
_EVIDENCE = (*_COST, *_REVIEWS)


class Candidate(_Strict):
    """One complete actuator. Use comparable costs in CNY for the same scope."""

    model: Source
    geometry_source: Source | None = None
    push_area_mm2: Positive | None = None
    pull_area_mm2: Positive | None = None
    usable_stroke_mm: Positive | None = None
    push_loss_N: Nonnegative | None = None
    pull_loss_N: Nonnegative | None = None
    cost_cny: Nonnegative | None = None
    cost_source: Source | None = None
    safety_review: Review | None = None
    manufacturing_review: Review | None = None
    installation_review: Review | None = None


def _compare(demand, candidate):
    inputs = {**demand, **candidate.model_dump()}
    duty = screen({k: v for k, v in inputs.items() if k not in _EVIDENCE})
    missing = [*duty["missing"], *(key for key in _EVIDENCE if inputs[key] is None)]
    failed = [key for key in _REVIEWS if inputs[key] and inputs[key]["verdict"] == "rejected"]
    status = "rejected" if failed or duty["deficits"] else "missing_inputs" if missing else "eligible"
    return dict(model=candidate.model, status=status, inputs=inputs, missing=missing,
                failed_reviews=failed, deficits=duty["deficits"], available=duty["available"],
                margins=duty["margins"])


def _priority(row) -> Priorities:
    fields = row["inputs"]
    risk, manufacture, install = ({"preferred": 0, "acceptable": 1}[fields[key]["verdict"]]
                                  for key in _REVIEWS)
    return Priorities(risk, fields["cost_cny"] if fields["cost_source"] else None, manufacture, install)


def _across_duties(inputs, candidate):
    duties = [_compare(demand, candidate) for demand in inputs]

    def union(field):
        return list(dict.fromkeys(key for duty in duties for key in duty[field]))

    def minimum(field):
        # Each force margin was calculated for its own pressure and load.
        # An absent margin in any duty prevents an all-duty numerical claim.
        return {key: min(duty[field][key] for duty in duties)
                for key in duties[0][field] if all(key in duty[field] for duty in duties)}

    statuses = {duty["status"] for duty in duties}
    status = next(level for level in ("rejected", "missing_inputs", "eligible") if level in statuses)
    return dict(model=candidate.model, status=status, inputs=candidate.model_dump(), duties=duties,
                missing=union("missing"), failed_reviews=union("failed_reviews"), deficits=union("deficits"),
                available=minimum("available"), margins=minimum("margins"))


def compare_duties(demands: list[Demand | dict], candidates: list[Candidate | dict]) -> dict:
    """Each physical occurrence needs a single model satisfying every duty."""
    if not isinstance(demands, list) or not demands:
        raise ValueError("provide a nonempty list of demands")
    inputs = [Demand.model_validate(demand).model_dump() for demand in demands]
    occurrence = inputs[0]["occurrence"]
    if any(d["occurrence"] != occurrence for d in inputs):
        raise ValueError("all demands must refer to the same occurrence")
    if not isinstance(candidates, list):
        raise ValueError("candidates must be a list")
    rows = []
    seen = set()
    for raw in candidates:
        candidate = Candidate.model_validate(raw)
        if candidate.model.casefold() in seen:
            raise ValueError(f"duplicate candidate model {candidate.model}")
        seen.add(candidate.model.casefold())
        rows.append(_across_duties(inputs, candidate))
    # Retain otherwise feasible unpriced options until safety has been compared.
    scores = {r["model"]: _priority(r) for r in rows
              if r["status"] != "rejected" and set(r["missing"]).issubset(_COST)}
    comparison = shortlist(scores, cost_field="cost_cny")
    leaders = comparison["preferred"]
    priced = [model for model, score in scores.items() if score.total_cost is not None]
    ranking = sorted(priced, key=scores.__getitem__) if leaders else []
    return dict(occurrence=occurrence, demands=inputs, candidates=rows,
                status="review_only" if leaders else "hold", ranking=ranking, comparison=comparison,
                purchase_authorized=False, evidence_verified=False,
                tied_first=leaders if len(leaders) > 1 else [],
                recommendation=leaders[0] if len(leaders) == 1 else None, production_release=False)


def compare_candidates(demand: Demand | dict, candidates: list[Candidate | dict]) -> dict:
    """Rank only evidenced alternatives. Ties at first place require a human choice."""
    result = compare_duties([demand], candidates)
    result["demand"], = result.pop("demands")
    result["candidates"] = [row["duties"][0] for row in result["candidates"]]
    return result
