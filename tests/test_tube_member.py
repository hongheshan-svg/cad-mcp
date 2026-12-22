import asyncio
import hashlib
import math

import pytest

from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.tube_member import replay
from cadmcp.rules import check_part


def member():
    return PartSpec(name="Tube", part_no="T1", title="Tube", material="Q235", tube_stock=True,
                    base=dict(type="extrude", thickness=300,
                              profile=dict(shape="rect", width=60, height=40, corner_radius=6)),
                    features=[
                        dict(feature="pocket", name="Void", depth="through",
                             profile=dict(shape="rect", width=52, height=32, corner_radius=2)),
                        dict(feature="hole", type="simple", name="A", face="back", size=8,
                             depth=4.5, positions=[[6, 75]]),
                        dict(feature="hole", type="simple", name="B", face="front", size=8,
                             depth=4.5, positions=[[6, 75]]),
                        dict(feature="hole", type="simple", name="C", face="left", size=5,
                             depth=4.5, positions=[[-4, 110]])])


def test_workflow():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    route = plan_workflow([], Library.default(), activities=["tube-member"])
    assert "frame#矩形管分壁开孔" in route["topics"]
    assert route["activities"]["suggested_tools"] == ["cad_rebuild_tube_member"]


def test_near_wall_volume_and_drawing():
    spec = member()
    part = resolve_part(spec)
    expected = (60*40-52*32-(4-math.pi)*(36-4))*300-math.pi*(8**2*2+5**2)
    assert part.volume_mm3 == pytest.approx(expected)
    spec.features[1].depth = 7
    assert resolve_part(spec).volume_mm3 == pytest.approx(expected)
    assert not any(r["rule"] == "R011" for r in check_part(part))
    plan = plan_part_drawing(DrawingSpec(model="Tube", sections="none"), part)
    for h in part.holes:
        assert "仅穿近壁" in h.callout and "↧" not in h.callout
        assert any(d.ref == h.name and d.view == h.face and d.text == h.callout for d in plan.dims)
    with pytest.raises(CadError, match="entry view"):
        plan_part_drawing(DrawingSpec(model="Tube", views=[dict(type="front"), dict(type="top")]), part)
    spec.tube_stock = False
    assert any(r["rule"] == "R011" for r in check_part(resolve_part(spec)))


@pytest.mark.parametrize("depth", [4, 36, 38, "through"])
def test_depth(depth):
    spec = member()
    spec.features[1].depth = depth
    with pytest.raises(CadError):
        resolve_part(spec)


@pytest.mark.parametrize("problem", ["radius", "wall", "bend", "overlap", "edge", "chamfer"])
def test_invalid_stock(problem):
    spec = member()
    inner = spec.features[0].profile
    if problem == "radius":
        inner.corner_radius = 3
    elif problem == "wall":
        inner.width = 54
    elif problem == "bend":
        spec.features[1].positions = [(21, 75)]
    elif problem == "overlap":
        spec.features[1].positions = [(0, 75), (7, 75)]
    elif problem == "edge":
        spec.features[1].positions = [(0, 3)]
    else:
        spec.features[1].chamfer = .5
    with pytest.raises(CadError):
        resolve_part(spec)


def test_mcp_rebuild_and_reject_missing_cut(svc, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.step_change import _difference

    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Tube")
    path = svc._session().work/"Tube.step"

    def call(solid, digest=None):
        _, data = _roundtrip({"tube": solid})
        path.write_bytes(data)
        req = dict(basis="test", name="Trial", part_no="T2", material="Q235", title="Tube", overrun_mm=.5,
                   source=dict(file=str(path), sha256=digest or hashlib.sha256(data).hexdigest()))
        return asyncio.run(server.mcp.call_tool("cad_rebuild_tube_member", dict(request=req))).structured_content

    spec = member()
    shape = replay(resolve_part(spec))
    out = call(shape)
    assert out["ok"] and out["difference"]["same_solid"]
    assert not out["production_release"] and not out["native_verified"]
    assert out["stock"]["wall_mm"] == 4
    cuts = out["cut_deltas"]
    assert [c["face"] for c in cuts] == ["back", "front", "left"]
    assert [c["removed_mm3"] for c in cuts] == pytest.approx([math.pi*d**2 for d in (8, 8, 5)])
    assert cuts[0]["after_mm3"] == cuts[1]["before_mm3"]
    assert cuts[-1]["after_mm3"] == pytest.approx(out["volume_mm3"])
    assert {h["face"]: h["entry_xyz_mm"][0] for h in out["hole_rows"]} == {
        "back": [6, 20, 75], "front": [6, -20, 75], "left": [-30, -4, 110]}
    plan = plan_part_drawing(DrawingSpec(**out["drawing"]), resolve_part(PartSpec(**out["part"])))
    assert plan.title_block["designer"] == "AI"
    assert not call(shape, "0"*64)["ok"]
    spec.features[3].face = "right"
    diff = _difference(shape, replay(resolve_part(spec)))
    assert abs(diff["volume_delta_mm3"]) < 1e-5 and not diff["same_solid"]
    notch = BRepPrimAPI_MakeBox(gp_Pnt(-2, -23, 160), 4, 10, 10).Shape()
    failed = call(_solid(BRepAlgoAPI_Cut(shape, notch).Shape()))
    assert not failed["ok"] and "missing material" in failed["error"]["message"]
