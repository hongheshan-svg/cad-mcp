"""Choose reusable driver sets from per-site clearance checks, independent of CAD."""
from itertools import combinations
from typing import Annotated

from pydantic import Field, model_validator

from ..ir.common import Strict
from ..joint_preload import Nonnegative, Positive, Source

Length = Annotated[float, Field(strict=True, ge=1e-4, le=10000)]
Allowance = Annotated[float, Field(strict=True, ge=0, le=10000)]


class HeadLimits(Strict):
    basis: Source
    head_height_min_mm: Length
    head_height_max_mm: Length
    depth_error_mm: Allowance
    cover_required_mm: Allowance

    @model_validator(mode="after")
    def heights(self):
        if self.head_height_min_mm > self.head_height_max_mm:
            raise ValueError("reversed head heights")
        return self


class DriverGeometry(Strict):
    bit_diameter_mm: Length
    holder_diameter_mm: Length
    exposed_above_head_mm: Length
    extra_radial_mm: Allowance

    @model_validator(mode="after")
    def diameters(self):
        if self.holder_diameter_mm < self.bit_diameter_mm:
            raise ValueError("holder must cover the bit diameter")
        return self


class DriverAccess(HeadLimits, DriverGeometry):
    pass


class DriverOption(DriverGeometry):
    code: Source
    basis: Source
    drive: Source
    torque_min_nm: Nonnegative
    torque_max_nm: Positive
    cost_minor: int | None = Field(default=None, strict=True, ge=0, le=10**12)

    @model_validator(mode="after")
    def limits(self):
        if self.torque_min_nm > self.torque_max_nm:
            raise ValueError("reversed tool torque limits")
        return self


class DriverCatalog(HeadLimits):
    required_gap_mm: Allowance
    drive: Source
    required_min_nm: Positive
    required_max_nm: Positive
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    options: list[DriverOption] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def validate_catalog(self):
        if self.required_min_nm > self.required_max_nm:
            raise ValueError("reversed required torque limits")
        if len({o.code.strip().casefold() for o in self.options}) != len(self.options):
            raise ValueError("duplicate driver code")
        return self


def plan_drivers(catalog, bolts, inspect):
    """Optimize one-time incremental cost, then tool count. No partial plan."""
    if not bolts:
        raise ValueError("expected registered screw sites")
    trials = []
    masks = {}
    prices = {}
    for tool in sorted(catalog.options, key=lambda t: t.code):
        reasons = []
        if tool.drive.strip() != catalog.drive.strip():
            reasons.append("drive_mismatch")
        if tool.torque_min_nm > catalog.required_min_nm or tool.torque_max_nm < catalog.required_max_nm:
            reasons.append("torque_range")
        failures = []
        passed = []
        if not reasons:
            geometry = DriverAccess(**catalog.model_dump(include=set(HeadLimits.model_fields)),
                                    **tool.model_dump(include=set(DriverGeometry.model_fields)))
            for index, bolt in enumerate(bolts):
                review = inspect(bolt, geometry, catalog.required_gap_mm)
                if review["reasons"]:
                    failures.append(dict(site=index, **review))
                else:
                    passed.append(index)
        trials.append(dict(code=tool.code, reasons=reasons, passed_sites=passed, failures=failures))
        if passed:
            masks[tool.code] = sum(1 << i for i in passed)
            prices[tool.code] = tool.cost_minor

    missing = [i for i in range(len(bolts)) if not any(m & (1 << i) for m in masks.values())]
    result = dict(required_gap_mm=catalog.required_gap_mm, trials=trials, uncovered_sites=missing, currency=catalog.currency,
                  site_count=len(bolts), selection=None, production_release=False)
    if missing:
        return dict(result, status="no_cover")
    if None in prices.values():
        return dict(result, status="missing_cost")

    full = (1 << len(bolts))-1
    best = None
    for n in range(1, len(masks)+1):
        for codes in combinations(masks, n):
            covered = 0
            for code in codes:
                covered |= masks[code]
            if covered == full:
                rank = (sum(prices[c] for c in codes), n, codes)
                if best is None or rank < best:
                    best = rank
    cost, _, codes = best
    assigned = [next(c for c in codes if masks[c] & (1 << i)) for i in range(len(bolts))]
    result.update(status="conditional", selection=dict(codes=list(codes), cost_minor=cost,
                                                       tool_by_site=assigned))
    return result
