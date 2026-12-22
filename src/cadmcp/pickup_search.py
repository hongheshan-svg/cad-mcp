"""Discrete design study for two vacuum contacts on a common mounting plate."""
import base64
from collections import Counter
from decimal import Decimal

from pydantic import Field, StrictBool, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.tripod import Coordinate, Distance
from .pickup_load import Rank, protect_margins
from .pickup_travel import PickupTravel, screen_travel
from .selection_order import Priorities, shortlist


class DesignAxis(Strict):
    start: Coordinate
    stop: Coordinate
    step: Distance

    def values(self):
        start, stop, step = (Decimal(str(v)) for v in (self.start, self.stop, self.step))
        if start > stop or stop-start > 255*step:
            raise ValueError("expected an increasing grid of at most 256 points per axis")
        count = int((stop-start)//step)
        if start+count*step != stop:
            raise ValueError("grid limits must land on an exact step")
        return [float(start+i*step) for i in range(count+1)]


class PlateRating(Strict):
    residual_risk: Rank
    total_cost_minor: Rank | None
    manufacturing: Rank | None
    installation: Rank | None


class PlateStock(Strict):
    thickness_mm: Distance
    basis: Label
    ratings: dict[Label, PlateRating] = Field(min_length=1, max_length=8,
        description="逐型号给出整套风险、同范围总成本、制造和安装难度，含该厚度的材料与加工。数值越小越好。")


class PickupSearch(Strict):
    basis: Label
    pitch_mm: DesignAxis
    shift_x_mm: DesignAxis
    stocks: list[PlateStock] = Field(default_factory=list, max_length=6,
        description="比较板厚时首项为原板厚。仅用已确认适配的候选厚度。不提供时保持原板厚。")
    min_surface_margin_mm: float = Field(0, strict=True, ge=0, le=10000, allow_inf_nan=False,
        description="扣除最大唇径、误差及边缘预留后还要保留的余量")
    min_installation_margin_mm: float = Field(0, strict=True, ge=0, le=10000, allow_inf_nan=False,
        description="扣除工具、杆孔和安装包络后还要保留的余量")
    max_combined_use: float = Field(1, strict=True, gt=0, le=1, allow_inf_nan=False)
    travel: PickupTravel | None = Field(None, description="按各款 STEP 吸取面高度、安装基准及线性接触力包络筛选共用伸出量")
    export_step: StrictBool = False

    @model_validator(mode="after")
    def valid(self):
        if self.pitch_mm.start <= 0 or self.pitch_mm.stop > 10000:
            raise ValueError("pitch must be positive and within 10000 mm")
        if len(self.pitch_mm.values())*len(self.shift_x_mm.values()) > 256:
            raise ValueError("split the pickup grid into at most 256 positions")
        if len({s.thickness_mm for s in self.stocks}) != len(self.stocks):
            raise ValueError("duplicate stock thickness")
        return self


def patterns(t):
    from .pickup_plate import PickupPattern

    search = t.search
    if not t.duty or (t.duty.preserve and t.duty.preserve.pattern >= len(t.patterns)):
        raise ValueError("search needs a pickup duty and any preserved pattern must be an explicit seed")
    if search.stocks and search.stocks[0].thickness_mm != t.thickness_mm:
        raise ValueError("first stock must be the original plate thickness")
    if search.travel:
        from .opposed_ports import ThreadedCup
        if search.travel.options.keys() != {o.name for o in t.options}:
            raise ValueError("provide travel bounds for the exact pickup option set")
        for option in t.options:
            lo, hi = search.travel.options[option.name].projection_mm
            if isinstance(option, ThreadedCup) and lo != hi:
                raise ValueError("use a fixed projection for a directly threaded cup")
    for stock in search.stocks:
        if stock.ratings.keys() != {o.name for o in t.options}:
            raise ValueError("rate the same option set for every stock")
        if any(o.capacity and stock.ratings[o.name].residual_risk < o.capacity.residual_risk for o in t.options):
            raise ValueError("a stock rating cannot lower the registered residual risk")
    grid = {(p.pitch_mm, p.shift_x_mm): p for p in t.patterns}
    for pitch in search.pitch_mm.values():
        for shift in search.shift_x_mm.values():
            grid.setdefault((pitch, shift), PickupPattern(pitch_mm=pitch, shift_x_mm=shift))
    if len(grid) > 256 or len(grid)*len(t.options)*max(1, len(search.stocks)) > 1024:
        raise ValueError("split the pickup study into at most 256 positions and 1024 combinations")
    return list(grid.values())


def _rating(stock, option):
    r = stock.ratings[option.name] if stock else option.capacity
    return Priorities(r.residual_risk, r.total_cost_minor, r.manufacturing, r.installation)


def _rebuild(job, plate, option, row, export):
    from .learn.pickup_trial import export_trial
    from .learn.step_pair import _read
    from .learn.step_sections import _compare_solid
    from .pickup_plate import _expected

    raw, proof = export_trial(job["part"])
    proof["independent_layout"] = _compare_solid(_expected(plate, option, row["local_x_mm"]), _read(raw))
    if not proof["passed"] or not proof["independent_layout"]["matched"]:
        raise ValueError("generated trial plate differs from the selected layout")
    if export:
        proof["step_base64"] = base64.b64encode(raw).decode("ascii")
    return proof


def search_plate(report, request, surfaces, tops, estimates, exports):
    from .learn.step_scene import _StepSources
    from .learn.step_sections import _compare_solid
    from .opposed_ports import ThreadedCup, catalog_review
    from .learn.tripod import _radius
    from .pickup_plate import _expected, _job, _locations, _native_probes, _trial_groups

    t = request.pickup_plate
    study, pending = report["pickup"], report["pending"]
    grid = patterns(t)
    trials, groups, cache = [], [], ({}, {})
    study["search"] = dict(patterns=[p.model_dump() for p in grid], stock_count=len(t.search.stocks) or 1)
    if travel := t.search.travel:
        heights = {v.name: top[2] for v, top in zip(request.variants, tops, strict=True)}
        settings = study["travel"] = {}
        pending.append("伸出量按共用基准和静态接触力试算。另核实际压缩曲线、锁紧、板下空间、冲击和工件允许载荷")
    for i, stock in enumerate(t.search.stocks or [None]):
        thickness = stock.thickness_mm if stock else t.thickness_mm
        plate = t.model_copy(update=dict(thickness_mm=thickness, patterns=grid))
        current = request.model_copy(update=dict(pickup_plate=plate))
        if travel:
            for o in plate.options:
                settings[f"{i}/{o.name}"] = screen_travel(travel, o.name, thickness, heights)
        batch = []
        for option, candidates in _trial_groups(current, surfaces, tops, batch, estimates, cache=cache):
            groups.append((f"{i}/{option.name}", current, stock, option, candidates))
        for row in batch:
            row.update(stock=i, thickness_mm=thickness)
            if travel:
                setting = settings[f"{i}/{row['option']}"]
                if not setting["passed"]:
                    row["travel_issue"] = setting["issue"]
                    row.setdefault("issue", "vertical_travel")
                else:
                    row["compression_margin_mm"] = setting["margin_mm"]
        trials.extend(batch)
    study["native_probes"] = _native_probes(request, trials)
    if t.duty.preserve:
        study["preservation"] = protect_margins(trials, t.duty.preserve)
        if study["preservation"]["status"] != "compared":
            pending.append("原板厚的对照孔组无法核实，暂停出图")
    blocked = bool(study.get("carried_conflicts") or
                   t.duty.preserve and study["preservation"]["status"] != "compared")
    eligible, scores = {}, {}
    for key, current, stock, option, candidates in groups:
        if isinstance(option, ThreadedCup):
            i = int(key.split("/", 1)[0])
            study.setdefault("catalog", {})[key] = catalog_review(option, t.duty,
                [r for r in trials if r["stock"] == i])
        for row in sorted(candidates, key=lambda r: (r["load"]["maximum_use"], -r["minimum_margin_mm"],
                                                     -r["installation_margin_mm"], r["pattern"])):
            if blocked:
                row.setdefault("issue", "carried_geometry" if study.get("carried_conflicts") else "reference")
            if "issue" in row:
                continue
            if grid[row["pattern"]].shift_x_mm and not t.key:
                row["issue"] = "missing_orientation_key"
            elif row["load"]["maximum_use"] > t.search.max_combined_use:
                row["issue"] = "combined_reserve"
            elif row["minimum_margin_mm"] < t.search.min_surface_margin_mm:
                row["issue"] = "surface_reserve"
            elif row["installation_margin_mm"] < t.search.min_installation_margin_mm:
                row["issue"] = "installation_reserve"
            if "issue" in row or key in eligible:
                continue
            job, rules = _job(current, option, grid[row["pattern"]], setting=settings[key] if travel else None)
            row["rules"] = rules
            if not rules["passed"] or rules["warnings"]:
                row["issue"] = "drawing_or_part_rules"
                continue
            eligible[key] = current.pickup_plate, option, row, job
            scores[key] = _rating(stock, option)
    ranking = study["selection"] = shortlist(scores, cost_field="total_cost_minor")
    finalists = study["search"]["finalists"] = {k: dict(pattern=v[2]["pattern"], scores=list(scores[k]))
                                                for k, v in eligible.items()}
    study["search"].update(evaluated=len(trials), unique_face_queries=len(cache[0]),
                           issues=dict(Counter(r["issue"] for r in trials if r.get("issue"))))
    # Keep full evidence for each finalist and the first failure of each kind.
    seen = set()
    for row in trials:
        key = f"{row['stock']}/{row['option']}"
        issue = key, row.get("issue")
        if (row.get("issue") and issue not in seen) or (key in finalists and row is eligible[key][2]):
            seen.add(issue)
            study["trials"].append(row)
        else:
            study["trials"].append({k: row[k] for k in ("stock", "option", "pattern", "issue",
                "minimum_margin_mm", "installation_margin_mm") if k in row} |
                dict(maximum_use=row.get("load", {}).get("maximum_use")))
    pending.append("仅供试画。核实真空、联合承载、失压防坠、板厚刚度、压缩行程与反装防错。")
    if len(ranking["preferred"]) != 1:
        pending.append("无唯一候选，核对落点、联合能力和整套风险、总成本、制造及安装依据")
        return report
    plate, option, row, job = eligible[ranking["preferred"][0]]
    pattern = grid[row["pattern"]]
    proof = _rebuild(job, plate, option, row, t.search.export_step)
    if pattern.shift_x_mm:
        study["reversed_margin_mm"] = min(_radius(faces, *source)-row["required_radius_mm"]
            for faces, _, _ in tops for _, _, source in _locations(plate, [-x for x in row["local_x_mm"]]))
        pending.append("非对称孔组须验证对件的防反销、安装基准及反向落点")
    study.update(trial=proof, selected=dict(option=option.name, pattern=row["pattern"],
                 stock=row["stock"], thickness_mm=plate.thickness_mm, centers_x_mm=row["local_x_mm"],
                 pitch_mm=pattern.pitch_mm, shift_x_mm=pattern.shift_x_mm))
    if travel:
        setting = settings[ranking["preferred"][0]]
        study["selected"].update({k: setting[k] for k in ("lip_z_mm", "projection_mm", "adjustment_index")})
    if request.built_pickup_plate:
        solid = _StepSources()[exports["built_pickup_plate"], request.built_pickup_plate.sha256]
        check = study["export_check"] = _compare_solid(_expected(plate, option, row["local_x_mm"]), solid)
        if not check["matched"]:
            pending.append("复开实体与选定板厚及孔组不符，停止试画")
            return report
    report.update(status="hold", jobs=[job])
    return report
