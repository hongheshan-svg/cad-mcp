"""Compare an ECN quantity delta with each saved configuration, keeping trials separate."""
from collections import Counter
from typing import Annotated, Literal

from pydantic import Field

from .change_notice import ChangeNotice, _parse
from .drawing_delivery import Digest, Label
from .drawing_scope import spec_digest
from .ir.common import Strict

Count = Annotated[int, Field(strict=True, ge=0, le=1_000_000)]


class ChangeBinding(Strict):
    row: int = Field(strict=True, gt=0)
    model: Label
    before: Count | None = Field(description="与变更行同一范围的原数量，未知传 null")
    basis: Label


class ConfigurationCounts(Strict):
    configuration: Label
    origin: Literal["saved", "trial"]
    assembly_sha256: Digest
    evidence: Label
    active: dict[Label, Count | None] = Field(max_length=4096,
        description="仅列所核型号。已确认未启用填 0，未读取或不确定留空。按实例统计，不按文件数。")


class ConfigurationStudy(Strict):
    notice: ChangeNotice
    assembly: Label
    assembly_sha256: Digest
    scope: Label = Field(description="同一台套范围及构型清单依据，变更单增退量须适用于该范围")
    configurations: list[Label] = Field(min_length=1, max_length=128)
    bindings: list[ChangeBinding] = Field(min_length=1, max_length=4096)
    readings: list[ConfigurationCounts] = Field(min_length=1, max_length=256)


def reconcile(q: ConfigurationStudy):
    lines = _parse(q.notice)
    binding = {b.row: b for b in q.bindings}
    if len(binding) != len(q.bindings) or binding.keys() != {line["row"] for line in lines}:
        raise ValueError("bind each change line exactly once")
    models = {b.model for b in q.bindings}
    if (len({k.casefold() for k in models}) != len(lines)
            or len({k.casefold() for k in q.configurations}) != len(q.configurations)):
        raise ValueError("ambiguous model or configuration, split the study by revision")
    repeated = Counter(line["number"].casefold() for line in lines)
    review = []
    for line in lines:
        b = binding[line["row"]]
        retire = line["role"] == "retire_or_stock"
        delta = line["quantity"] * (-1 if retire else 1)
        after = None if b.before is None else b.before + delta
        reasons = []
        if line["number"] != b.model:
            reasons.append("model_alias")
        if repeated[line["number"].casefold()] > 1:
            reasons.append("ambiguous_notice_number")
        if after is None:
            reasons.append("unknown_baseline")
        elif after < 0:
            reasons.append("retirement_exceeds_baseline")
            after = None
        if line["role"] == "unclassified":
            reasons.append("unclassified")
        if reasons:
            review.append(dict(row=b.row, reasons=reasons))
        line.update(model=b.model, basis=b.basis, before=b.before, delta=delta, expected=after)
    saved, trials = {}, []
    for reading in q.readings:
        name = reading.configuration
        if (name not in q.configurations or reading.assembly_sha256 != q.assembly_sha256
                or reading.active.keys() - models):
            raise ValueError("configuration, assembly version or model outside the registered study")
        missing, changed, both = [], [], set()
        for line in lines:
            count = reading.active.get(line["model"])
            expected = line["expected"]
            if count:
                both.add("add" if line["delta"] > 0 else "retire")
            if count is None or expected is None:
                missing.append(line["row"])
            elif count != expected:
                changed.append(dict(row=line["row"], model=line["model"], expected=expected,
                                    active=count, difference=count-expected))
        report = dict(configuration=name, origin=reading.origin, evidence=reading.evidence,
                      active=reading.active, unknown_rows=missing, differences=changed,
                      both_groups_active=len(both) == 2, counts_match=not missing and not changed)
        if reading.origin == "trial":
            trials.append(report)
        elif name in saved:
            raise ValueError("duplicate saved configuration reading")
        else:
            saved[name] = report
    absent = [name for name in q.configurations if name not in saved]
    return dict(status="hold", input_sha256=spec_digest(q.model_dump(mode="json")),
                assembly=q.assembly, assembly_sha256=q.assembly_sha256, scope=q.scope,
                notice_sha256=spec_digest(q.notice.model_dump(mode="json")),
                lines=lines, review=review, saved=[saved[k] for k in q.configurations if k in saved],
                missing_configurations=absent, trials=trials,
                saved_count_candidates=[k for k in q.configurations if k in saved and saved[k]["counts_match"]],
                effectivity_verified=False, procurement_verified=False, production_release=False,
                pending=["scope_and_identity", "configuration_effectivity", "physical_fit", "stock_and_signoff"])
