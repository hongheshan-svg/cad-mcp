from copy import deepcopy

import anyio
import pytest
from pydantic import ValidationError
from test_screw_readback import check, data

from cadmcp.gateway.server import init
import retired_entries as retired


def purchase():
    req = data()
    line = dict(workbook_sha256="a"*64, sheet="List", row=12, title="内六角圆柱头螺钉",
                specification="M4×10", unit="pcs", quantity=1, length_basis="head to end per drawing",
                assignments=["Bolt"], assignment_source="installation list 2")
    req["supply"] = dict(basis="purchase test", heads={"Bolt": "socket_cap"}, lines=[line])
    return req


def test_purchase_never_waives_overlap_or_supplies_external_threads(svc):
    server = retired.init(svc)

    async def run():
        response = await server.call_tool("cad_check_screw_readback", {"request": purchase()})
        result = response.structured_content
        assert result["pilot_pattern_indices"] == [0]
        supply = result["supply_check"]
        assert supply["status"] == "allocation_only" and not supply["production_release"]
        assert "external_thread" in supply["pending"]
        assert supply["groups"][0]["comparisons"][0]["min_thread_reserve_if_seated_mm"] == 1.8
    anyio.run(run)


def test_different_head_and_length():
    req = purchase()
    req["supply"]["lines"][0].update(title="外六角螺丝", specification="M4-L8 不锈钢",
                                    assignments=[], assignment_source=None)
    result = check(req)["supply_check"]
    assert result["unmatched"] == ["Bolt"]
    comp = result["groups"][0]["comparisons"][0]
    assert comp["issues"] == ["length", "head", "unassigned"]
    assert comp["length_delta_mm"] == -2


@pytest.mark.parametrize("change", [dict(unit="套"), dict(specification="M4×0.7"),
                                    dict(specification="M4x10 extra"), dict(title="挡块螺栓")])
def test_no_guess(change):
    req = purchase()
    req["supply"]["lines"][0].update(change)
    result = check(req)["supply_check"]
    assert result["status"] == "hold" and result["unsupported_lines"] == [0]


@pytest.mark.parametrize("change,issue", [(dict(specification="M5*10"), "diameter"),
                                          (dict(length_basis=None), "length_unverified"),
                                          (dict(assignment_source=None, assignments=[]), "unassigned")])
def test_incomplete_match(change, issue):
    req = purchase()
    req["supply"]["lines"][0].update(change)
    result = check(req)["supply_check"]
    assert result["status"] == "hold"
    assert result["groups"][0]["comparisons"][0]["issues"] == [issue]


def test_shared_line_overallocation():
    req = purchase()
    other = deepcopy(req["screws"][0])
    other["instance"] = "Other"
    other["site"].update(plate="Plate2", entry_mm=[1, 2, 4])
    req["screws"].append(other)
    req["supply"]["heads"]["Other"] = "socket_cap"
    req["supply"]["lines"][0]["assignments"].append("Other")
    report = check(req)["supply_check"]
    assert report["unmatched"] == ["Bolt", "Other"]
    assert report["groups"][0]["by_plate"] == {"Plate": 1, "Plate2": 1}
    assert report["groups"][0]["comparisons"][0]["issues"] == ["overallocated"]


def test_hypothetical_length_never_counts():
    req = purchase()
    line = req["supply"]["lines"][0]
    line["trial_length"] = True
    with pytest.raises(ValidationError):
        check(req)
    line.pop("length_basis")
    report = check(req)["supply_check"]
    assert report["unmatched"] == ["Bolt"]
    assert report["groups"][0]["comparisons"][0]["length_delta_mm"] == 0


@pytest.mark.parametrize("fault", ["copy", "assigned_twice", "unknown", "missing_source", "missing_head"])
def test_provenance(fault):
    req = purchase()
    supply = req["supply"]
    line = supply["lines"][0]
    if fault == "copy":
        supply["lines"].append(dict(line, sheet="LIST", assignments=[], assignment_source=None))
    elif fault == "assigned_twice":
        supply["lines"].append(dict(line, row=13))
    elif fault == "unknown":
        line["assignments"] = ["Unknown"]
    elif fault == "missing_source":
        line.pop("assignment_source")
    else:
        supply["heads"]["Unknown"] = "unknown"
    with pytest.raises(ValidationError):
        check(req)
