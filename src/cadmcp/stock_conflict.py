"""Traceable review of round stock descriptions against a finished section."""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Annotated

from pydantic import ConfigDict, Field, model_validator

from .ir.common import Strict
from .slot_layout import Allowance, Length

_Text = Annotated[str, Field(strict=True, max_length=8192)]


class StockCheck(Strict):
    """Diameters must describe the same feature at one finished axial section."""

    model_config = ConfigDict(revalidate_instances="always", allow_inf_nan=False)
    title: _Text
    requirements: _Text
    outer_mm: Length | None = None
    inner_mm: Allowance | None = Field(default=None, description="明确实心填 0，未知留空")
    basis: _Text | None = None

    @model_validator(mode="after")
    def validate_section(self):
        if self.inner_mm is not None and (
            self.outer_mm is None or self.inner_mm >= self.outer_mm
        ):
            raise ValueError("内径证据须配同截面且更大的外径")
        if self.outer_mm is not None and not (self.basis and self.basis.strip()):
            raise ValueError("实测直径须提供来源与截面依据")
        return self


_CLAUSE = re.compile(r"[^，,。；;！!\n\r]+")
_FORM = re.compile(
    r"(?P<tube>圆管|无缝管|钢管|铝管|不锈钢管|空心管|管材|\b(?:tube|pipe)\b)"
    r"|(?P<bar>圆棒|圆钢(?!管)|实棒|实心棒|实心圆杆|棒料|棒材|\b(?:round|solid)\s+bar\b)", re.I
)
_NEG = re.compile(r"不(?!锈)|禁止|无须|未用|未采用|未选|排除|并非|非(?!标)|严禁|禁用|应避免|\b(?:no|not|without)\b", re.I)
_UNCLEAR = re.compile(r"或|可选|可用|备选|待核|待确认|待选|任选|替代|待定|假设|示例|参考|改为|改用|[?？/]|\bor\b", re.I)
_PROCESS = re.compile(r"(?:钻|镗|车|加工|扩|铰|掏|拉削).{0,12}(?:孔|空|内径)|(?:孔|内径).{0,6}(?:钻|镗|车|加工)|\b(?:drill|bore|boring)\b", re.I)
_COUNT = re.compile(r"(?<![\d.])(?:数量\s*[:：]?\s*([0-9]{1,6})(?![\d.])|([0-9]{1,6})\s*(?:根|件|支|条|pcs\b))", re.I)
_GRADE = re.compile(
    r"(?<![A-Za-z0-9])(?:Q(?:235|345|355)[A-E]?|(?:SUS|AISI)\s*(?:304|316)L?|"
    r"(?:304|316)L?(?=\s*不锈钢)|(?:20|45)#|(?:AL)?6061(?:-T6)?)(?![A-Za-z0-9])", re.I
)
_RAW = re.compile(r"毛坯|原料|原材|下料|坯料|采购|\bstock\b", re.I)
_FINISHED = re.compile(r"成品|加工后|最终截面|\bfinished\b", re.I)
_DIAM = re.compile(
    r"(?P<kind>外径|内径|直径|[φø⌀]|\bOD\b|\bID\b)\s*[:：=]?\s*[φø⌀]?\s*"
    r"(?P<number>[0-9]{1,8}(?:\.[0-9]{1,6})?)(?![0-9.])\s*"
    r"(?P<unit>毫米|厘米|英寸|米|mm|cm|inches|inch|in|m|[″\"])?", re.I
)
_SCALE = {"mm": "1", "毫米": "1", "cm": "10", "厘米": "10", "m": "1000", "米": "1000",
          "in": "25.4", "inch": "25.4", "inches": "25.4", "英寸": "25.4", "″": "25.4", '"': "25.4"}


def _diameters(clause):
    result = []
    for m in _DIAM.finditer(clause):
        unit = (m["unit"] or "").lower()
        number = Decimal(m["number"])
        # Never infer units from the CAD model. A count or grade lacks a diameter tag.
        suffix = clause[m.end():]
        value = None
        if unit in _SCALE and number > 0 and not re.match(r"[a-zA-Z/]", suffix):
            value = float(number * Decimal(_SCALE[unit]))
        kind = {"内径": "inner", "id": "inner", "外径": "outer", "od": "outer"}
        result.append(dict(raw=m[0].strip(), kind=kind.get(m["kind"].lower(), "unspecified"),
                           mm=value, unit=unit or None))
    return result


