import asyncio
import base64
import hashlib
from types import SimpleNamespace

import pytest

from cadmcp.ir.assembly_resolve import identity, matmul, rotate_xyz, translate
from cadmcp.slot_bridge import SlotBridge
from test_guide_travel import box
from test_module_board import _write
import retired_entries as retired

pytest.importorskip("OCP")


@pytest.fixture
def rig(tmp_path, svc, monkeypatch):
    from cadmcp.gateway import server
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.slot_fixture import _slot
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_shape

    slider = box(-15, -9, -7.5, 30, 18, 7.5)
    receiver = box(-22, -18, -22.5, 44, 36, 15)
    for x in (-8, 8):
        hole = SimpleNamespace(capsule=lambda c: ((c, -1.), (c, 1.), 2.65))
        tool = _slot(hole, x, 9.)
        from cadmcp.learn.step_pair import _mounted
        slider = _solid(_cut_shape(slider, _mounted(tool, translate(0., 0., -8.)[:3])))
        bore = _cylinder((x, 0., 0.), (0., 0., 1.), 1.65, -24., -7.)
        receiver = _solid(_cut_shape(receiver, bore))
    svc.policy.read_allow.append(tmp_path)
    monkeypatch.setattr(server, "_svc", svc)
    pose = matmul(translate(11., 34., -20.), rotate_xyz(90., 0., 90.))
    return dict(basis="two opposed ears, mirrored grip assumed",
                slider=dict(part=_write(tmp_path/"slider.step", slider), pose=pose),
                receiver=dict(part=_write(tmp_path/"receiver.step", receiver), pose=pose),
                pose=pose, pitch_mm=16., travel_mm=[-.35, .7], rod_min_mm=3.9, rod_max_mm=4.,
                head_mm=7., hole_mm=4.5, thickness_mm=2., step_mm=1., strip_width_mm=1.5,
                strip_span_mm=3.6, edge_mm=1., error_mm=.1, lengths_mm=[12., 14., 16., 18.],
                axial_loss_mm=.2, minimum_projection_mm=4., tip_gap_mm=1., opposed=True,
                part_no="TEST-Bridge", material="45#", surface_treatment="trial", revision="T1")


def invoke(q):
    from cadmcp.gateway import server
    return asyncio.run(retired.mcp.call_tool("cad_design_slot_bridge", {"request": q})).structured_content


def test_from_mounted_step_to_bridge_and_drawing(rig):
    from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import PartSpec, DrawingSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.learn.step_pair import _bounds, _read

    r = invoke(rig)
    assert r["ok"] and not r["issues"], r.get("error")
    assert not r["motion_authorized"] and not r["thread_verified"] and not r["production_release"]
    assert all(s["uncovered_mm2"] == 0 for s in r["bearing_strips"])
    assert len(r["bearing_strips"]) == 4
    assert r["dimensions"]["strip_area_each_mm2"] == pytest.approx(5.4)
    assert [v["eligible"] for v in r["lengths"]] == [False, True, True, False]
    assert r["lengths"][1]["remaining_mm"] == pytest.approx(5.6)
    tr = r["trial"]
    data = base64.b64decode(tr["step_base64"])
    assert tr["sha256"] == hashlib.sha256(data).hexdigest() and tr["pose"] == rig["pose"]
    lo, hi = _bounds(_read(data))
    assert lo == pytest.approx((-13., -5., 0.)) and hi == pytest.approx((13., 5., 2.))
    spec = PartSpec(**tr["job"]["part"])
    model = resolve_part(spec)
    drawing = DrawingSpec(**tr["job"]["drawing"])
    assert drawing.title_block["designer"] == "AI"
    assert compile_part(spec, model)
    plan = plan_part_drawing(drawing, model)
    ops = compile_model_drawing(plan, "SlotBridge.SLDPRT", model, {}, "cut")
    assert any(o.op == "through_hole_diameter" and o.args["ref"] == "Clearance" for o in ops)


def test_travel_support_and_tips_block_export(rig):
    for update, reason in [(dict(travel_mm=[-2., .2]), "slot_travel"),
                           (dict(strip_span_mm=17.), "strip_breakout"),
                           (dict(lengths_mm=[18.]), "no_length"),
                           (dict(hole_mm=4.15), "hole_clearance"),
                           (dict(head_mm=5.), "head_land")]:
        r = invoke(dict(rig, **update))
        assert r["ok"] and reason in r["issues"] and not r["trial"]
    assert invoke(dict(rig, opposed=False, lengths_mm=[18.]))["trial"]


def test_moving_obstacle_and_registration(rig, tmp_path):
    wall = dict(part=_write(tmp_path/"wall.step", box(-2., -8., 5., 4., 16., 2.)), pose=rig["pose"])
    result = invoke(dict(rig, neighbors={"block": wall}, carried=["block"]))
    assert not result["trial"] and result["neighbors"]["block"]["blocks_entry"]
    assert not invoke(dict(rig, pose=identity()))["ok"]
    assert not invoke(dict(rig, pitch_mm=15.9))["ok"]
    with pytest.raises(ValueError, match="moving neighbor"):
        SlotBridge(**dict(rig, carried=["missing"]))
    rig["slider"]["part"]["sha256"] = "0"*64
    assert not invoke(rig)["ok"]
