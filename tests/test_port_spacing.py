"""Access order, registration and layout coupon tests."""
import asyncio
import math

import pytest

from cadmcp.ir.assembly_resolve import identity, rotate_xyz, translate
from cadmcp.port_spacing import PortSpacing, _schedule
from test_module_board import _write
from test_port_seat import pair

pytest.importorskip("OCP")


@pytest.mark.parametrize("axis, angles", [("+X", (0, 90, 0)), ("-X", (0, -90, 0)),
                                          ("+Y", (-90, 0, 0)), ("-Y", (90, 0, 0)),
                                          ("+Z", (0, 0, 0)), ("-Z", (180, 0, 0))])
def test_registration_across_axis_directions(tmp_path, monkeypatch, svc, axis, angles):
    _, check = pair(tmp_path, monkeypatch, svc)
    pose = rotate_xyz(*angles)
    center = [-1., 23., -44.]
    for i, value in enumerate(center):
        pose[i][3] = value
    r = check(center_mm=center, outward=axis, host_pose=pose, fitting_pose=pose)
    assert r["ok"] and not r["conical_entry"]
    assert r["shoulder_mm2"] == pytest.approx(math.pi*(16-6.25))
    assert r["tip_depth_mm"] == pytest.approx(5.)


def test_cycle_and_strict_clearance():
    pairs = [dict(ports=[a, b], ratio=1., ab_mm=5., ba_mm=9.) for a, b in ("ab", "bc", "ca")]
    cycle = _schedule(pairs, 10., 1.)
    assert not cycle["order"] and set(cycle["cycle"]) == set("abc")
    assert _schedule(pairs, 10.001, 1.)["order"]
    ordered = _schedule(pairs[:2], 10., 1.)
    assert ordered["order"] == list("abc") and ordered["clearance_lower_mm"] == 5.


def template():
    return dict(pitch_mm=14., part_no="TEST-ROW", material="AL6061", revision="T1",
                end_margin_mm=12., width_mm=24., thickness_mm=5., treatment="去毛刺", marking_diameter_mm=4.)


def test_port_spacing_tool_and_coupon(tmp_path, monkeypatch, svc):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Pnt, gp_Dir
    from cadmcp.gateway import server
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.learn.channel_export import _solid
    from test_guide_travel import box

    port, _ = pair(tmp_path, monkeypatch, svc)
    cone = BRepPrimAPI_MakeCone(gp_Ax2(gp_Pnt(0, 0, -9), gp_Dir(0, 0, 1)), 1.75, 2.1, 10.).Solid()
    host = BRepAlgoAPI_Cut(box(-6., -6., -8., 12., 12., 8.), cone).Shape()
    port["host"] = _write(tmp_path/"taper.step", _solid(host))

    def at(x, y=0.):
        return dict(port, center_mm=[x, y, 0.], host_pose=translate(x, y, 0.), fitting_pose=translate(x, y, 0.))

    ports = {"C": at(14), "B": at(7), "A": port}
    req = dict(basis="offline", ports=ports, datum_pair=["A", "B"], pitches_mm=[7, 9, 14],
               clearance_mm=.5, relative_error_mm=.2, template=template())

    def run(**kw):
        return asyncio.run(server.mcp.call_tool("cad_plan_port_spacing",
                                                 {"request": dict(req, **kw)})).structured_content

    r = run()
    assert r["ok"], r
    assert all(s["conical_entry"] for s in r["profiles"].values())
    assert r["current"]["status"] == "unresolved"
    assert r["trials"][1]["clearance_lower_mm"] == pytest.approx(.796, abs=.001)
    assert r["trials"][2]["centers_mm"]["C"] == pytest.approx([28, 0, 0])
    assert 8.7 < r["sufficient_pitch_trial"]["pitch_mm"] < 8.71
    assert not r["production_release"] and not r["motion_authorized"] and not r["selection_review"]["preferred"]
    t = r["template"]
    assert t["left_to_right"] == list("ABC") and t["rules"]["passed"]
    assert t["drawing"]["title_block"]["designer"] == "AI"
    resolve_part(PartSpec(**t["part"]))
    assert run(template=dict(template(), pitch_mm=7))["template"]["status"] == "hold"
    assert run(ports=dict(ports, C=at(14, 2)))["template"]["reason"] == "not_one_uniform_row"
    assert not run(ports=dict(ports, A=dict(port, host=dict(port["host"], sha256="0"*64))))["ok"]
    assert not run(ports=dict(ports, C=dict(at(14), fitting_pose=identity())))["ok"]
    with pytest.raises(ValueError):
        PortSpacing(**dict(req, ports=dict(ports, B=dict(at(7), outward="-Z"))))
