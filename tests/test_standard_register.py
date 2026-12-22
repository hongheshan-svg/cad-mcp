import pytest

from cadmcp.standard_register import reconcile


def _register(*codes):
    rows = [[2, ["产品名称", "规格型号", "品牌", "单位", "需求数量", "零件类型", "备注"]]]
    for n, code in enumerate(codes, 3):
        rows.append([n, ["Valve", code, "Supplier", "pcs", 2, "标准件", None]])
    return [dict(file="orders", sheets=[dict(name="stock", rows=rows)])]


def _check(books, *files):
    jobs = {str(i): dict(model="folder/"+name, is_root=False, instances=2, purchase=[])
            for i, name in enumerate(files)}
    data = dict(jobs=jobs, summary={})
    reconcile(data, books, "orders", "stock", 2)
    return data


def test_full_part_numbers_only_and_no_assembly_double_count():
    data = _check(_register("R5", "R50", "R50(E=2)"),
                  "Valve R50.SLDASM", "Valve R50(E=2).SLDPRT", "Other R5.SLDPRT")
    missing, assembly, rail = data["standard_parts"]
    assert missing["issues"] == ["no_active_match"]
    assert assembly["active_count"] == rail["active_count"] == 2
    assert assembly["matches"][0]["job"] != rail["matches"][0]["job"]
    assert "standard_evidence" not in data["jobs"]["2"]
    assert not data["summary"]["standard_parts"]["purchase_authorized"]


def test_bundled_accessory_is_not_a_count_even_with_separate_model():
    data = _check(_register("V1", "S1"), "Valve V1+S1.SLDPRT", "S1.SLDPRT")
    main, sensor = data["standard_parts"]
    assert main["active_count"] == 2 and main["issues"] == ["bundle_scope"]
    assert sensor["active_count"] is None and sensor["host_instances"] == 2
    assert sensor["issues"] == ["accessory_count_unknown"]
    assert len(data["jobs"]["0"]["standard_evidence"]) == 2
    data = _check(_register("V1", "V1+S1"), "Valve V1+S1.SLDPRT")
    assert all(r["active_count"] is None for r in data["standard_parts"])


def test_units_duplicates_remarks_and_no_silent_order_correction():
    source = _register("A", "A", "B", "C")
    rows = source[0]["sheets"][0]["rows"]
    rows[3][1][3] = "套"
    rows[4][1][4:] = [4, "标准件", "spare"]
    a, b, kit, extra = _check(source, "A.SLDPRT", "B.SLDASM", "C.SLDPRT")["standard_parts"]
    assert a["active_count"] is b["active_count"] is kit["active_count"] is None
    assert extra["order_minus_active"] == 2 and extra["quantity"] == 4
    assert extra["has_note"] and extra["issues"] == ["quantity_difference"]
    assert not extra["purchase_authorized"] and not extra["selection_verified"]


@pytest.mark.parametrize("bad", [0, -1, 1.2, "2", True, None])
def test_reject_invalid_values(bad):
    source = _register("A")
    source[0]["sheets"][0]["rows"][1][1][4] = bad
    with pytest.raises(ValueError):
        _check(source, "A.SLDPRT")
