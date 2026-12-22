"""Axial access to a recessed hex socket, along a common local outward axis."""
from __future__ import annotations

import math
from decimal import Decimal

from pydantic import Field, model_validator

from .ir.common import Strict
from .selection_order import screening_only
from .slot_layout import Allowance, Length, _d
from .pneumatic_screen import Source


class Passage(Strict):
    """A slab with a guaranteed circular corridor. A solid slab has diameter zero."""
    owner: Source
    span_mm: tuple[Allowance, Length] = Field(description="从螺钉端面向外量的近端与远端")
    bore_min_mm: Allowance = Field(description="保证通径，无孔为 0")
    offset_max_mm: Allowance = Field(description="通道相对工具轴的最大径向偏差")

    @model_validator(mode="after")
    def positive_span(self):
        if not self.owner.strip() or self.owner.strip() != self.owner or self.span_mm[1] <= self.span_mm[0]:
            raise ValueError("passage must have positive thickness")
        return self


class ToolSection(Strict):
    length_mm: Length
    diameter_max_mm: Length = Field(description="包含摆动的最大回转包络直径")


class HexDriver(Strict):
    code: Source
    flats_max_mm: Length
    straight_mm: Length = Field(description="自尖端开始的等截面六角段长度")
    tail: list[ToolSection] = Field(max_length=32, description="从六角段末端起依次连接的柄段")
    cost: Allowance


class ScrewRemoval(Strict):
    """Keep the driver engaged until the whole screw clears the stack."""
    seat_layer: int = Field(strict=True, ge=0, description="layers 中自螺钉端面至沉孔口的层下标，从 0 起")
    overall_max_mm: Length = Field(description="螺钉端面至杆端的最大总长，含头高")
    head_diameter_max_mm: Length = Field(description="覆盖螺钉全长的最大回转直径")
    follow_mm: Length = Field(description="螺钉与工具一起外移至完全取出的行程，之后工具再相对退出")


class SocketInputs(Strict):
    basis: Source
    socket_flats_min_mm: Length
    straight_start_mm: Allowance = Field(description="从口面到完整六角起点的深度")
    straight_end_mm: Length = Field(description="完整六角终止深度，不计锥底")
    insertion_mm: Length
    depth_error_mm: Allowance
    engagement_min_mm: Length
    bottom_gap_mm: Allowance
    centering_mm: Allowance = Field(description="工具与内六角的径向偏心上界")
    phase_error_deg: float = Field(strict=True, ge=0, le=30, description="对正后相位误差上界，模 60°")
    passage_gap_mm: Allowance
    withdrawal_mm: Length = Field(description="从插入位置相对螺钉向外退出的距离，不含跟随行程")
    drivers: list[HexDriver] = Field(min_length=1, max_length=32)


class SocketAccess(SocketInputs):
    removal: ScrewRemoval | None = Field(None, description="仅用于直线整体抽出及其逆向装入，须提供沉孔口通道")
    layers: list[Passage] = Field(max_length=128)
    fixtures: list[Passage] = Field(default_factory=list, max_length=32, description="仅装入工具时存在的临时通道，维护前已移除")
    preassembly_excludes: list[Source] = Field(max_length=128, description="预装时尚未安装的完整实例")

    @model_validator(mode="after")
    def consistent(self):
        if not (self.straight_start_mm < self.straight_end_mm and self.depth_error_mm < self.insertion_mm):
            raise ValueError("invalid straight depth or insertion interval")
        if (len({d.code for d in self.drivers}) != len(self.drivers)
                or any(not d.code.strip() or d.code.strip() != d.code for d in self.drivers)):
            raise ValueError("duplicate driver code")
        if {item.owner for item in self.fixtures} & {item.owner for item in self.layers}:
            raise ValueError("a temporary fixture cannot also be a permanent layer")
        if not self.basis.strip():
            raise ValueError("provide an access basis")
        if (len(set(self.preassembly_excludes)) != len(self.preassembly_excludes)
                or not set(self.preassembly_excludes) <= {s.owner for s in self.layers}):
            raise ValueError("each excluded owner must occur in the stack exactly once in the exclusion list")
        if self.removal is not None:
            i = self.removal.seat_layer
            if (i >= len(self.layers) or self.layers[i].span_mm[0] != 0
                    or self.layers[i].owner in self.preassembly_excludes):
                raise ValueError("the counterbore passage must start at the face and remain present")
        return self


