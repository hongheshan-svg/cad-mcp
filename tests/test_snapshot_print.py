import pytest

from cadmcp.snapshot_print import verify_print


def evidence():
    row = dict(item=1, part_no="P1", title="Clamp plate", qty=2, material="Steel")
    cells = [dict(header=False, item="1", field=key, status="verified", printed=str(value), expected=str(value))
             for key, value in row.items()]
    cells[2].update(printed="Clamp\nplate", line_wrap={"text": "Clamp plate"})
    row.update(instances=["a", "b"], occurrences=["P-1", "P-2"], balloon_targets=[dict(occurrences=["P-1"])])
    pin = dict(instances=["b", "a"], occurrences=["P-2", "P-1"], balloon_owner="P-1", printed_tip_error_mm=.07)
    return dict(rows=[row]), dict(bom_print_checks=[dict(status="clear", page=1, content=dict(cells=cells))],
        pinned_bom_checks={"1": pin}, assembly_configuration="Shown", sha256="a"*64)


def test_wrapped_title_and_paired_permutation():
    assert verify_print(*evidence()) == dict(pdf_sha256="a"*64, configuration="Shown",
                                            verified_cells=5, max_tip_error_mm=.07)


@pytest.mark.parametrize("fault", ["pairing", "unmeasured", "wrong_wrap", "missing_pin", "outside", "overwritten"])
def test_print_disagrees_with_reopened_table(fault):
    proof, printout = evidence()
    table, = printout["bom_print_checks"]
    cells = table["content"]["cells"]
    if fault == "pairing":
        printout["pinned_bom_checks"]["1"]["instances"].reverse()
    elif fault == "unmeasured":
        cells[1]["status"] = "unmeasured"
    elif fault == "wrong_wrap":
        cells[2]["line_wrap"]["text"] = "Clamp"
    elif fault == "missing_pin":
        printout["pinned_bom_checks"].clear()
    elif fault == "outside":
        table["status"] = "off_sheet"
    else:
        cells[3]["expected"] = "1"
    with pytest.raises(ValueError):
        verify_print(proof, printout)
