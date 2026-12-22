"""Compare a measured hole register with arc-slot travel and proposed mating plates."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .arc_adjustment import ArcAdjustment, ArcPin, screen_adjustment
from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .standards import tapped_size


class ArcReferenceHole(Strict):
    name: Label
    center_mm: tuple[Coordinate, Coordinate] = Field(description="零位已配准的槽板世界坐标 X、Y")
    pilot_mm: Length = Field(description="实测圆柱底孔直径，不据此反推螺纹")


class ArcReference(Strict):
    basis: Label = Field(description="孔列配准、实测来源及独立螺纹文字依据")
    thread: Literal["M4", "M5", "M6", "M8", "M10", "M12", "M16", "M20"] = Field(
        description="独立文字提供的公制粗牙假设，仅按公称大径核查杆轴行程")
    holes: list[ArcReferenceHole] = Field(min_length=1, max_length=64)
    center_tolerance_mm: float = Field(strict=True, ge=0, le=10000, allow_inf_nan=False,
                                       description="新旧孔心允许的平面距离差，不抵扣运动误差")

    @model_validator(mode="after")
    def distinct(self):
        if (len({h.name.casefold() for h in self.holes}) != len(self.holes)
                or len({h.center_mm for h in self.holes}) != len(self.holes)):
            raise ValueError("duplicate reference hole name or center")
        return self


def _assign(options):
    """Find a complete injection, then exclude each used edge to test uniqueness."""
    def match(forbidden=None):
        owners = {}

        def occupy(slot, visited):
            for name in options[slot]:
                if name in visited or (slot, name) == forbidden:
                    continue
                visited.add(name)
                if name not in owners or occupy(owners[name], visited):
                    owners[name] = slot
                    return True
            return False

        if all(occupy(slot, set()) for slot in range(len(options))):
            return [name for name, _ in sorted(owners.items(), key=lambda item: item[1])]

    first = match()
    examples = []
    if first:
        examples.append(first)
        for edge in enumerate(first):
            if other := match(edge):
                examples.append(other)
                break
    return dict(status=("none", "unique", "ambiguous")[len(examples)], by_slot=options, examples=examples)


def _register(q, slots, ref):
    diameter, pilot, _ = tapped_size(ref.thread)
    pins = [ArcPin(name=h.name, center_mm=h.center_mm, max_diameter_mm=diameter)
            for h in ref.holes if math.dist(h.center_mm, q.pivot_mm) >= .001]
    fits = {}
    if pins:
        pattern = ArcAdjustment(basis=ref.basis, pivot_mm=q.pivot_mm, allowance_mm=q.allowance_mm,
                                required_deg=q.required_deg, pins=pins)
        # The register can include unrelated holes. Only use per-axis results
        # here, then solve the distinct-hole constraint for every measured slot.
        fits = {r["pin"]: r["candidates"] for r in screen_adjustment(pattern, slots)["rows"]}
    initial, full = [[] for _ in slots], [[] for _ in slots]
    rows = []
    for h in ref.holes:
        options = fits.get(h.name, [])
        for item in options:
            index = item["slot_index"]
            initial[index].append(h.name)
            a, b = item["interval_deg"]
            if a <= q.required_deg[0] and b >= q.required_deg[1]:
                full[index].append(h.name)
        rows.append(dict(name=h.name, center_mm=h.center_mm, pilot_mm=h.pilot_mm,
                         pilot_delta_mm=h.pilot_mm-pilot, fits=options))
    travel = _assign(full)
    if travel["status"] == "unique":
        selected, = travel["examples"]
        intervals = [next(f["interval_deg"] for f in fits[name] if f["slot_index"] == i)
                     for i, name in enumerate(selected)]
        travel.update(common_deg=[max(a for a, _ in intervals), min(b for _, b in intervals)],
                      unused=[h.name for h in ref.holes if h.name not in selected])
    return dict(basis=ref.basis, thread=ref.thread, standard_pilot_mm=pilot, holes=rows,
                zero_pose=_assign(initial), full_travel=travel)


def compare_reference(request, slots, candidates):
    """Do not promote an ambiguous assignment by choosing the nearest trial holes."""
    ref = request.reference_pattern
    if not ref or not slots or set(candidates) != set(request.kits):
        raise ValueError("expected reference pattern, measured slots and one row per kit")
    evidence = _register(request, slots, ref)
    travel = evidence["full_travel"]
    holes = {h.name: h for h in ref.holes}
    comparisons = {}
    for key, row in candidates.items():
        thread = request.kits[key].thread
        _, pilot, _ = tapped_size(thread)
        issues, details = [], []
        if thread != ref.thread:
            issues.append("thread_changed")
        if travel["status"] != "unique":
            issues.append("reference_"+travel["status"])
        else:
            # derive_pattern emits exactly one local center per slot in slot order.
            for index, (name, local) in enumerate(zip(travel["examples"][0], row["centers_mm"], strict=True)):
                h = holes[name]
                center = [p+v for p, v in zip(request.pivot_mm, local, strict=True)]
                delta = [new-old for new, old in zip(center, h.center_mm, strict=True)]
                error = math.hypot(*delta)
                if not math.isfinite(error):
                    raise ValueError("non-finite trial hole location")
                details.append(dict(slot_index=index, name=name, center_mm=center, delta_mm=delta,
                                    center_error_mm=error, within_tolerance=error <= ref.center_tolerance_mm,
                                    pilot_mm=h.pilot_mm, pilot_delta_mm=h.pilot_mm-pilot))
            if any(not d["within_tolerance"] for d in details):
                issues.append("center_offset")
            if any(d["pilot_delta_mm"] != 0 for d in details):
                issues.append("pilot_difference")
        comparisons[key] = dict(thread=thread, thread_matches=thread == ref.thread, standard_pilot_mm=pilot,
                                rows=details, max_center_error_mm=max((r["center_error_mm"] for r in details),
                                                                     default=None), issues=issues)
    return dict(evidence, status="hold", pivot_mm=request.pivot_mm, required_deg=request.required_deg,
                allowance_mm=request.allowance_mm, center_tolerance_mm=ref.center_tolerance_mm,
                candidates=comparisons, thread_verified=False, interchangeability_verified=False,
                motion_authorized=False, production_release=False)
