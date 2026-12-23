"""多方案按固定次序比较。"""
from __future__ import annotations

from pydantic import Field, model_validator

from ..selection_order import Priorities, shortlist
from .common import NonNeg, Strict, Text, noted, unique

Rank = int | None


class Option(Strict):
    code: Text
    basis: Text = Field(description="本行评分和价格的来源")
    feasible: bool = Field(strict=True, description="是否已通过功能和安全校核")
    reject_reason: Text | None = None
    residual_risk: int = Field(strict=True, ge=0, le=100, description="遗留风险等级，越小越好")
    total_cost: NonNeg | None = None
    manufacturing_difficulty: int | None = Field(None, strict=True, ge=0, le=100)
    installation_difficulty: int | None = Field(None, strict=True, ge=0, le=100)

    @model_validator(mode="after")
    def reason(self):
        if self.feasible == (self.reject_reason is not None):
            raise ValueError("不可行方案须给 reject_reason，可行方案不给")
        return self


class OptionCompare(Strict):
    cost_scope: Text = Field(description="total_cost 的币种、数量和包含范围，各方案一致")
    options: list[Option] = Field(min_length=2, max_length=64)

    @model_validator(mode="after")
    def names(self):
        unique([o.code for o in self.options], "方案")
        return self


def option_compare(q: OptionCompare) -> dict:
    scores = {o.code: Priorities(o.residual_risk, o.total_cost, o.manufacturing_difficulty,
                                 o.installation_difficulty) for o in q.options if o.feasible}
    out = shortlist(scores, cost_field="total_cost")
    out["rejected"] = {o.code: o.reject_reason for o in q.options if not o.feasible}
    out["cost_scope"] = q.cost_scope
    return noted(out, ["依次比较遗留风险、总成本、制造难度、安装难度，先决出者后项不翻盘", "可行性由调用方判定"],
                 ["评分本身是否客观", "交期、备件和供应风险"])
