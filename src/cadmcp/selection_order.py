"""Common comparison order for engineering alternatives."""
from functools import wraps
from typing import NamedTuple


class Priorities(NamedTuple):
    """Lower is better. Only compare costs in the same unit and scope."""

    residual_risk: int
    total_cost: int | float | None
    manufacturing_difficulty: int | None
    installation_difficulty: int | None


def _priority(cost_field):
    return [cost_field if field == "total_cost" else field for field in Priorities._fields]


def screening_only(plan):
    """Keep local estimates separate from a four-criterion comparison."""
    @wraps(plan)
    def wrapped(*args, **kwargs):
        return _screening_result(plan(*args, **kwargs))

    return wrapped


def _screening_result(report: dict) -> dict:
    """A local optimum is a trial input, never the preferred model."""
    review = dict(status="screening_only", priority=_priority("total_cost_minor"), preferred=[],
                  next_tool="cad_run", next_method="method/option-compare",
                  instruction="只作初筛。保留可行候选，先核安全，再依次比较总成本、制造难度和安装难度。")
    return dict(report, selection_review=review, purchase_authorized=False, production_release=False)


def shortlist(scores: dict[str, Priorities], *, cost_field: str) -> dict:
    """Compare feasible models. Do not drop a potential winner for missing prices."""
    order = _priority(cost_field)
    remaining = list(scores)
    report = dict(priority=order, comparisons=[], preferred=[])
    if not remaining:
        return dict(report, status="no_eligible_option")
    for index, field in enumerate(order):
        if len(remaining) == 1:
            break
        missing = [model for model in remaining if scores[model][index] is None]
        if missing:
            return dict(report, status="incomplete_comparison", missing=missing, criterion=field)
        values = {model: scores[model][index] for model in remaining}
        best = min(values.values())
        remaining = [model for model, value in values.items() if value == best]
        # Record the first decisive criterion. A later benefit cannot reverse it.
        excluded = {model: value for model, value in values.items() if value != best}
        report["comparisons"].append(dict(criterion=field, minimum=best, remaining=remaining,
                                          excluded=excluded))
    # An early lead never waives the other principles. Do not promote the
    # runner-up when the leading option still lacks evidence.
    if len(remaining) == 1:
        for field, value in zip(order, scores[remaining[0]], strict=True):
            if value is None:
                return dict(report, status="incomplete_comparison", missing=remaining, criterion=field)
    return dict(report, status="preferred_for_review" if len(remaining) == 1 else "tied",
                preferred=sorted(remaining))
