"""Compare reviewed alternatives without trading safety against price."""
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from .counterbore_joint import ScrewScreen
from .drawing_delivery import Digest, Label
from .hole_check import HoleCheck, check_hole_callouts
from .ir.common import Strict
from .seat_trial import plan_seat_trial
from .seated_selection import DirectSeat, SeatAssembly, check_direct_seat
from .selection_order import Priorities, shortlist


class _Reviewed(Strict):
    model_config = ConfigDict(revalidate_instances="always")


class SelectionCheck(_Reviewed):
    status: Literal["pass", "fail", "unknown"]
    evidence: Label


class SelectionValue(_Reviewed):
    value: int = Field(strict=True, ge=0, le=10**15)
    evidence: Label


class SelectionCosts(_Reviewed):
    """Non-overlapping totals in minor units for the shared quantity and service period."""

    procurement: SelectionValue | None = None
    modifications: SelectionValue | None = None
    manufacturing_inspection: SelectionValue | None = None
    installation_commissioning: SelectionValue | None = None
    maintenance: SelectionValue | None = None


class SelectionOption(_Reviewed):
    model: Label
    source: Label
    checks: dict[Label, SelectionCheck] = Field(max_length=64)
    residual_risk: SelectionValue | None = None
    total_cost_minor: SelectionValue | None = None
    costs_minor: SelectionCosts | None = None
    manufacturing_difficulty: SelectionValue | None = None
    installation_difficulty: SelectionValue | None = None

    @model_validator(mode="after")
    def reconcile_costs(self):
        if self.costs_minor is not None and self.total_cost_minor is not None:
            costs = self.costs_minor.model_dump(exclude_none=True)
            if (len(costs) != len(SelectionCosts.model_fields)
                    or sum(v["value"] for v in costs.values()) != self.total_cost_minor.value):
                raise ValueError("total requires complete, matching cost items")
        return self


class SelectionTapSource(HoleCheck):
    """All active Hole Wizard taps on one candidate part, in part coordinates."""

    file: Label = Field(description="变更工作区中的 SW 零件")
    sha256: Digest = Field(description="预期工作副本 SHA-256")
    direct_seat: DirectSeat | None = Field(default=None, description="直接贴合、无垫片的平底沉孔件及试算头下长")

    @model_validator(mode="after")
    def require_geometry(self):
        if self.direct_seat and self.direct_seat.tap_feature not in {h.name for h in self.holes}:
            raise ValueError("沉孔须对应已声明的螺纹组")
        if any(h.type != "tapped" or h.tap_layout is None or h.thread_depth_mm is None for h in self.holes):
            raise ValueError("每个螺纹孔组均需指定建模螺纹深度和整组直壁起止点")
        return self


class SelectionReview(_Reviewed):
    basis: Label = Field(description="同一工况、验收标准、风险及难度分级依据，数值越小越优")
    cost_basis: Label = Field(description="同一数量、周期、币种和最小货币单位，含配套加工、装调和维护")
    safety_checks: list[Label] = Field(min_length=1, max_length=60)
    options: list[SelectionOption] = Field(min_length=1, max_length=128)
    tap_sources: dict[Label, SelectionTapSource] | None = Field(
        default=None, description="涉及螺纹接口时按候选名绑定各自零件，覆盖全部活动孔向导螺纹孔")
    screw_screen: ScrewScreen | None = Field(default=None, description="直接贴合盲孔选长。按候选名逐项给出螺钉与极限工况，缺失时只诊断名义伸入")
    seat_assembly: SeatAssembly | None = Field(default=None, description="从工作区装配读取整组选长共用的两条实例位姿")

    @property
    def required(self):
        return ["function", "interface", "manufacturable", "installable", *self.safety_checks]

    @model_validator(mode="after")
    def distinct(self):
        if self.seat_assembly and not self.tap_sources:
            raise ValueError("装配选长需要两件的实测依据")
        if self.seat_assembly and self.seat_assembly.trial:
            if not self.screw_screen or self.seat_assembly.trial.model not in self.tap_sources:
                raise ValueError("量规试装需指定已有候选并提供极限尺寸")
            if any(k.casefold() == "inspection_only" for k in self.safety_checks):
                raise ValueError("inspection_only 仅由试装模式判定")
        pairs = set()
        for source in (self.tap_sources or {}).values():
            seat = source.direct_seat
            if self.seat_assembly:
                if not seat or seat.tap_from_plate_mm is not None:
                    raise ValueError("装配选长需要直接贴合的沉孔件，不能另填手动位姿")
                pairs.add((source.file, source.sha256, source.configuration,
                           seat.file, seat.sha256, seat.configuration, seat.counterbore_feature, seat.tap_feature))
            elif seat and seat.tap_from_plate_mm is None:
                raise ValueError("直接贴合需提供手动位姿和依据，或指定 seat_assembly")
        if len(pairs) > 1:
            raise ValueError("同一装配选长须使用同一零件对、构型和孔组")
        if self.screw_screen:
            items = self.screw_screen.options
            if (not self.tap_sources or len(items) != len(self.tap_sources)
                    or {o.code for o in items} != set(self.tap_sources)):
                raise ValueError("螺钉规格与原生选型候选须逐一对应")
            for option in items:
                seat = self.tap_sources[option.code].direct_seat
                if not seat or seat.length_mm != option.length_mm:
                    raise ValueError("头下长与对应的螺钉规格不一致")
        if self.tap_sources is not None:
            if set(self.tap_sources) != {o.model for o in self.options}:
                raise ValueError("螺纹接口需逐一绑定全部候选")
            if len({v.direct_seat is None for v in self.tap_sources.values()}) != 1:
                raise ValueError("直接贴合选长需覆盖所有候选")
            if any(k.casefold() == "tap_source" for k in self.safety_checks):
                raise ValueError("tap_source 仅由原生回读判定")
        if any(k.casefold() in SelectionOption.model_fields for k in self.safety_checks):
            raise ValueError("safety check conflicts with an option field")
        for keys in [self.required, [o.model for o in self.options]]:
            if len({s.casefold() for s in keys}) != len(keys):
                raise ValueError("duplicate requirement or candidate")
        if any(set(option.checks).difference(self.required) for option in self.options):
            raise ValueError("undeclared check, include it in the shared requirements")
        return self


