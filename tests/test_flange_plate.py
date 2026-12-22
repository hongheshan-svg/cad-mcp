import math

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.detailing import plan_part_drawing
from cadmcp.gateway.server import init
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.ring_plate import FlangeRequest, FlangeSize, _solid, measure_ring, plan_ring


def offer(c, w=72, h=70, cost=100, safety="pass", risk=1, make=2, install=1):
    return dict(basis="trial", stock=dict(width_mm=w, height_mm=h, chamfer_mm=c),
                safety=safety, residual_risk=risk, total_cost_minor=cost,
                manufacturing_difficulty=make, installation_difficulty=install)


def inputs():
    return dict(project="Test", revision="A", part_no="Fixture", material="AL6061", basis="trial",
                cost_basis="synthetic", minimum_web_mm=4, maximum_width_mm=74, maximum_height_mm=72,
                edge_error_mm=.1, bore_radius_error_mm=.1, hole_radius_error_mm=.05, center_error_mm=.2,
                interface=dict(bore_mm=30, thickness_mm=8, pcd_mm=62, hole_mm=6.6, count=4, start_deg=45),
                options=dict(deep=offer(18, cost=5), wide=offer(7, w=74), tall=offer(7, h=72),
                             unknown=offer(4, safety="unknown", cost=0), risky=offer(8, risk=2, cost=0),
                             harder=offer(6, make=3), slower=offer(5, install=2),
                             expensive=offer(9, cost=101, make=0), selected=offer(7)))


def test_corner_clearance_and_priorities():
    result = plan_ring(FlangeRequest(**inputs()))
    assert result["selected"] == "selected" and not result["production_release"]
    rows = result["candidates"]
    assert rows["wide"]["issues"] == rows["tall"]["issues"] == ["installation_envelope"]
    assert rows["unknown"]["issues"] == ["safety_unknown"]
    deep = rows["deep"]
    assert deep["issues"] == ["diagonal"]
    assert deep["webs_mm"]["diagonal"] == pytest.approx(53/math.sqrt(2)-31-3.65)
    assert deep["maximum_chamfer_mm"] == pytest.approx(71-math.sqrt(2)*(31+3.65+4))
    job = result["job"]
    part = resolve_part(PartSpec(**job["part"]))
    plan = plan_part_drawing(DrawingSpec(**job["drawing"]), part, frame_left_mm=25)
    pitch, = [d for d in plan.dims if d.ref == "Mount.pcd"]
    assert pitch.extra["pitch_circle"] and "45°" in pitch.text
    assert pitch.at[0] > 0 > pitch.at[1]
    assert pitch.extra["outside_view"]
    assert pitch.extra["label"]["elbow"][0] > pitch.extra["label"]["anchor"][0]
    assert min(math.dist(pitch.at, i.uv) for i in part.holes[-1].instances) == pytest.approx(3.3)
    assert any(d.text == "4×C7" for d in plan.dims)


def test_large_stock_keeps_auto_scale_and_ties_withhold_the_job():
    req = inputs()
    req.update(maximum_width_mm=225, maximum_height_mm=206, options=dict(a=offer(6, w=220, h=200)))
    assert plan_ring(FlangeRequest(**req))["job"]["drawing"]["scale"] == "auto"
    req["options"]["b"] = offer(9)
    tied = plan_ring(FlangeRequest(**req))
    assert tied["issues"] == ["tied"] and "job" not in tied


def test_datum_phase_and_bore_check():
    req = inputs()
    req["interface"]["start_deg"] = 0
    result = plan_ring(FlangeRequest(**req))
    assert "job" not in result
    assert {"x_side", "y_side"} <= set(result["candidates"]["selected"]["issues"])
    req["interface"].update(bore_mm=34, start_deg=45)
    req["options"] = dict(short=offer(30))
    assert "bore_edge_screen" in plan_ring(FlangeRequest(**req))["candidates"]["short"]["issues"]
    req["options"] = dict(flat=offer(35))
    with pytest.raises(ValidationError):
        FlangeRequest(**req)


def test_flange_step_rejects_local_damage_and_equal_volume_phase_change(tmp_path):
    pytest.importorskip("OCP")
    from test_module_board import _write
    from cadmcp.learn.step_pair import _mounted
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    q = inputs()
    req = FlangeRequest(**q)
    port = req.interface
    stock = FlangeSize(width_mm=72, height_mm=70, chamfer_mm=7)
    body = _solid(port, stock)
    mapped = _mounted(body, [[0, 0, 1, 80], [1, 0, 0, 40], [0, 1, 0, -70]])
    q.pop("interface")
    q["reference"] = _write(tmp_path/"source.step", mapped)
    q["built"] = _write(tmp_path/"result.step", body)
    source = (tmp_path/"source.step").read_bytes()
    result = plan_ring(FlangeRequest(**q), source, (tmp_path/"result.step").read_bytes())
    assert result["interface"] == port.model_dump() and result["reference"]["chamfer_mm"] == 7
    assert result["export_check"]["matched"] and "job" in result
    changed = _solid(port.model_copy(update=dict(start_deg=35)), stock)
    q["built"] = _write(tmp_path/"wrong.step", changed)
    result = plan_ring(FlangeRequest(**q), source, (tmp_path/"wrong.step").read_bytes())
    assert result["issues"] == ["export_mismatch"] and "job" not in result
    cut = BRepAlgoAPI_Cut(body, BRepPrimAPI_MakeBox(gp_Pnt(-37, -2, 2), 2, 4, 4).Solid())
    _write(tmp_path/"notch.step", cut.Shape())
    with pytest.raises(ValueError, match="unmodelled"):
        measure_ring((tmp_path/"notch.step").read_bytes(), clipped=True)


def test_packaged_flange_workflow(svc):
    api = init(svc)

    async def run():
        async def call(tool, **data):
            return (await api.call_tool("cad_"+tool, data)).structured_content
        route = await call("plan_workflow", specs=[], activities=["flange-plate"])
        assert "cad_plan_flange_plate" in route["activities"]["suggested_tools"]
        refs = (await call("get_workflow", topics=route["topics"]))["references"]
        assert "maximum_chamfer_mm" in str(refs)
        trial = await call("plan_flange_plate", request=inputs())
        pre = await call("preflight_sw_queue", jobs=[trial["job"]])
        assert pre["status"] == "compiled"

    anyio.run(run)
