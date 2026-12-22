import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.ir.assembly_resolve import apply, translate
from cadmcp.mate_plate import MateRequest, _solid, _verify, plan_mate
from cadmcp.ring_plate import RingInterface, _solid as ring_solid
from test_module_board import _write


def option(t, cost=12, safety="pass", risk=1):
    return dict(thickness_mm=t, thickness_error_mm=.1, safety=safety, residual_risk=risk,
                total_cost_minor=cost, manufacturing_difficulty=1, installation_difficulty=2, basis="trial")


def inputs(ref):
    return dict(project="Example", revision="A", part_no="P1", material="AL6061", basis="trial",
                cost_basis="same scope", source=dict(ref, outward="+z"),
                passages=[dict(source_diameter_mm=d, count=n, envelope_mm=e, radial_clearance_mm=.1)
                          for d, n, e in [(6.3, 4, 5.9), (42, 1, 41)]],
                drill_increment_mm=.5, stock_increment_mm=5, min_web_mm=4, support_band_mm=1,
                source_radius_error_mm=.05, hole_radius_error_mm=.05, position_error_mm=.15, edge_error_mm=.1,
                maximum_width_mm=100, maximum_height_mm=100, stack_min_mm=15.5, stack_max_mm=19,
                source_thickness_error_mm=.1, options=dict(thin=option(7), match=option(8),
                thick=option(11), cheap=option(9, 0, "unknown"), higher=option(10, 1, risk=2)))


def sample(tmp_path):
    pytest.importorskip("OCP")
    port = RingInterface(count=4, bore_mm=42, pcd_mm=63, thickness_mm=8, start_deg=0, hole_mm=6.3)
    body = ring_solid(port, 88)
    ref = _write(tmp_path/"source.step", body)
    return inputs(ref), (tmp_path/"source.step").read_bytes(), body, port


def test_apertures_clearance_stack_and_reconstruction(tmp_path):
    q, data, _, _ = sample(tmp_path)
    result = plan_mate(MateRequest(**q), data)
    assert result["selected"] == "match" and result["width_mm"] == result["height_mm"] == 85
    assert result["candidates"]["thin"]["issues"] == result["candidates"]["thick"]["issues"] == ["stack"]
    assert result["candidates"]["cheap"]["issues"] == ["safety_unknown"]
    assert result["candidates"]["match"]["stack_mm"] == pytest.approx([15.8, 16.2])
    assert not result["production_release"] and not result["purchase_authorized"]
    assert [h["diameter_mm"] for h in result["holes"]] == [6.5]*4+[42]
    assert result["holes"][0]["mate_radial_margin_mm"] == 0
    assert all(h["obstruction_mm3"] < 1e-7 for h in result["holes"])
    assert result["job"]["drawing"]["hole_table"]
    for delta in [0, 1]:
        shape = _solid(85, 85, 8+delta, result["holes"])
        q["built"] = _write(tmp_path/"out.step", shape)
        check = plan_mate(MateRequest(**q), data, (tmp_path/"out.step").read_bytes())
        assert check["export_check"]["matched"] is (delta == 0)
        assert ("job" in check) is (delta == 0)


def test_opposite_face_is_not_mirrored(tmp_path):
    pytest.importorskip("OCP")
    from cadmcp.learn.step_pair import _mounted

    holes = [dict(xy_mm=xy, diameter_mm=6.3) for xy in [[-20, -10], [-20, 10], [20, -10]]]
    shape = _solid(90, 60, 8, holes)
    rotated = _mounted(shape, [[0, 1, 0, 52], [0, 0, 1, -12], [1, 0, 0, 17]])
    q = inputs(_write(tmp_path/"shift.step", rotated))
    q["source"]["outward"] = "-y"
    q["passages"] = [dict(q["passages"][0], count=3)]
    result = plan_mate(MateRequest(**q), (tmp_path/"shift.step").read_bytes())
    pose = result["source_from_plate_mm"]
    assert apply(pose, [0, 0, 1]) == pytest.approx([52, -13, 17])
    for h in result["holes"]:
        assert apply(pose, [*h["xy_mm"], 0]) == pytest.approx(h["source_center_mm"])
    assert sorted(h["xy_mm"] for h in result["holes"]) == [[-20, -10], [-20, 10], [20, 10]]


