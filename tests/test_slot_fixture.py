import asyncio
import base64
import hashlib
import math

import pytest

from cadmcp.gateway.checked_build import CheckedBuild
from cadmcp.gateway.server import init
from cadmcp.slot_fixture import SlotFixture, plan_fixture
from cadmcp.slot_joint import SlotJoint


def design():
    def dim(x):
        return dict(nominal_mm=x, error_mm=0)

    q = SlotJoint.model_validate(dict(
        basis="test", grip=dim(2), thread_depth=dim(10), pilot_depth=dim(13), min_projection_mm=7,
        min_thread_margin_mm=1, min_side_area_mm2=1, clearance_mm=.2, edge_loss_mm=.1, zones=[],
        hardware=[dict(code="Bolt", length=dim(10), head_max_mm=9.3, bearing_outer_min_mm=8,
                       bearing_inner_max_mm=5, tool_max_mm=11, unit_cost=1)],
        layout=dict(basis="test", plate_mm=[30, 18], axis="y", moving="plate", travel_mm=[-2, 2],
                    rods=[dict(at_mm=[x, 0], diameter_max_mm=5) for x in (-11, 11)],
                    tools=[dict(width_mm=5.5, setup_cost=1, cost_per_mm=1)], pitch_step_mm=.5,
                    pitch_error_mm=0, width_error_mm=0, rod_location_mm=0, slot_location_mm=0, gap_mm=.1, web_mm=1)))
    f = dict(name="Fixture", basis="test", sample=dict(file="trial.step", sha256="a"*64), thread="M5",
             code="Bolt", plate_material="Q235", block_material="Q235", block_mm=[34, 18, 18],
             plate_density_kg_m3=7850, block_density_kg_m3=7850,
             alternatives_mm=[[31, 18], [32, 18]], drill_angle_deg=118, tip_extra_mm=.1,
             radial_extra_mm=0, min_back_mm=2, min_wall_mm=1, thread_loss_mm=.5, min_effective_mm=7)
    sample = dict(role="bolt", sha256="a"*64, shank_mm=5, height_mm=3, length_mm=10,
                  envelope_mm=16/math.sqrt(3), lands=[dict(inner_mm=5, outer_mm=8)])
    return q, f, sample


def test_alternatives_do_not_waive_backing_or_clearance():
    req, args, sample = design()
    plan = plan_fixture(req, SlotFixture(**args), sample)
    assert plan["trial_index"] == 2 and plan["blanks"][0]["holds"] == ["edge"]
    assert not plan["production_release"] and not plan["selection_review"]["preferred"]
    assert plan["stock"]["effective_min_mm"] == 7.5
    assert req.layout.plate_mm == (30, 18)
    batch = CheckedBuild(change_id="demo", steps=plan["trial_steps"])
    assert len(batch.steps) == 8 and len(batch.steps[3].spec.components) == 4
    assert all(s.expect.volume_mm3 > 0 for s in batch.steps[:3])
    assert all(s.spec.title_block["designer"] == "AI" and s.expect.pdf_pages == 1 for s in batch.steps[4:])
    for extra, reason in [
        (dict(block_mm=[30, 18, 18]), "head_backing"), (dict(min_back_mm=4), "back_wall"),
        (dict(min_effective_mm=7.51), "effective_engagement"),
        (dict(reliefs=[dict(side="+Y", limit_mm=3, from_depth_mm=12)]), "side_wall"),
    ]:
        held = plan_fixture(req, SlotFixture(**{**args, **extra}), sample)
        assert reason in held["stock"]["holds"] and not held["trial_steps"]
    assert not plan_fixture(req, SlotFixture(**dict(args, alternatives_mm=[])), sample)["trial_steps"]


@pytest.mark.parametrize("bad", [dict(sha256="b"*64), dict(length_mm=12), dict(role="nut"),
                                 dict(shank_mm=4), dict(envelope_mm=9.31), dict(lands=[dict(inner_mm=5, outer_mm=7)])])
def test_sample_mismatch(bad):
    req, args, sample = design()
    with pytest.raises(ValueError, match="sample"):
        plan_fixture(req, SlotFixture(**args), {**sample, **bad})


def test_hexagonal_seat_reopened_with_slot_and_blind_holes(svc, tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Vec

    from cadmcp.learn.bench_export import _roundtrip

    poly = BRepBuilderAPI_MakePolygon()
    for i in range(6):
        a = math.tau*i/6
        poly.Add(gp_Pnt(8/math.sqrt(3)*math.cos(a), 8/math.sqrt(3)*math.sin(a), 0))
    poly.Close()
    head = BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(poly.Wire()).Face(), gp_Vec(0, 0, 3)).Shape()
    shank = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, -1)), 2.5, 10).Shape()
    _, data = _roundtrip({"bolt": BRepAlgoAPI_Fuse(head, shank).Shape()})
    path = tmp_path/"bolt.step"
    path.write_bytes(data)
    svc.policy.read_allow.append(tmp_path)
    req, args, _ = design()
    args["sample"] = dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())
    api = init(svc)
    out = asyncio.run(api.call_tool("cad_plan_slot_joint", dict(
        request=req.model_dump(mode="json"), fixture=args, export_step=True))).structured_content
    assert out["ok"], out
    assert out["sample"]["lands"][0]["boundary"] == "inscribed_hexagon"
    trial = out["trial_step"]
    assert hashlib.sha256(base64.b64decode(trial["step_base64"])).hexdigest() == trial["sha256"]
    assert trial["solid_count"] == 4 and not trial["thread_verified"]
    assert [r["travel_mm"] for r in trial["pose_checks"]] == [0, -2, 2]
    for r in trial["pose_checks"]:
        assert len(r["contacts"]) == 3 and len(r["unresolved_thread_overlaps"]) == 2
        assert not r["interferences"]