def _travel(req):
    return _d(req.withdrawal_mm) + (_d(req.removal.follow_mm) if req.removal else Decimal(0))


def _sections(driver):
    # Swept diameter of the six corners, not the width between flats.
    cursor = _d(driver.straight_mm)
    yield Decimal(0), cursor, 2*_d(driver.flats_max_mm)/Decimal(3).sqrt()
    for tail in driver.tail:
        yield cursor, cursor+_d(tail.length_mm), _d(tail.diameter_max_mm)
        cursor += _d(tail.length_mm)


def _hex_fit(req, driver):
    """Invert the six face inequalities one input at a time. Contact is excluded."""
    width = _d(driver.flats_max_mm)
    socket = _d(req.socket_flats_min_mm)
    offset = _d(req.centering_mm)
    usable = socket - 2*offset
    # Support of a regular hexagon along a socket face normal, 0 to 30 degrees.
    angle = math.radians(req.phase_error_deg)
    factor = _d(math.cos(angle) + math.sin(angle)/math.sqrt(3))
    if req.phase_error_deg == 30:
        factor = 2/Decimal(3).sqrt()
    projected = width*factor
    centering = (socket-projected)/2
    phase = None
    if usable > width:
        # cos(theta) + sin(theta)/sqrt(3) = 2*cos(30° - theta)/sqrt(3).
        if 3*usable**2 > 4*width**2:
            phase = dict(max_deg=30., inclusive=True)
        else:
            ratio = min(1., float(usable/width)*math.sqrt(3)/2)
            phase = dict(max_deg=max(0., 30.-math.degrees(math.acos(ratio))), inclusive=False)
    limits = dict(one_at_a_time=True, socket_flats_above_mm=float(projected+2*offset),
                  driver_flats_below_mm=float(usable/factor) if usable > 0 else None,
                  centering_below_mm=float(centering) if centering > 0 else None,
                  phase_error=phase)
    return centering-offset, limits


def _driver(req, driver):
    lo = _d(req.insertion_mm) - _d(req.depth_error_mm)
    hi = _d(req.insertion_mm) + _d(req.depth_error_mm)
    travel = _travel(req)
    start_wall, end_wall = _d(req.straight_start_mm), _d(req.straight_end_mm)
    straight = _d(driver.straight_mm)
    # The minimum overlap of two sliding intervals occurs at an endpoint.
    # Even a rejected tool must not claim engagement in the lead-in or tip.
    contact = max(Decimal(0), min(min(depth, end_wall) - max(start_wall, depth-straight)
                                  for depth in (lo, hi)))
    margin = end_wall - hi
    error = _d(req.depth_error_mm)
    lower = start_wall + _d(req.engagement_min_mm) + error
    upper = min(straight, end_wall - _d(req.bottom_gap_mm)) - error
    depth_window = (dict(min_mm=float(lower), max_mm=float(upper)) if lower <= upper else None)
    side, limits = _hex_fit(req, driver)
    issues = []
    if side <= 0:
        issues.append("socket_flats")
    if contact < _d(req.engagement_min_mm):
        issues.append("engagement")
    if margin < _d(req.bottom_gap_mm):
        issues.append("bottom")
    if straight < hi:
        issues.append("shoulder_inside_socket")
    sections = list(_sections(driver))
    checks = []
    layers = req.layers + req.fixtures
    for i, layer in enumerate(layers):
        a, b = map(_d, layer.span_mm)
        if req.removal and a <= _d(req.removal.follow_mm):
            screw = req.removal
            gap = (_d(layer.bore_min_mm)-_d(screw.head_diameter_max_mm))/2 - _d(layer.offset_max_mm)
            # Bound the screw by its largest diameter over its full length.
            last = min(_d(screw.follow_mm), b+_d(screw.overall_max_mm))
            checks.append(dict(owner=layer.owner, layer=i, section="screw", retreat_mm=[float(a), float(last)],
                               envelope_mm=screw.head_diameter_max_mm, gap_mm=float(gap),
                               blocked=gap <= 0 or gap < _d(req.passage_gap_mm)))
        for j, (start, end, diameter) in enumerate(sections):
            # A retreat s sweeps [start-hi+s, end-lo+s]. Include contact.
            first = max(Decimal(0), a-end+lo)
            last = min(travel, b-start+hi)
            if last < first:
                continue
            gap = (_d(layer.bore_min_mm) - diameter)/2 - _d(layer.offset_max_mm)
            checks.append(dict(owner=layer.owner, layer=i, section=j,
                               retreat_mm=[float(first), float(last)], envelope_mm=float(diameter), gap_mm=float(gap),
                               blocked=gap <= 0 or gap < _d(req.passage_gap_mm)))
    stages = {}
    for name, excluded in (("preassembly", set(req.preassembly_excludes)), ("installed", {x.owner for x in req.fixtures})):
        blocked = sorted({c["owner"] for c in checks if c["blocked"] and c["owner"] not in excluded})
        span = max((_d(p.span_mm[1]) for p in layers if p.owner not in excluded), default=Decimal(0))
        reasons = list(issues)
        if blocked:
            reasons.append("passage")
        if travel <= span + hi:
            reasons.append("incomplete_withdrawal")
        if req.removal:
            tip_margin = _d(req.removal.follow_mm)-_d(req.removal.overall_max_mm)-span
            if tip_margin <= 0:
                reasons.append("screw_not_clear")
            if _d(req.withdrawal_mm) <= hi:
                reasons.append("driver_not_separated")
        if sections[-1][1] - hi <= span:
            reasons.append("tool_too_short")
        stages[name] = dict(feasible=not reasons, failures=reasons, blockers=blocked,
                            outside_margin_mm=float(sections[-1][1]-hi-span),
                            withdrawal_margin_mm=float(travel-hi-span))
        if req.removal:
            stages[name].update(screw_clearance_mm=float(tip_margin),
                                driver_separation_mm=float(_d(req.withdrawal_mm)-hi))
    return dict(code=driver.code, cost=driver.cost, face_gap_mm=float(side), hex_limits=limits,
                engagement_mm=float(contact), socket_insertion_window=depth_window,
                bottom_margin_mm=float(margin), checks=checks, **stages)


