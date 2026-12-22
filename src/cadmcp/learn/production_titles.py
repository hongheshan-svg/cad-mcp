"""Read measured production title blocks and compare linked native fields."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path, PureWindowsPath
import unicodedata

from pydantic import Field
import yaml

from ..errors import SPEC_INVALID, CadError
from ..ir.common import Strict
from ..pdf_delivery import MM_PER_POINT, _PDFIUM_LOCK
from .records import compare_mass_field

Box = tuple[float, float, float, float]  # 左、下、右、上，mm（纸张左下角为原点）


class Cell(Strict):
    label: str
    label_box: Box
    value_box: Box


class A4Template(Strict):
    code: Cell
    revision: Cell
    material: Cell
    surface_treatment: Cell
    mass_text: Cell
    name: Cell
    model: Cell


class Mark(Strict):
    label: str
    box: Box


class BilingualTemplate(Strict):
    """按 A4 横向量取；A3 只随图纸右边平移。"""

    marks: list[Mark] = Field(min_length=1)
    material: Box
    surface_treatment: Box
    heat_treatment: Box
    mass_text: Box
    lower_identity: Box
    upper_identity: Box


class QuantityCell(Strict):
    """出图时印单台用量的空格：名称格正上方、同宽。偏移量从空格左下角算起。"""

    name_cell_mm: tuple[float, float]  # 名称格的宽、高
    cell_height_mm: float
    text_x_mm: tuple[float, float, float]  # “单台用量”、数值、pcs
    text_y_mm: float


class TitleBlocks(Strict):
    a4: A4Template | None = None
    bilingual: BilingualTemplate | None = None
    quantity: QuantityCell | None = None
    legacy_properties: tuple[str, ...] = ()  # 旧版 SW 文件里另需补读、可按原值检索的自定义属性名


def _sample(label: str, bottom: int, *, left: int = 180, split: int = 201, right: int = 250) -> Cell:
    return Cell(label=label, label_box=(left, bottom, split-1, bottom+7), value_box=(split, bottom, right, bottom+7))


# 内置版式是编造的示例，不对应任何单位的图框。真实图框写在本机 title_blocks.yaml（见 docs/LEARN.md）。
SAMPLE_A4 = A4Template(
    code=_sample("图号", 42), revision=_sample("版本号", 35), material=_sample("材质", 28),
    surface_treatment=_sample("表面处理", 21), mass_text=_sample("重量", 14),
    name=_sample("名称", 28, left=252, split=267, right=292),
    model=_sample("模型名称", 21, left=252, split=267, right=292))
SAMPLE_QUANTITY = QuantityCell(name_cell_mm=(40, 16), cell_height_mm=14, text_x_mm=(3, 22, 30), text_y_mm=8)
_FIELDS = ("code", "revision", "material", "surface_treatment", "mass_text")
_configured = TitleBlocks()


def configure_title_blocks(path: Path | None) -> None:
    """读本机图框版式；没有该文件时只认内置示例版式。"""
    global _configured
    if path is None or not path.is_file():
        _configured = TitleBlocks()
        return
    try:
        _configured = TitleBlocks.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    except (ValueError, yaml.YAMLError) as exc:
        raise CadError(SPEC_INVALID, f"标题栏版式文件无效：{path}", hint="格式见 docs/LEARN.md") from exc


def a4_template() -> A4Template:
    return _configured.a4 or SAMPLE_A4


def quantity_cell() -> QuantityCell:
    return _configured.quantity or SAMPLE_QUANTITY


def legacy_property_names() -> tuple[str, ...]:
    return _configured.legacy_properties


def title_block_hint(section: str = "a4") -> str:
    return "" if getattr(_configured, section) else "（未配置本机标题栏版式，只认内置示例版式；见 docs/LEARN.md）"


def pending_model_snapshots(checks: list[dict], source_roots: tuple[str, ...]) -> dict[str, set[tuple[int, int]]]:
    """Find the exact inventoried models needed to finish a printed-title comparison."""
    roots = tuple(map(PureWindowsPath, source_roots))
    snapshots: dict[str, set[tuple[int, int]]] = {}
    for check in checks:
        references = check.get("model_references") or ()
        if check.get("status") != "native_model_read_pending" or len(references) != 1:
            continue
        model = PureWindowsPath(references[0])
        source = check.get("source_stats", {}).get("model", {})
        size, mtime = source.get("size"), source.get("mtime")
        if type(size) is not int or type(mtime) is not int or model.suffix.casefold() not in {".sldprt", ".sldasm"}:
            continue
        for root in roots:
            if model.is_relative_to(root):
                key = str(model.relative_to(root)).casefold()
                snapshots.setdefault(key, set()).add((size, mtime))
                break
    return snapshots


def _title_text(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _cell_text(text, bounds) -> str:
    return " ".join(text.get_text_bounded(*(v / MM_PER_POINT for v in bounds)).split())


def read_a4_title_block(pdf: Path) -> dict[str, str] | None:
    """Accept the measured layout only when its labels occur in their own cells."""
    import pypdfium2 as pdfium

    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(pdf)) as document:
        if len(document) != 1:
            return None
        with closing(document[0]) as page, closing(page.get_textpage()) as text:
            return a4_title_cells(page, text)


def a4_title_cells(page, text):
    """Read only the configured A4 template inside the caller's PDF lock."""
    width, height = (value * MM_PER_POINT for value in page.get_size())
    if abs(width - 297) > .5 or abs(height - 210) > .5:
        return None

    cells = [getattr(a4_template(), key) for key in _FIELDS]
    if any(_title_text(_cell_text(text, c.label_box)) != _title_text(c.label) for c in cells):
        return None
    return {key: _cell_text(text, c.value_box) for key, c in zip(_FIELDS, cells)}


