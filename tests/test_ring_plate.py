import math

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.detailing import plan_part_drawing
from cadmcp.gateway.server import init
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.ring_plate import RingRequest, _solid, measure_ring, plan_ring


def option(d, risk=1, cost=100, manufacture=2, install=1, safety="pass"):
    return dict(basis="synthetic", outer_mm=d, safety=safety, residual_risk=risk, total_cost_minor=cost,
                manufacturing_difficulty=manufacture, installation_difficulty=install)


def inputs():
    return dict(project="Design", revision="B", part_no="Ring-1", material="AL6061", basis="trial",
                cost_basis="same scope",
                interface=dict(bore_mm=40, hole_mm=6, pcd_mm=66, thickness_mm=8, count=6, start_deg=15),
                minimum_web_mm=3.5, maximum_outer_mm=95, outer_radius_error_mm=.1,
                bore_radius_error_mm=.1, hole_radius_error_mm=.05, center_error_mm=.2,
                options=dict(thin=option(80, cost=10), wide=option(95, cost=20), high=option(82, risk=2, cost=5),
                             costly=option(84, cost=110), hard=option(86, manufacture=3), slow=option(88, install=2),
                             unsafe=option(90, cost=0, safety="fail"), unknown=option(91, cost=0, safety="unknown"),
                             chosen=option(92)))


def test_ring_guards_then_compares_and_attaches_pitch_to_real_edge():
    req = inputs()
    result = plan_ring(RingRequest(**req))
    assert result["selected"] == "chosen" and not result["purchase_authorized"] and not result["production_release"]
    rows = result["candidates"]
    assert rows["thin"]["issues"] == ["bore_edge_screen"]
    assert rows["wide"]["issues"] == ["installation_envelope"]
    assert rows["unknown"]["issues"] == ["safety_unknown"]
    assert rows["unsafe"]["issues"] == ["safety_fail"]
    assert rows["chosen"]["webs_mm"] == pytest.approx(dict(inner=9.65, outer=9.65, adjacent=26.5))
    job = result["job"]
    part = resolve_part(PartSpec(**job["part"]))
    plan = plan_part_drawing(DrawingSpec(**job["drawing"]), part, frame_left_mm=25)
    pitch, = [d for d in plan.dims if d.ref == "Mount.pcd"]
    assert pitch.extra["pitch_circle"] and "15°" in pitch.text
    assert math.hypot(*pitch.at) == pytest.approx(33)
    assert min(math.dist(pitch.at, i.uv) for i in part.holes[-1].instances) == pytest.approx(3)
    req["options"]["chosen"].pop("total_cost_minor")
    assert plan_ring(RingRequest(**req))["issues"] == ["incomplete_comparison"]
    req["options"] = dict(a=option(90), b=option(92))
    tied = plan_ring(RingRequest(**req))
    assert tied["issues"] == ["tied"] and "job" not in tied


@pytest.mark.parametrize("change,reason", [({"pcd_mm": 50}, "inner"), ({"count": 24}, "adjacent"),
                                           ({"pcd_mm": 86}, "outer")])
def test_no_outer_stock_fixes_wrong_interface(change, reason):
    req = inputs()
    req["interface"].update(change)
    result = plan_ring(RingRequest(**req))
    assert "job" not in result and result["issues"] == ["no_eligible_option"]
    assert all(reason in row["issues"] for row in result["candidates"].values())


def test_four_way_ring_keeps_leaders_on_separate_holes():
    req = inputs()
    req["interface"].update(count=4, start_deg=0)
    job = plan_ring(RingRequest(**req))["job"]
    part = resolve_part(PartSpec(**job["part"]))
    dims = plan_part_drawing(DrawingSpec(**job["drawing"]), part, frame_left_mm=25).dims
    pitch, = [d for d in dims if d.ref == "Mount.pcd"]
    diameter, = [d for d in dims if d.ref == "Mount"]
    assert math.dist(pitch.at, (0, -33)) == pytest.approx(3)
    assert math.dist(diameter.at, pitch.at) > 6


def test_ring_source_and_export_binding(svc, tmp_path):
    pytest.importorskip("OCP")
    from test_module_board import _write
    from cadmcp.learn.step_pair import _mounted
    from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    root = tmp_path / "ws"
    root.mkdir(exist_ok=True)
    port = RingRequest(**inputs()).interface
    ring = _solid(port, 78)
    offset = matmul(translate(-125, 90, 74), rotate_xyz(0, 90, 0))
    ref = _write(root/"source.step", _mounted(ring, offset[:3]))
    # After Ry(90), the reference's local +X is source +Y. 15 - 90 = 45 mod 60.
    wrong_phase = _write(root/"wrong-phase.step", _solid(port, 92))
    built = _write(root/"export.step", _solid(port.model_copy(update=dict(start_deg=45)), 92))
    difference = BRepAlgoAPI_Cut(ring, BRepPrimAPI_MakeBox(gp_Pnt(38, -1, 3), 2, 2, 2).Solid())
    _write(root/"notch.step", difference.Shape())
    with pytest.raises(ValueError):
        measure_ring((root/"notch.step").read_bytes())
    req = inputs()
    with pytest.raises(ValidationError):
        RingRequest(**req, reference=ref)
    del req["interface"]
    req.update(reference=ref, built=built)
    api = init(svc)

    async def run():
        async def invoke():
            return (await api.call_tool("cad_plan_ring_plate", dict(request=req))).structured_content

        result = await invoke()
        assert result["ok"] and result["reference"]["source_check"]["matched"]
        assert result["interface"]["start_deg"] == 45
        assert result["reference"]["screen"]["issues"] and result["export_check"]["matched"]
        assert result["job"]["part"]["parameters"]["Outer"] == 92
        req["built"] = wrong_phase
        wrong = await invoke()
        assert wrong["issues"] == ["export_mismatch"] and "job" not in wrong
        assert wrong["export_check"]["source_mm3"] == pytest.approx(wrong["export_check"]["rebuilt_mm3"])
        assert wrong["export_check"]["source_only_mm3"] > 0
        req["built"] = dict(built, sha256="0"*64)
        assert "error" in await invoke()
        req["reference"] = dict(ref, file="source.step")
        assert "error" in await invoke()

    anyio.run(run)


def test_ring_workflow_and_preflight(svc):
    api = init(svc)

    async def run():
        result = (await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["ring-plate"]))).structured_content
        assert "cad_plan_ring_plate" in result["activities"]["suggested_tools"]
        loaded = (await api.call_tool("cad_get_workflow", dict(topics=result["topics"]))).structured_content
        assert "minimum_outer_mm" in str(loaded["references"])
        trial = (await api.call_tool("cad_plan_ring_plate", dict(request=inputs()))).structured_content
        check = (await api.call_tool("cad_preflight_sw_queue", dict(jobs=[trial["job"]]))).structured_content
        assert check["status"] == "compiled"

    anyio.run(run)
