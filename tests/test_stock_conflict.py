import pytest
from pydantic import ValidationError

from cadmcp.stock_conflict import StockCheck, check_stock


def report(title, requirements, **kwargs):
    result = check_stock(StockCheck(title=title, requirements=requirements, **kwargs))
    assert result["status"] == "review_required"
    assert result["release_allowed"] is False and result["pending"]
    for item in result["evidence"]:
        if item["field"] != "section":
            text = result["inputs"][item["field"]]
            assert text[item["start"]:item["end"]] == item["text"]
    return result, {f["code"] for f in result["findings"]}


def test_trace_title_and_note_with_annular_section():
    result, codes = report("34不锈钢圆管", "清理毛边。此件用直径34不锈钢圆棒拼焊",
                           outer_mm=34, inner_mm=27, basis="section A")
    assert "stock_form_conflict" in codes
    assert result["findings"][0]["evidence_ids"] == [0, 1]
    assert result["evidence"][-1]["wall_mm"] == 3.5
    assert result["evidence"][1]["diameters"][0]["mm"] is None


@pytest.mark.parametrize("text", ["毛坯圆棒", "实棒钻通孔", "圆棒，后加工内孔"])
def test_machining_and_raw_descriptions_need_review(text):
    _, codes = report("成品圆管", text, outer_mm=30, inner_mm=16, basis="radial cut")
    assert "stock_form_conflict" not in codes
    assert "stock_process_review" in codes


@pytest.mark.parametrize("text", ["禁止圆棒", "不用棒料", "不得使用圆棒", "棒料或管材",
                                  "圆棒数量0", "圆棒待定", "圆棒？", "圆棒改为圆管", "不锈钢管"])
def test_ambiguous_or_negated_forms(text):
    _, codes = report("圆管", text)
    assert "stock_form_conflict" not in codes


def test_counts_and_material_are_not_diameters():
    result, codes = report("304不锈钢圆管 2根", "Q235A 钢管3件")
    assert [e["quantity_tokens"] for e in result["evidence"]] == [[2], [3]]
    assert [e["grade_tokens"] for e in result["evidence"]] == [["304"], ["Q235A"]]
    assert codes == {"grade_review", "quantity_review"}
    assert all(not e["diameters"] for e in result["evidence"])


@pytest.mark.parametrize("dim", ["外径2.54cm", "外径25.4 毫米", "外径1英寸", "外径0.0254m"])
def test_explicit_unit_conversion(dim):
    _, codes = report("成品圆管" + dim, "钢管", outer_mm=25.4, basis="A")
    assert "diameter_review" not in codes
    _, codes = report("成品圆管" + dim, "钢管", outer_mm=26, basis="A")
    assert "diameter_review" in codes


def test_unknown_section_never_treated_as_solid():
    _, codes = report("圆管", "", outer_mm=10, basis="outer")
    assert "stock_scope_unconfirmed" in codes and "section_review" not in codes
    _, codes = report("圆管", "", outer_mm=10, inner_mm=0, basis="cut")
    assert "section_review" in codes


@pytest.mark.parametrize("kwargs", [dict(outer_mm=12), dict(inner_mm=5), dict(outer_mm=True),
                                     dict(outer_mm=4, inner_mm=4, basis="cut"),
                                     dict(outer_mm=float("nan"), basis="cut")])
def test_reject_untraceable_or_invalid_input(kwargs):
    with pytest.raises(ValidationError):
        report("管材", "", **kwargs)


def test_same_grade_different_spacing_and_multiple_quantities():
    _, codes = report("SUS 304 圆管 2根", "sus304 钢管 2根")
    assert not codes
    _, codes = report("圆管 2根", "圆棒毛坯 1根加工为2件")
    assert "quantity_review" not in codes and "stock_process_review" in codes
