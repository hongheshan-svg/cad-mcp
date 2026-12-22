"""Generate conservative translation candidates from swept tool envelopes."""
import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Distance = Annotated[float, Field(strict=True, allow_inf_nan=False, gt=1e-5, le=1e6)]


class ShiftDirection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    axis: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
    limit_mm: Distance
    cost: float | None = Field(default=None, strict=True, allow_inf_nan=False, ge=0)


class WithdrawalSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"\S", max_length=128)
    step_mm: Distance
    clearance_mm: Distance
    directions: list[ShiftDirection] = Field(min_length=1, max_length=6)
    basis: str = Field(pattern=r"\S", max_length=1024)

    @model_validator(mode="after")
    def distinct(self):
        if len({d.axis for d in self.directions}) != len(self.directions):
            raise ValueError("duplicate withdrawal direction")
        if len({d.cost is None for d in self.directions}) > 1:
            raise ValueError("provide comparable costs for every direction or omit all")
        return self


def _bands(rows):
    for row in rows:
        n = row["outward"]
        norm = math.hypot(*n)
        for section in row["sections"]:
            low, high = [], []
            for x, value in zip(row["origin_mm"], n, strict=True):
                u = value/norm
                extent = section["swept_diameter_mm"] / 2 * math.sqrt(max(0., 1-u*u))
                a, b = x+section["start_mm"]*u, x+section["end_mm"]*u
                low.append(min(a, b)-extent)
                high.append(max(a, b)+extent)
            yield low, high, row["site"], section["name"]


def propose_shifts(request, bounds, rows):
    """Jump over forbidden endpoint intervals, including later bands of a tool."""
    bands = list(_bands(rows))
    lo, hi = bounds
    gap = request.clearance_mm
    for direction in request.directions:
        axis = "XYZ".index(direction.axis[1])
        sign = 1 if direction.axis[0] == "+" else -1
        intervals = []
        for low, high, site, section in bands:
            if any(hi[j]+gap <= low[j] or high[j]+gap <= lo[j] for j in range(3) if j != axis):
                continue
            start = low[axis]-hi[axis]-gap
            end = high[axis]-lo[axis]+gap
            if sign < 0:
                start, end = -end, -start
            intervals.append((start, end, site, section))
        distance = request.step_mm
        driver = None
        for start, end, site, section in sorted(intervals):
            if start >= distance:
                break
            if distance < end:
                distance = math.ceil(end/request.step_mm)*request.step_mm
                if distance < end:
                    distance += request.step_mm
                driver = dict(site=site, section=section, boundary_mm=end)
        vector = [0., 0., 0.]
        vector[axis] = sign*distance
        yield dict(axis=direction.axis, distance_mm=distance, withdrawal_mm=vector,
                   limit_mm=direction.limit_mm, cost=direction.cost, governing_band=driver)


def classify_shift(check):
    hits = check["endpoint_hits"] + [h for s in check["intermediate_samples"] for h in s["hits"]]
    if any(h["status"] == "blocked" for h in hits):
        return "collision"
    if any(g["missing_or_unclear"] for g in check["groups"]):
        return "release_unverified"
    if any(r["status"] != "clear" for r in check["endpoint_results"]):
        return "access_not_clear"
    if check["travel_box_overlaps"] or any(h["status"] == "unresolved"
                                          for h in hits + check["travel_box_contacts"]):
        return "route_unresolved"
    return "contact_review" if hits or check["travel_box_contacts"] else "clearance_review"


def review_order(options):
    priority = {"clearance_review": 0, "contact_review": 1}
    eligible = [r for r in options if r["status"] in priority]
    return [r["axis"] for r in sorted(eligible, key=lambda r: (
        priority[r["status"]], r["cost"] or 0, r["distance_mm"], r["axis"]))]