def _bilingual_title_cells(cell, expected_code: str) -> dict[str, str] | None:
    template = _configured.bilingual
    if template is None or not expected_code or any(
            _title_text(cell(m.box)) != _title_text(m.label) for m in template.marks):
        return None
    lower, upper = cell(template.lower_identity), cell(template.upper_identity)
    code = expected_code.casefold()
    lower_matches, upper_matches = lower.casefold() == code, upper.casefold() == code
    if lower_matches == upper_matches:
        return None
    return {"code": lower if lower_matches else upper, "title": upper if lower_matches else lower,
            "code_cell": "lower" if lower_matches else "upper", "revision": "",
            **{key: cell(getattr(template, key))
               for key in ("material", "surface_treatment", "heat_treatment", "mass_text")}}


def read_bilingual_title_block(pdf: Path, expected_code: str) -> dict[str, str] | None:
    """Read the configured A3/A4 bilingual layout, which has no separate revision cell."""
    import pypdfium2 as pdfium

    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(pdf)) as document:
        if len(document) != 1:
            return None
        with closing(document[0]) as page, closing(page.get_textpage()) as text:
            width, height = (value * MM_PER_POINT for value in page.get_size())
            for sheet, nominal_width, nominal_height in (("A4", 297, 210), ("A3", 420, 297)):
                if abs(width - nominal_width) > .5 or abs(height - nominal_height) > .5:
                    continue
                offset = width - 297

                def cell(bounds):
                    left, bottom, right, top = bounds
                    return _cell_text(text, (left + offset, bottom, right + offset, top))

                fields = _bilingual_title_cells(cell, expected_code)
                if fields is not None:
                    return {**fields, "sheet": sheet}
            return None


def compare_a4_title_block(drawing: dict, model: dict, printed: dict) -> dict:
    """Compare only the model fields explicitly linked from the native drawing."""
    props = model.get("properties", {})
    names = {"code": "图号", "revision": "版本"}
    identity = {field: props.get(key, "").strip() for field, key in names.items()}
    detail = {"printed": printed, "model_identity": identity}
    if model.get("read_level") == "saved_index" or not model:
        return {"status": "native_model_read_pending", **detail}
    drawing_props = drawing.get("properties", {})
    if any(drawing_props.get(key, "").casefold() != f'$prpsheet:"{key}"' for key in names.values()):
        return {"status": "unconfirmed_title_property_links", **detail}
    if not all(identity.values()) or not all(printed.get(key) for key in names):
        return {"status": "missing_title_identity", **detail}
    if printed["code"].casefold() != identity["code"].casefold():
        return {"status": "drawing_code_mismatch", **detail}
    if printed["revision"].casefold() != identity["revision"].casefold():
        return {"status": "drawing_revision_mismatch", **detail}

    purchase = {key: printed[key] for key in ("material", "surface_treatment", "mass_text")}
    native = {"material": (model.get("material") or "").strip(), "surface_treatment": props.get("表面处理", "").strip(),
              "mass_kg": model.get("mass_kg")}
    issues = []
    for field in ("material", "surface_treatment"):
        actual, expected = _title_text(purchase[field]), _title_text(native[field])
        if actual != expected:
            issues.append({"field": field, "reason": "different_text" if actual and expected else "value_missing_on_one_side"})
    mass = compare_mass_field(purchase["mass_text"], native["mass_kg"], native_resolution_kg=.0001)
    if mass["status"] != "consistent_with_rounding":
        issues.append({"field": "mass", "reason": mass["status"]})
    return {"status": "compared_title_blocks", **identity, "purchase": purchase, "native": native,
            "mass_check": mass, "review_items": issues}