def check_stock(check: StockCheck) -> dict:
    """Identify review questions without inferring a manufacturing process."""
    check = StockCheck.model_validate(check)
    evidence, findings = [], []

    def add(code, message, refs):
        findings.append(dict(code=code, message=message, evidence_ids=[e["id"] for e in refs]))

    for field in ("title", "requirements"):
        for match in _CLAUSE.finditer(getattr(check, field)):
            text = match[0]
            forms = sorted({m.lastgroup for m in _FORM.finditer(text)})
            process = bool(_PROCESS.search(text))
            if not forms and not process and not (_RAW.search(text) or _FINISHED.search(text)):
                continue
            quantities = [int(m[1] or m[2]) for m in _COUNT.finditer(text)]
            grades = [m[0] for m in _GRADE.finditer(text)]
            polarity = "affirmed"
            if _NEG.search(text):
                polarity = "negation_present"
            elif _UNCLEAR.search(text) or len(forms) > 1 or 0 in quantities:
                polarity = "ambiguous"
            raw, finished = bool(_RAW.search(text)), bool(_FINISHED.search(text))
            role = "unspecified" if raw == finished else ("raw" if raw else "finished")
            evidence.append(dict(id=len(evidence), field=field, start=match.start(), end=match.end(),
                                 text=text, forms=forms, role=role, polarity=polarity,
                                 machining=process, diameters=_diameters(text),
                                 quantity_tokens=quantities, grade_tokens=grades))

    active = [e for e in evidence if e["polarity"] == "affirmed" and e["forms"]]
    unclear = [e for e in evidence if e["polarity"] != "affirmed"]
    machining = [e for e in evidence if e["machining"] and e["polarity"] == "affirmed"]
    if unclear:
        add("wording_review", "含否定、选择或多种用料，请核对适用部位和最终要求", unclear)
    if len({e["field"] for e in active}) != 2:
        add("stock_scope_unconfirmed", "两栏缺少可直接对应的圆管或棒料说明", active)
    if len(active) == 2 and active[0]["field"] != active[1]["field"]:
        left, right = active
        for key, code, label in (("grade_tokens", "grade_review", "材料牌号"),
                                 ("quantity_tokens", "quantity_review", "数量")):
            if len(left[key]) == len(right[key]) == 1:
                a, b = (re.sub(r"\s+", "", str(item[key][0])).upper() for item in (left, right))
                if a != b:
                    add(code, f"两栏{label}写法不同，请核对标准、用料部位和计量口径", active)
    forms = {e["forms"][0] for e in active}
    if len(forms) > 1:
        roles = {e["role"] for e in active}
        if machining or len(roles) > 1 or "raw" in roles:
            add("stock_process_review", "核实棒料加工成空心件的工序及毛坯与成品的对应关系",
                active + [e for e in machining if e not in active])
        elif len(active) == 2 and active[0]["field"] != active[1]["field"]:
            add("stock_form_conflict", "标题与技术要求分别描述圆管和棒料，核实是否同一部位、同一工序", active)
        else:
            add("stock_scope_review", "出现多种用料，核对各零件和工序归属", active)

    if check.outer_mm is not None:
        inner = check.inner_mm
        section = "unknown" if inner is None else ("solid" if inner == 0 else "hollow")
        model = dict(id=len(evidence), field="section", basis=check.basis, section=section,
                     outer_mm=check.outer_mm, inner_mm=inner,
                     wall_mm=(check.outer_mm-inner)/2 if inner else None)
        evidence.append(model)
        for e in active:
            if e["role"] == "raw":
                continue
            if ((section == "hollow" and "bar" in e["forms"])
                    or (section == "solid" and "tube" in e["forms"])):
                add("section_review", "核对实测截面与用料描述的关系，局部截面无法确定毛坯", [e, model])
            dims = e["diameters"]
            if e["role"] == "finished" and len(dims) == 1:
                dim = dims[0]
                value = {"inner": inner, "outer": check.outer_mm}.get(dim["kind"])
                if value is not None and dim["mm"] is not None and value != dim["mm"]:
                    add("diameter_review", "成品直径与实测值不同，请核对公差、单位和截面", [e, model])
    return dict(inputs=check.model_dump(), status="review_required", release_allowed=False, evidence=evidence,
                findings=findings, issues=[f["message"] for f in findings],
                pending=["核实零件、部位、材料牌号与数量", "复核毛坯、加工工序、尺寸单位及成品公差"])


def drawing_findings(material: str, notes: list[str]) -> list[dict]:
    """Avoid unrelated checks for plates, assemblies and single-source mentions."""
    if not material or not _FORM.search(material):
        return []
    text = "\n".join(notes)
    if not _FORM.search(text):
        return []
    if max(len(text), len(material)) > 8192:
        return [dict(rule="D030", severity="warning", message="圆料说明过长，请分项核对毛坯和工序")]
    report = check_stock(StockCheck(title=material, requirements=text))
    return [dict(rule="D030", severity="warning", message=item["message"],
                 fix="按部位核对毛坯、成品截面及加工工序，未确认前不合并选料",
                 code=item["code"], evidence=[report["evidence"][i] for i in item["evidence_ids"]])
            for item in report["findings"]
            if item["code"] in ("stock_form_conflict", "stock_process_review", "stock_scope_review",
                                "grade_review", "quantity_review", "wording_review")]
