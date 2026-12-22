"""Axial screening for a male thread entering a female thread, dimensions in mm."""
from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .pneumatic_screen import Source
from .port_body import DrillBand
from .slot_layout import Allowance, Length, _d

Span = tuple[Allowance, Length]


class ThreadEnd(Strict):
    part_no: Source
    basis: Source
    specified_mate: Source | None = None
    diameter_mm: Length
    pitch_mm: Length = Field(ge=1e-6)
    hand: Literal["right", "left"] | None = None
    starts: int | None = Field(None, strict=True, ge=1)
    full_form_mm: Span | None = Field(None, description="保证完整牙段。外牙从插入尖端向外量，内牙从入口向内量")

    @model_validator(mode="after")
    def check(self):
        if any(x is not None and (not x.strip() or x != x.strip()) for x in
               (self.part_no, self.basis, self.specified_mate)):
            raise ValueError("provide trimmed part numbers and evidence")
        if self.full_form_mm and self.full_form_mm[0] >= self.full_form_mm[1]:
            raise ValueError("full form interval must have positive length")
        return self


class ThreadWall(Strict):
    part_no: Source
    basis: Source = Field(description="同一内孔的图号版次、攻牙依据、入口基准、相贯边与投影依据")
    thread_depth_mm: Length = Field(description="从内牙入口量取的标注攻牙深度")
    break_depths_mm: list[Length] = Field(min_length=1, max_length=1024,
        description="同一入口向内投影的已知孔壁中断点深度，保留超出攻牙深度的点")

    @model_validator(mode="after")
    def check(self):
        if any(not text.strip() or text.strip() != text for text in (self.part_no, self.basis)):
            raise ValueError("provide trimmed internal part number and wall evidence")
        return self


def screen_thread_wall(request: ThreadWall) -> dict:
    """Known breaks split the nominal interval. Unsampled breaks can only shorten its longest run."""
    depth = _d(request.thread_depth_mm)
    points = sorted(set(map(_d, request.break_depths_mm)))
    inside = [x for x in points if x < depth]
    cuts = [Decimal(0), *inside, depth]
    longest = max(b-a for a, b in zip(cuts, cuts[1:]))
    return dict(part_no=request.part_no, basis=request.basis, thread_depth_mm=float(depth),
                break_depths_mm=list(map(float, points)),
                first_break_margin_mm=float(points[0]-depth),
                longest_unbroken_upper_bound_mm=float(longest),
                status="interrupted" if inside else "boundary" if points[0] == depth else "unresolved",
                production_release=False)


class ThreadRelief(Strict):
    """First three consecutive bands from the internal entry, excluding drill points."""
    part_no: Source
    basis: Source
    bands: tuple[DrillBand, DrillBand, DrillBand] = Field(description="从入口连续取底孔、退刀槽、阻挡台阶三段")
    external_major_max_mm: Length = Field(description="外牙越过退刀槽时的最大直径包络")
    radial_reserve_mm: Allowance | None = None
    required_width_mm: Length | None = None
    dimensions: Literal["nominal", "limits"] = "nominal"

    @model_validator(mode="after")
    def check(self):
        if not self.basis.strip():
            raise ValueError("relief evidence required")
        return self


