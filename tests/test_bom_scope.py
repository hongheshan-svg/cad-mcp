import anyio
import pytest

from cadmcp.bom_scope import check_bom_scope
from cadmcp.gateway.server import init


def case(code="DEMO-FIT-X9", title="示例接头"):
    expected = dict(
        Port=dict(role="buy", part_no="DEMO-FIT-X9", title="示例接头", basis="示例清单甲",
                  instances=["P1", "P2"], order=dict(basis="示例清单甲", vendor="示例供应商", quantity=9,
                                                    machine_paths=[f"{unit}/{port}" for unit in ("甲", "乙", "丙")
                                                                   for port in ("P1", "P2")])),
        Jaw=dict(role="make", part_no="DEMO-JAW-K", title="示例夹块", material="AL7075",
                 instances=["J1", "J2"], basis="示例清单乙"),
        Tip=dict(role="trial", part_no="TEST-TIP", title="试块", material="45#", instances=["T"], basis="study"))
    rows = [["3", "DEMO-JAW-K", "示例夹块", "2", "AL7075", ""], ["1", code, title, "2", "待核", ""],
            ["2", "TEST-TIP", "试块", "1", "45#", ""], ["序号", "代号", "名称", "数量", "材料", "备注"]]
    fields = ("item", "part_no", "title", "qty", "material")
    cells = [dict(item=row[0], field=field, expected=value, printed=value, status="verified", header=False)
             for row in rows[:-1] for field, value in zip(fields, row[:5], strict=True)]
    balloons = [dict(item=n, occurrences=[path]) for n, path in [("1", "P2"), ("2", "T"), ("3", "J1")]]
    digests = {"Head.SLDDRW": "a"*64, "Head.SLDASM": "b"*64}
    native = dict(status="verified", dangling=0, native_sha256=digests, external_native_sha256={},
                  native_bom=dict(tables=[dict(cells=rows)], balloons=balloons))
    pdf = dict(status="verified", sha256="c"*64, drawing_file="Head.SLDDRW", native_sha256=digests.copy(),
               external_native_sha256={}, bom_print_checks=[dict(status="clear", content=dict(cells=cells))])
    return dict(basis="example", drawing="Head", pdf_sha256="c"*64, expected=expected,
                observed={"P1": "Port", "P2": "Port", "J1": "Jaw", "J2": "Jaw", "T": "Tip"},
                review=dict(name="Head", file="Head.SLDDRW", native=native, pdf=pdf))


def test_same_error_in_native_and_pdf_and_spare_quantity():
    report = check_bom_scope(case("示例接头", "示例接头 DEMO-FIT-X9"))
    assert [issue["reason"] for issue in report["issues"]] == [
        "part_no", "title", "material_unconfirmed", "unexplained_quantity"]
    line, = report["purchased"]
    assert (line["sheet_qty"], line["installed"], line["ordered"], line["difference"]) == (2, 6, 9, 3)
    assert report["trial_exclusions"] == ["Tip"]
    assert report["status"] == "hold" and not report["production_release"]


def test_substituted_occurrence_without_quantity_change():
    request = case()
    request["observed"]["P3"] = request["observed"].pop("P1")
    issues = check_bom_scope(request)["issues"]
    assert any(i["reason"] == "instances" and i["actual"] == ["P2", "P3"] for i in issues)


@pytest.mark.parametrize("failure", [
    "file", "hash", "different", "pending", "external", "dangling", "mismatch", "missing", "duplicate_cell",
    "unbound", "unknown", "duplicate_number", "duplicate_instance", "double_count", "trial_order",
])
def test_cannot_certify_inconsistent_inputs(failure):
    request = case()
    row = request["review"]
    pdf, native = row["pdf"], row["native"]
    cells = pdf["bom_print_checks"][0]["content"]["cells"]
    balloons = native["native_bom"]["balloons"]
    port = request["expected"]["Port"]
    if failure == "file":
        row["file"] = "Other.SLDDRW"
    elif failure == "hash":
        pdf["sha256"] = "d"*64
    elif failure == "different":
        pdf["native_sha256"]["Head.SLDDRW"] = "e"*64
    elif failure == "pending":
        native["status"] = "failed"
    elif failure == "external":
        native["external_native_sha256"]["port"] = "e"*64
    elif failure == "dangling":
        native["dangling"] = 1
    elif failure == "mismatch":
        cells[0]["printed"] = "99"
    elif failure == "missing":
        cells.pop()
    elif failure == "duplicate_cell":
        cells.append(cells[0])
    elif failure == "unbound":
        balloons.pop()
    elif failure == "unknown":
        balloons[0]["occurrences"] = ["P3"]
    elif failure == "duplicate_number":
        request["expected"]["Tip"]["part_no"] = "demo-fit-x9"
    elif failure == "duplicate_instance":
        port["instances"].append("T")
    elif failure == "double_count":
        port["order"]["machine_paths"].append("甲/P1")
    else:
        request["expected"]["Tip"]["order"] = port["order"]
    with pytest.raises(ValueError):
        check_bom_scope(request)


def test_check_sheet_tool(svc):
    server = init(svc)

    async def run():
        result = await server.call_tool("cad_check_bom_scope", {"request": case()})
        return result.structured_content

    response = anyio.run(run)
    assert response["ok"] and response["issues"] == check_bom_scope(case())["issues"]
    assert not response["production_release"]
