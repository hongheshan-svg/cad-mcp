import asyncio
import base64
import hashlib

import pytest

from cadmcp.ir.assembly_resolve import identity, translate
from cadmcp.saddle_joint import SaddleJoint
from test_guide_travel import box
from test_module_board import _write

pytest.importorskip("OCP")


def fixture(tmp_path, svc, monkeypatch, *, through=False, lip=6):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from cadmcp.gateway import server
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.step_access import _cylinder

    def drill(name, shape, radius, start, end):
        hole = _cylinder((0., 0., 0.), (0., 1., 0.), radius, start, end)
        cut = _solid(BRepAlgoAPI_Cut(shape, hole).Shape())
        return dict(part=_write(tmp_path/(name+".step"), cut), pose=identity())

    tab = BRepAlgoAPI_Fuse(box(-6, 0, -6, 11.5, 1.2, 12), box(-6, -lip, -6, 2, lip, 12)).Shape()
    ear = drill("tab", tab, 2.75, -1, 3)
    host = drill("receiver", box(-9, 3.2, -10, 18, 20, 20), 2.1, 2, 25 if through else 15.8)
    svc.policy.read_allow.append(tmp_path)
    monkeypatch.setattr(server, "_svc", svc)
    return dict(basis="isolated test", ear=ear, receiver=host, center_mm=[0., 0., 0.], outward="-Y",
                clearance_diameter_mm=5.5, pilot_diameter_mm=4.2, shank_mm=5., head_diameter_mm=8.5,
                head_height_mm=5., driver_diameter_mm=5., lengths_mm=[16., 6., 12.], approach_mm=40.,
                minimum_projection_mm=6., axial_loss_mm=.2, radial_loss_mm=.1, pilot_web_mm=2.,
                offsets_mm=dict(near=[.3, 0., 0.], full=[.7, 0., 0.], far=[2., 0., 0.]))


def run(request):
    from cadmcp.gateway import server

    return asyncio.run(server.mcp.call_tool("cad_plan_saddle_joint", {"request": request})).structured_content


def test_bend_contact_and_two_part_replay(tmp_path, svc, monkeypatch):
    q = fixture(tmp_path, svc, monkeypatch)
    r = run(dict(q, export_offset="full"))
    assert r["ok"], r.get("error")
    assert r["gap_mm"] == pytest.approx(2.) and r["grip_mm"] == pytest.approx(3.2)
    assert r["pilot_mm"] == pytest.approx(12.6)
    assert [d["within_straight_depth"] for d in r["lengths"]] == [False, True, False]
    assert r["current"]["head_overlap_mm3"] > 0 and "head_sweep" in r["current"]["issues"]
    assert r["trials"]["near"]["head_overlap_mm3"] == 0
    assert "partial_seat" in r["trials"]["near"]["issues"]
    assert not r["trials"]["full"]["issues"] and "partial_seat" in r["trials"]["far"]["issues"]
    assert not r["production_release"] and not r["thread_verified"] and not r["clamp_load_verified"]
    for name in ("ear", "receiver"):
        member = r["trial"][name]
        data = base64.b64decode(member["step_base64"])
        assert hashlib.sha256(data).hexdigest() == member["sha256"] and member["new_stock_required"]
        path = tmp_path/(name+"-moved.step")
        path.write_bytes(data)
        q[name]["part"] = dict(file=str(path), sha256=member["sha256"])
    moved = run(dict(q, center_mm=[.7, 0., 0.], offsets_mm={}))
    assert moved["ok"] and not moved["current"]["issues"]
    assert not run(q)["ok"]


def test_blocked_tool_no_stock_bad_digest_and_shift(tmp_path, svc, monkeypatch):
    q = fixture(tmp_path, svc, monkeypatch)
    barrier = dict(part=_write(tmp_path/"obstacle.step", box(-3, -31, -3, 6, 2, 6)), pose=identity())
    r = run(dict(q, obstacles=dict(wall=barrier), export_offset="full", pilot_web_mm=8.))
    assert not r["trial"] and "pilot_web" in r["trials"]["full"]["issues"]
    assert "neighbor_access" in r["trials"]["full"]["issues"]
    assert not run(dict(q, ear=dict(q["ear"], pose=translate(0., .1, 0.))))["ok"]
    with pytest.raises(ValueError):
        SaddleJoint(**dict(q, offsets_mm=dict(bad=[0., .01, 0.])))
    with pytest.raises(ValueError):
        SaddleJoint(**dict(q, export_offset="missing"))
    q["ear"]["part"]["sha256"] = "0"*64
    assert not run(q)["ok"]


def test_through_hole_cannot_export_as_blind(tmp_path, svc, monkeypatch):
    q = fixture(tmp_path, svc, monkeypatch, through=True)
    assert not run(dict(q, export_offset="full"))["ok"]