@screening_only
def plan_socket_access(request: SocketAccess) -> dict:
    """Preassembly is a separate hypothesis, never a substitute for in-place access."""
    return rank_access(request, [_driver(request, driver) for driver in request.drivers])


def rank_access(request: SocketAccess, rows: list[dict]) -> dict:
    """Select only after all applicable geometric checks, preserving original indices."""
    def choose(stage):
        return min((i for i, row in enumerate(rows) if row[stage]["feasible"]),
                   key=lambda i: rows[i]["cost"], default=None)

    before, after = choose("preassembly"), choose("installed")
    return dict(ok=True, geometry_only=True, production_release=False, candidates=rows,
                preassembly=before, installed=after, status="hold" if None in (before, after) else "review_only",
                request=request.model_dump(mode="json"))


def removal_trials(request: SocketAccess, rows: list[dict], required: list[str]) -> list[dict]:
    """Find necessary omissions for each driver, then retest the reduced stack.

    This proposes an ordering constraint only. It cannot authorize disassembly.
    """
    screw = request.removal
    if screw is None:
        return []
    hi = _d(request.insertion_mm)+_d(request.depth_error_mm)
    trials = []
    for driver, row in zip(request.drivers, rows, strict=True):
        tail = _d(driver.straight_mm)+sum(_d(t.length_mm) for t in driver.tail)-hi
        limit = min(tail, _travel(request)-hi, _d(screw.follow_mm)-_d(screw.overall_max_mm))
        excluded = set(row["installed"]["blockers"])
        excluded.update(p.owner for p in request.layers if _d(p.span_mm[1]) >= limit)
        if not excluded or excluded.intersection(required):
            continue
        layers = [p for p in request.layers if p.owner not in excluded]
        seat = request.layers[screw.seat_layer]
        reduced = request.model_copy(update={
            "layers": layers, "fixtures": [], "preassembly_excludes": [],
            "removal": screw.model_copy(update={"seat_layer": layers.index(seat)})})
        check = _driver(reduced, driver)["installed"]
        if check["feasible"]:
            trials.append(dict(driver=driver.code, absent=sorted(excluded), reduced_stack=check,
                               removal_path_verified=False))
    return trials