class ThreadFit(Strict):
    external: ThreadEnd
    internal: ThreadEnd
    internal_wall: ThreadWall | None = None
    internal_relief: ThreadRelief | None = None
    placement_basis: Source
    insertion_mm: Span = Field(description="装配插入深度下限和上限。相等时只算单一位置")
    stop_depth_mm: Length = Field(description="内牙入口到阻挡台阶的最小距离")
    stop_reserve_mm: Allowance | None = None
    required_overlap_mm: Length | None = None
    flats_mm: Span | None = Field(None, description="自外牙尖端至可夹持平面近端、远端")
    jaw_width_mm: Length | None = Field(None, description="扳手沿轴向的最大厚度")
    jaw_clearance_mm: Allowance | None = Field(None, description="扳手到内牙入口端面的轴向预留")

    @model_validator(mode="after")
    def check(self):
        if not self.placement_basis.strip() or self.insertion_mm[0] > self.insertion_mm[1]:
            raise ValueError("placement evidence and ordered insertion bounds required")
        if self.internal_relief:
            relief = self.internal_relief
            pilot, groove, shoulder = relief.bands
            if relief.part_no != self.internal.part_no:
                raise ValueError("relief belongs to a different internal part")
            if (pilot.diameter_mm >= self.internal.diameter_mm or groove.diameter_mm <= pilot.diameter_mm
                    or shoulder.diameter_mm >= relief.external_major_max_mm):
                raise ValueError("expected entry pilot, wider relief and blocking shoulder")
        if self.internal_wall and self.internal_wall.part_no != self.internal.part_no:
            raise ValueError("wall evidence belongs to a different internal part")
        if self.internal.full_form_mm and self.internal.full_form_mm[1] > self.stop_depth_mm:
            raise ValueError("internal full thread cannot extend past the stop")
        if self.flats_mm:
            if self.flats_mm[0] >= self.flats_mm[1]:
                raise ValueError("empty flats interval")
            if self.external.full_form_mm and self.external.full_form_mm[1] > self.flats_mm[0]:
                raise ValueError("full external thread must end before the flats")
        elif self.jaw_width_mm is not None or self.jaw_clearance_mm is not None:
            raise ValueError("jaw screening needs flats")
        return self


