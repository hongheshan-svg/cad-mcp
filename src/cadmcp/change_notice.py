"""Map an engineering change notice to review drawings, without inferring substitutions."""
from collections import Counter
from typing import Annotated

from pydantic import Field, StrictFloat, StrictInt

from .drawing_delivery import Label
from .drawing_scope import spec_digest
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict

_COLUMNS = ["序号", "产品编码", "产品名称", "图纸编号/规格型号", "版本/品牌", "单位", "需求数量", "零件类型", "备注"]
_ADD = "设计变更新增物料"
_RETIRE = "设计变更后取消或入库做库存物料"
_CATEGORIES = {"机加件": "machined", "钣金件": "sheet_metal", "焊接件": "weldment", "铸件": "casting"}
_Row = tuple[Annotated[int, Field(strict=True, gt=0)], list[str | StrictInt | StrictFloat | None]]


class ChangeModel(Strict):
    part: PartSpec
    revision: Label
    project: Label
    basis: Label


class ChangeNotice(Strict):
    project: Label
    basis: Label
    sheet: Label
    rows: list[_Row] = Field(min_length=3, max_length=4096,
                            description="工作表原行号与 A 至 J 列原值。空格保留，空单元格传 null。")


def _text(cell):
    return str(cell).strip() if cell is not None else ""


def _parse(notice):
    section = None
    project = None
    lines = []
    previous = 0
    for index, cells in notice.rows:
        if index <= previous or len(cells) != 10 or any(type(v) is bool for v in cells):
            raise ValueError("expected ordered worksheet rows with ten cells each")
        if section in ("add", "retire") and index != previous + 1 and not _text(cells[0]).startswith("制表"):
            raise ValueError("missing row in change notice")
        previous = index
        first, serial, code, title, number, version, unit, _, category, note = map(_text, cells)
        if first == "项目编号":
            if project is not None or section or number != notice.project:
                raise ValueError("missing or conflicting project identity")
            project = number
        elif first in (_ADD, _RETIRE):
            if (not project or [_text(v) for v in cells[1:]] != _COLUMNS
                    or section != (None if first == _ADD else "add")):
                raise ValueError("unexpected change notice header or section order")
            section = "add" if first == _ADD else "retire"
        elif section:
            if first.startswith("制表") and section == "retire" and not any(map(_text, cells[1:])):
                section = "end"
                continue
            if first or section == "end":
                raise ValueError(f"unexpected section or trailing data at row {index}")
            if not any(map(_text, cells[2:])):
                continue  # Blank template rows can contain a preprinted serial number.
            qty = cells[7]
            if (not all(isinstance(cells[k], str) for k in (3, 4, 5, 6, 8))
                    or not title or not number or not version or not category or unit.upper() != "PCS"
                    or type(qty) not in (int, float) or not 0 < qty <= 1_000_000 or int(qty) != qty):
                raise ValueError(f"invalid item, version, unit or quantity at row {index}")
            role = "retire_or_stock" if section == "retire" else (
                "make" if category in _CATEGORIES else "buy" if category in ("标准件", "外购件") else "unclassified")
            lines.append(dict(row=index, serial=serial, code=code, title=title, number=number,
                              revision_or_brand=version, quantity=int(qty), category=category, note=note, role=role))
    if section not in ("retire", "end") or not lines:
        raise ValueError("expected additions and cancellation headers and at least one material row")
    return lines


def plan_changes(notice: ChangeNotice, templates, parts=()):
    """Bind only exact, current make lines. No row position or filename substitutions."""
    lines = _parse(notice)
    jobs, issues, checks = [], [], []
    models = {}
    for part, drawing in templates:
        key = part.part_no.strip().casefold()
        if not key or key in models or part.name != drawing.model:
            raise ValueError("expected one drawing template per distinct part number")
        models[key] = (part, drawing)
    for model in parts:
        key = model.part.part_no.strip().casefold()
        if not key or key in models:
            raise ValueError("missing or duplicate model number")
        models[key] = (model.part, model)
    counts = Counter(line["number"].casefold() for line in lines)
    for line in lines:
        key = line["number"].casefold()
        reasons = []
        if counts[key] > 1:
            reasons.append("repeated_number_or_disposition")
        if not line["serial"]:
            checks.append(dict(row=line["row"], reason="missing_serial"))
        if line["note"]:
            checks.append(dict(row=line["row"], reason="review_note", note=line["note"]))
        if line["role"] == "unclassified":
            reasons.append("unknown_category")
        if line["role"] == "make":
            pair = models.pop(key, None)
            if not pair:
                reasons.append("missing_template")
            else:
                part, drawing = pair
                if isinstance(drawing, ChangeModel):
                    line["model_basis"] = drawing.basis
                    drawing = DrawingSpec(model=part.name, surface_finish=None, general_tolerance="",
                                          general_geometric_tolerance=None,
                                          notes=["变更试画，禁止投产。", "材料、加工要求、公差及安装条件待复核。"],
                                          title_block=dict(Project=drawing.project, revision=drawing.revision,
                                                           Quantity=str(line["quantity"]), designer="AI"))
                block = drawing.title_block
                for field, actual, expected in (
                        ("part_no", part.part_no, line["number"]), ("title", part.title, line["title"]),
                        ("category", part.category, _CATEGORIES[line["category"]]),
                        ("project", block.get("Project"), notice.project),
                        ("revision", block.get("revision"), line["revision_or_brand"]),
                        ("quantity", block.get("Quantity"), str(line["quantity"]))):
                    if actual != expected:
                        reasons.append(field + "_difference")
                if not reasons:
                    job = dict(part=part.model_dump(mode="json"), drawing=drawing.for_ai().model_dump(mode="json"))
                    line["job_sha256"] = spec_digest(job)
                    jobs.append(job)
        if reasons:
            issues.append(dict(row=line["row"], reasons=reasons))
    if models:
        issues.append(dict(unassigned_templates=sorted(models)))
    return dict(status="hold", production_release=False, source_verified=False, notice_sha256=spec_digest(
        notice.model_dump(mode="json")), project=notice.project, basis=notice.basis, sheet=notice.sheet,
        lines=lines, issues=issues, review=checks, trials=jobs)