def _check_tap_source(source, part, plate=None, screen=None, screw=None, pair=None):
    report = dict(file=source.file, expected_sha256=source.sha256, engagement_verified=False,
                  scope="active_wizard_taps", ok=False)
    if not part or part.get("source_sha256") != source.sha256:
        return dict(report, reason="missing_or_stale_readback")
    requested = {h.name for h in source.holes}
    unverified, extra = [], []
    for f in part["features"]:
        if f["type"] != "HoleWzd" or f.get("suppressed"):
            continue
        definition = f.get("hole_definition") or {}
        if definition.get("status") != "read" or not definition.get("type"):
            unverified.append(f["name"])
        elif definition["type"] == "tapped" and f["name"] not in requested:
            extra.append(f["name"])
    wizard = {**part, "features": [f for f in part["features"] if f["type"] == "HoleWzd"]}
    checks = check_hole_callouts(wizard, source)
    if source.direct_seat:
        seat = check_direct_seat(source.direct_seat, plate, part, screen, screw, pair=pair)
        checks.update(direct_seat=seat, ok=checks["ok"] and seat["ok"])
    return {**report, **checks, "source_sha256": part["source_sha256"], "unverified": unverified, "extra": extra,
            "ok": checks["ok"] and not extra and not unverified}


def compare_selection(review: SelectionReview, *, tap_readbacks=None, plate_readbacks=None, installed_pair=None):
    review = SelectionReview.model_validate(review)
    itemized = any(option.costs_minor is not None for option in review.options)
    report = dict(basis=review.basis, cost_basis=review.cost_basis, required=review.required,
                  cost_mode="itemized" if itemized else "declared_total",
                  production_release=False, purchase_authorized=False, evidence_verified=False,
                  assessments=[])
    scores = {}
    screws = {}
    pair = installed_pair if review.seat_assembly else None
    trial = review.seat_assembly.trial if review.seat_assembly else None
    if trial:
        report["required"].append("inspection_only")
    if pair is not None:
        report["seat_assembly"] = dict(**review.seat_assembly.model_dump(), tap=pair.mate.model_dump(mode="json"),
                                       plate=pair.base.model_dump(mode="json"), installed_screw_verified=False)
    if review.screw_screen:
        screws = {o.code: o for o in review.screw_screen.options}
        report["screw_screen"] = review.screw_screen.model_dump(exclude_none=True)
    if review.tap_sources:
        report["required"].append("tap_source")
    for option in review.options:
        failed = [k for k, v in option.checks.items() if v.status == "fail"]
        pending = [k for k in review.required if k not in option.checks or option.checks[k].status == "unknown"]
        native = {}
        if review.tap_sources:
            check = _check_tap_source(review.tap_sources[option.model], (tap_readbacks or {}).get(option.model),
                                      (plate_readbacks or {}).get(option.model), review.screw_screen,
                                      screws.get(option.model), pair)
            native["tap_source"] = check
            if trial:
                pending.append("inspection_only")
                if option.model == trial.model:
                    report["seat_trial"] = plan_seat_trial(trial, pair, review.tap_sources[option.model],
                                                           review.screw_screen, screws[option.model], check)
            if not check["ok"]:
                pending.append("tap_source")
        if option.residual_risk is None:
            pending.append("residual_risk")
        cost = option.total_cost_minor.value if option.total_cost_minor else None
        cost_gaps = ["total_cost_minor"] if cost is None else []
        if itemized:
            items = option.costs_minor.model_dump(exclude_none=True) if option.costs_minor else {}
            cost_gaps = [key for key in SelectionCosts.model_fields if key not in items]
            cost = None if cost_gaps else sum(item["value"] for item in items.values())
        gaps = dict(residual_risk=[k for k in pending if k not in ("manufacturable", "installable")],
                    total_cost_minor=cost_gaps,
                    manufacturing_difficulty=["manufacturable"] if "manufacturable" in pending else [],
                    installation_difficulty=["installable"] if "installable" in pending else [])
        for field in ("manufacturing_difficulty", "installation_difficulty"):
            if getattr(option, field) is None:
                gaps[field].append(field)
        status = "rejected" if failed else "pending" if pending else "eligible"
        report["assessments"].append(dict(**option.model_dump(exclude_none=True), **native, failed=failed, pending=pending,
                                          status=status, evidence_gaps=gaps, compared_cost_minor=cost))
        if status == "eligible":
            scores[option.model] = Priorities(
                option.residual_risk.value,
                cost,
                option.manufacturing_difficulty.value if option.manufacturing_difficulty else None,
                option.installation_difficulty.value if option.installation_difficulty else None)
    return dict(report, **shortlist(scores, cost_field="total_cost_minor"))