def test_internal_groove_not_visible_at_either_end(tmp_path):
    q, _, body, _ = sample(tmp_path)
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    tool = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(31.5, 0, 2), gp_Dir(0, 0, 1)), 4, 3).Solid()
    altered = BRepAlgoAPI_Cut(body, tool).Shape()
    q["source"] = dict(_write(tmp_path/"groove.step", altered), outward="+z")
    with pytest.raises(ValueError, match="support band"):
        plan_mate(MateRequest(**q), (tmp_path/"groove.step").read_bytes())


def test_no_guessed_holes_or_oversized_blank(tmp_path):
    q, data, _, _ = sample(tmp_path)
    q["maximum_width_mm"] = 85
    result = plan_mate(MateRequest(**q), data)
    assert result["issues"] == ["installation_envelope"] and "job" not in result
    q["passages"][0]["envelope_mm"] = 6.3
    with pytest.raises(ValueError, match="envelope"):
        plan_mate(MateRequest(**q), data)
    q["passages"].pop()
    with pytest.raises(ValueError, match="all circular"):
        plan_mate(MateRequest(**q), data)
    q["passages"] *= 2
    with pytest.raises(ValidationError):
        MateRequest(**q)


def test_assembly_readback_requires_both_poses_and_exports(tmp_path):
    from types import SimpleNamespace

    q, data, body, _ = sample(tmp_path)
    report = plan_mate(MateRequest(**q), data)
    plate = _solid(85, 85, 8, report["holes"])
    exports = dict(ring=body, plate=plate)
    capture = SimpleNamespace(**{k: SimpleNamespace(native=k, configuration="A") for k in exports})

    def verify(z, placed):
        parts = dict(source=("ring", "A", translate(0, 0, 0)), board=("plate", "A", translate(0, 0, z)))
        return _verify(capture, (parts, placed), body, plate, report["source_from_plate_mm"], report["holes"])

    clear = verify(8, exports)
    assert clear["matched"] and clear["overlap_mm3"] == 0 and max(clear["axis_errors_mm"]) < 1e-6
    assert verify(9, exports)["errors"] == ["plate_pose"]
    assert verify(8, dict(exports, plate=body))["errors"] == ["plate_export"]


def test_mcp_source_binding_and_joint_preflight(svc, tmp_path):
    folder = tmp_path/"ws"
    folder.mkdir(exist_ok=True)
    q, _, _, port = sample(folder)
    offer = option(8)
    del offer["thickness_mm"], offer["thickness_error_mm"]
    q.update(assembly_no="Test", ring=dict(project="Example", revision="A", part_no="P2", material="AL6061",
             basis="trial", cost_basis="same", interface=port.model_dump(), minimum_web_mm=3.5,
             maximum_outer_mm=100, outer_radius_error_mm=.1, bore_radius_error_mm=.1,
             hole_radius_error_mm=.05, center_error_mm=.1, options=dict(trial=dict(offer, outer_mm=88))))
    api = init(svc)

    async def run():
        async def call(tool, **kw):
            return (await api.call_tool("cad_"+tool, kw)).structured_content

        route = await call("plan_workflow", specs=[], activities=["mate-plate"])
        assert "cad_plan_mate_plate" in route["activities"]["suggested_tools"]
        assert "source_from_plate_mm" in str((await call("get_workflow", topics=route["topics"]))["references"])
        trial = (await call("plan_mate_plate", request=q))["trial"]
        assert trial["source_check"]["matched"]
        assert trial["assembly_drawing"]["assembly_rim"] == dict(component="Source", axis="z", diameter_mm=88)
        pre = await call("preflight_sw_queue", jobs=trial["jobs"], assembly=trial["assembly"],
                         assembly_drawing=trial["assembly_drawing"], quantity_per_assembly=True)
        assert pre["status"] == "compiled"
        q["ring"]["interface"]["start_deg"] = 30
        assert "error" in await call("plan_mate_plate", request=q)
        q["source"]["sha256"] = "0"*64
        assert "error" in await call("plan_mate_plate", request=q)

    anyio.run(run)
