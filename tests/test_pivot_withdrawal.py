import asyncio
import hashlib

import pytest

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import translate
from cadmcp.pivot_withdrawal import PivotWithdrawal, segments
from test_guide_travel import box
from test_pivot_context import context  # noqa: F401
from test_sw_saved_bounds import _part, _streams


def test_topics():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    plan = plan_workflow([], Library.default(), activities=["pivot-withdrawal", "saved-envelope"])
    assert {"motion#停门后抽出载荷", "motion#原生零件保存包络"} <= set(plan["topics"])
    assert {"cad_read_sw_part_bounds", "cad_check_pivot_withdrawal"} <= set(plan["activities"]["suggested_tools"])


def test_saved_gateway(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Bounds")
    path = svc._session().work/"Box.SLDPRT"
    data = _part(_streams())
    path.write_bytes(data)
    req = dict(source=dict(file=str(path), sha256=hashlib.sha256(data).hexdigest()),
               configuration="A", world_from_part=translate(2, 3, 4)[:3])
    result = call(req, "cad_read_sw_part_bounds")
    assert result["ok"] and result["bounds_mm"] == [[1, 2, 3], [5, 8, 11]]
    path.write_bytes(data+b"changed")
    assert not call(req, "cad_read_sw_part_bounds")["ok"]


def call(req, tool="cad_check_pivot_withdrawal"):
    return asyncio.run(server.mcp.call_tool(tool, dict(request=req))).structured_content


def example(context, obstacle=None):
    ctx = context(box(40, 0, 0, 2, 2, 2) if obstacle is None else obstacle)
    ctx["keepouts"] = dict(Bin=dict(basis="mesh", bounds_mm=[[0, -.5, .5], [1, .5, 1.5]]))
    route = dict(name="open", payload=["Bin"], parked_deg={"door": 90}, exit_direction="+X",
                 exit_plane_mm=14, overrun_mm=2)
    return dict(context=ctx, basis="test", routes=[route])


def test_midspan_with_clear_ends(context):
    req = example(context)
    req["routes"].append(dict(req["routes"][0], name="closed", parked_deg={"door": 0}))
    result = call(req)
    assert result["ok"] and not any(result[k] for k in ("opening_verified", "motion_authorized", "production_release"))
    good, bad = result["routes"]
    assert good["status"] == "envelope_clear" and bad["status"] == "hold"
    assert good["legs"][0]["end_mm"] == [16, 0, 0]
    issue, = bad["legs"][0]["issues"]
    assert issue["kind"] == "moving_group_parked" and issue["status"] == "envelope_hit"
    assert issue["start"]["status"] == issue["end"]["status"] == "clear"


def test_lift_and_other_loads(context):
    req = example(context, box(6, 0, 0, 2, 2, 2))
    req["context"]["keepouts"]["Other"] = dict(basis="mesh", bounds_mm=[[3, -.5, 1.7], [4, .5, 2]])
    req["routes"].append(dict(req["routes"][0], name="lift", moves=[dict(axis="Z", distance_mm=3)]))
    low, high = call(req)["routes"]
    leg, = low["legs"]
    assert {i["kind"]: i["status"] for i in leg["issues"]} == {"host": "envelope_hit", "keepout": "clearance_hold"}
    assert leg["limiting_by_kind"]["keepout"]["gap_lower_mm"] == pytest.approx(.2)
    assert high["status"] == "envelope_clear" and high["legs"][1]["start_mm"] == [0, 0, 3]


def test_trailing_face(context):
    req = example(context)
    req["context"]["keepouts"]["Rim"] = dict(basis="mesh", bounds_mm=[[2, -.5, 1.7], [4, .5, 2]])
    req["routes"][0].update(payload=["Bin", "Rim"], exit_direction="-X", exit_plane_mm=-10)
    r = PivotWithdrawal.model_validate(req)
    leg, = segments(r.routes[0], {k: v.bounds_mm for k, v in r.context.keepouts.items()})
    assert leg["end_mm"] == [-16, 0, 0] and leg["swept_mm"]["Rim"][0][0] == -14
    assert call(req)["routes"][0]["legs"][0]["limiting"]["obstacle"] == "base"


@pytest.mark.parametrize("change", [dict(parked_deg={}), dict(parked_deg={"door": -1}),
                                     dict(payload=["Other"]), dict(payload=["Bin", "Bin"]),
                                     dict(exit_plane_mm=.5), dict(moves=[dict(axis="X", distance_mm=0)])])
def test_invalid(context, change):
    req = example(context)
    req["routes"][0].update(change)
    with pytest.raises(ValueError):
        PivotWithdrawal.model_validate(req)