def screen_thread_fit(request: ThreadFit) -> dict:
    r = request
    male, female = r.external, r.internal
    lo, hi = map(_d, r.insertion_mm)
    stop = _d(r.stop_depth_mm)
    issues, pending = [], []
    for key in ("diameter_mm", "pitch_mm", "hand", "starts"):
        a, b = getattr(male, key), getattr(female, key)
        if a is None or b is None:
            pending.append(key)
        elif a != b:
            issues.append(key + "_mismatch")
    for side, end, mate in (("external", male, female), ("internal", female, male)):
        if end.specified_mate and end.specified_mate != mate.part_no:
            issues.append(side + "_mate_mismatch")
        if not end.full_form_mm:
            pending.append(side + "_full_form")
    if lo == hi:
        pending.append("insertion_tolerance")
    if hi > stop:
        issues.append("past_stop")
    if r.stop_reserve_mm is None:
        pending.append("stop_reserve")
    elif stop-hi < _d(r.stop_reserve_mm):
        issues.append("stop_reserve")
    if r.required_overlap_mm is None:
        pending.append("required_overlap")
    wall = None
    trust_span = True
    relief_report = None
    if r.internal_relief:
        relief = r.internal_relief
        pilot, groove, _ = relief.bands
        limit = _d(pilot.length_mm)
        width = _d(groove.length_mm)
        shoulder = limit+width
        gap = (_d(groove.diameter_mm)-_d(relief.external_major_max_mm))/2
        if relief.dimensions == "nominal":
            pending.append("relief_tolerances")
        if relief.required_width_mm is None:
            pending.append("relief_width_requirement")
        elif width < _d(relief.required_width_mm):
            issues.append("relief_width")
        if relief.radial_reserve_mm is None:
            pending.append("relief_radial_requirement")
        if gap <= 0 or (relief.radial_reserve_mm is not None and gap < _d(relief.radial_reserve_mm)):
            issues.append("relief_radial_space")
        if stop > shoulder:
            issues.append("stop_past_shoulder")
            trust_span = False
        if female.full_form_mm and _d(female.full_form_mm[1]) > limit:
            issues.append("internal_form_in_relief")
            trust_span = False
        if r.required_overlap_mm is not None and _d(r.required_overlap_mm) > limit:
            issues.append("overlap_exceeds_pilot")
        if hi == shoulder:
            pending.append("shoulder_contact")
        relief_report = dict(basis=relief.basis, dimensions=relief.dimensions,
                             tip_to_relief_mm=float(limit-hi),
                             relief_entry_mm=float(min(width, max(0, hi-limit))),
                             full_form_limit_mm=float(limit), width_mm=float(width),
                             radial_gap_mm=float(gap), shoulder_depth_mm=float(shoulder),
                             shoulder_gap_mm=float(shoulder-hi))
    if r.internal_wall:
        wall = screen_thread_wall(r.internal_wall)
        pending.append("interruption_extent")
        if female.full_form_mm:
            start, end = female.full_form_mm
            if end > r.internal_wall.thread_depth_mm:
                issues.append("internal_form_past_thread_depth")
                trust_span = False
            if any(start < x < end for x in wall["break_depths_mm"]):
                issues.append("internal_form_interrupted")
                trust_span = False
            elif any(x in (start, end) for x in wall["break_depths_mm"]):
                pending.append("internal_form_boundary")
                trust_span = False
        if (r.required_overlap_mm is not None
                and r.required_overlap_mm > wall["longest_unbroken_upper_bound_mm"]):
            issues.append("overlap_exceeds_wall_bound")
    # In the female frame the male interval at depth d is [d-b, d-a].
    # Intersection length is a clipped concave tent, so a minimum occurs at an endpoint.
    overlaps = None
    window = None
    if trust_span and male.full_form_mm and female.full_form_mm:
        a, b = map(_d, male.full_form_mm)
        c, d = map(_d, female.full_form_mm)
        lengths = [max(Decimal(0), min(x-a, d) - max(x-b, c)) for x in (lo, hi)]
        overlaps = list(map(float, lengths))
        if not min(lengths):
            issues.append("no_overlap")
        if r.required_overlap_mm is not None:
            target = _d(r.required_overlap_mm)
            if min(lengths) < target:
                issues.append("insufficient_overlap")
            # Only an overlap constraint, not a recommended insertion range.
            window = ([float(a+c+target), float(b+d-target)]
                      if min(b-a, d-c) >= target else [])
    # Intersect the overlap interval with stop and tool limits only when all
    # requested axial constraints are known. A lone feasible depth has zero width.
    upper = None if r.stop_reserve_mm is None else stop-_d(r.stop_reserve_mm)
    flats = None
    if r.flats_mm:
        near, far = map(_d, r.flats_mm)
        flats = dict(start_gap_mm=float(near-hi), exposed_mm=float(max(0, far-max(near, hi))))
        if r.jaw_width_mm is None or r.jaw_clearance_mm is None:
            pending.append("jaw_dimensions")
            upper = None
        else:
            margin = far-max(near, hi+_d(r.jaw_clearance_mm))-_d(r.jaw_width_mm)
            flats["jaw_margin_mm"] = float(margin)
            if margin < 0:
                issues.append("jaw_axial_space")
            if upper is not None:
                tool_limit = far-_d(r.jaw_clearance_mm)-_d(r.jaw_width_mm)
                upper = min(upper, tool_limit) if far-near >= _d(r.jaw_width_mm) else Decimal(-1)
    combined = None
    if upper is not None and window is not None:
        lower = a+c+target
        upper = min(upper, b+d-target)
        combined = [float(lower), float(upper)] if window and lower <= upper else []
        if not combined:
            issues.append("no_axial_window")
    return dict(status="conflict" if issues else "incomplete" if pending else "axial_screen_passed",
                issues=issues, pending=pending, production_release=False,
                external=male.part_no, internal=female.part_no, evidence=[male.basis, female.basis, r.placement_basis],
                internal_relief=relief_report, internal_wall=wall, stop_gap_mm=float(stop-hi),
                axial_window_mm=combined, flats=flats, endpoint_overlap_mm=overlaps,
                minimum_axial_overlap_mm=min(overlaps) if overlaps else None, overlap_only_window_mm=window,
                unverified=["thread_profile_and_fit", "strength", "radial_tool_access", "source_authenticity"])
