"""Allocate the minimum required tightening across two parallel mating parts."""
from decimal import Decimal, ROUND_CEILING
from itertools import product
from typing import Annotated

from pydantic import Field

from .calc import run
from .ir.common import Strict

Size = Annotated[float, Field(strict=True, gt=0, le=1e6, allow_inf_nan=False)]


class PairQuote(Strict):
    source: str = Field(min_length=1, pattern=r"\S")
    groove_limits_mm: tuple[Size, Size]
    post_limits_mm: tuple[Size, Size]
    setup_fen: int = Field(strict=True, ge=0)
    pair_fen: int = Field(strict=True, gt=0)


class GrooveOptions(Strict):
    inputs: dict[str, Annotated[float, Field(strict=True, allow_inf_nan=False)]]
    step_mm: Size = Field(ge=1e-6)
    allow_post_change: bool = Field(False, strict=True)
    allow_outer_limit_change: bool = Field(False, strict=True)
    require_original_post: bool = Field(False, strict=True)
    require_original_groove: bool = Field(False, strict=True)
    min_groove_band_mm: Size | None = None
    min_post_band_mm: Size | None = None
    quantity: int = Field(1, strict=True, gt=0)
    quotes: list[PairQuote] = Field(default_factory=list, max_length=256)


def _d(value):
    return Decimal(str(value))


def plan_groove_options(request: GrooveOptions) -> dict:
    before = run("groove_fit", request.inputs)
    d = {key: _d(value) for key, value in request.inputs.items()}
    g, p = d["groove_mm"], d["post_mm"]
    gl, gh = g + d["groove_lower_mm"], g + d["groove_upper_mm"]
    pl, ph = p + d["post_lower_mm"], p + d["post_upper_mm"]
    if gl >= gh or pl >= ph:
        raise ValueError("both dimensions require a positive tolerance band")
    excess = gh - pl - d["max_total_gap_mm"]
    if excess > 0 and not request.allow_outer_limit_change:
        raise ValueError("maximum play already exceeds the limit, revise the fixed outer limits first")
    step = _d(request.step_mm)
    deficit = ph + 2 * (d["offset_bound_mm"] + d["min_side_gap_mm"]) - gl
    count = int((max(Decimal(0), deficit) / step).to_integral_value(rounding=ROUND_CEILING))
    outer = int((max(Decimal(0), excess) / step).to_integral_value(rounding=ROUND_CEILING))
    if request.allow_post_change and (count + 1) * (outer + 1) > 256:
        raise ValueError("more than 256 allocations, increase step_mm")
    quotes = {}
    for quote in request.quotes:
        key = (*quote.groove_limits_mm, *quote.post_limits_mm)
        if key in quotes:
            raise ValueError("duplicate pair quote for the same limits")
        quotes[key] = quote
    options, rejected = [], []
    # Minimum side clearance and maximum play constrain opposite pairs of limits.
    # Enumerate only the minimum step counts, then check both remaining tolerance bands.
    allocations = product(range(count + 1), range(outer + 1)) if request.allow_post_change else [(0, 0)]
    for i, j in allocations:
        post_min, post_max = pl + step * j, ph - step * i
        groove_min, groove_max = gl + step * (count - i), gh - step * (outer - j)
        gb, pb = groove_max - groove_min, post_max - post_min
        limits = dict(groove_limits_mm=[float(groove_min), float(groove_max)],
                      post_limits_mm=[float(post_min), float(post_max)])
        quote = quotes.pop((*limits["groove_limits_mm"], *limits["post_limits_mm"]), None)
        failures = [part for part, band, minimum in (
            ("groove", gb, request.min_groove_band_mm), ("post", pb, request.min_post_band_mm))
            if band <= 0 or minimum is not None and band < _d(minimum)]
        if failures:
            rejected.append(dict(**limits, insufficient_band=failures))
            continue
        params = dict(request.inputs)
        if groove_min != gl:
            params.update(groove_mm=float(groove_min), groove_lower_mm=0., groove_upper_mm=float(gb))
        elif groove_max != gh:
            params.update(groove_upper_mm=float(groove_max - g))
        if post_min != pl:
            params.update(post_lower_mm=float(post_min - p))
        if post_max != ph:
            params.update(post_upper_mm=float(post_max - p))
        fit = run("groove_fit", params)["result"]
        if fit["failures"]:
            raise ValueError("allocation failed independent groove_fit check")
        mixed = {}
        for side in ("groove", "post"):
            pairing = {k: request.inputs[k] if k.startswith(side + "_") else v for k, v in params.items()}
            mixed["original_" + side] = run("groove_fit", pairing)["result"]["failures"]
        if (request.require_original_post and mixed["original_post"]
                or request.require_original_groove and mixed["original_groove"]):
            rejected.append(dict(**limits, mixed_pair_failures=mixed))
            continue
        options.append(dict(**limits, inputs=params, fit=fit, mixed_pair_failures=mixed,
                            groove_band_mm=float(gb), post_band_mm=float(pb),
                            min_retained_fraction=float(min(gb / (gh - gl), pb / (ph - pl))),
                            quote_source=quote.source if quote else None,
                            batch_fen=quote.setup_fen + request.quantity * quote.pair_fen if quote else None))
    if quotes:
        raise ValueError("quote does not match any allocation for these limits and step")
    priced = bool(options) and all(opt["batch_fen"] is not None for opt in options)
    # Keep the post unchanged on ties. Missing prices never count as zero.
    options.sort(key=lambda o: (o["batch_fen"] if priced else 0, -o["min_retained_fraction"]))
    return dict(before=before["result"], options=options, rejected=rejected, quantity=request.quantity,
                ranking=("batch_fen" if priced else "retained_fraction") if options else "no_feasible_pair",
                process_limits_supplied=all((request.min_groove_band_mm, request.min_post_band_mm)),
                trial_only=True)
