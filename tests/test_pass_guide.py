"""Independent process inputs, counterexamples and the MCP to SW compilation path."""
import anyio
import pytest

from cadmcp.detailing import plan_part_drawing
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.gateway.server import init
from cadmcp.ir.resolve import resolve_part
from cadmcp.pass_guide import PassGuide, plan_pass_guide
import retired_entries as retired


def request(**changes):
    values = dict(project="GuideTrial", revision="T1", part_no="AI-GUIDE-01", material="AL6061",
                  product_source="独立模拟外宽公差带", process_source="模拟直通工艺及试件毛坯", centered_parallel=True,
                  product_min_mm=41.8, product_max_mm=42.2, min_side_gap_mm=.4, max_total_play_mm=1.6,
                  width_deviation_mm=.1, length_mm=148, side_mm=9, floor_mm=6, depth_mm=8)
    return PassGuide(**{**values, **changes})


def test_recompute_new_product_and_render_notes():
    for shift, width in [(0, 43.1), (7.5, 50.6)]:
        plan = plan_pass_guide(request(product_min_mm=41.8 + shift, product_max_mm=42.2 + shift))
        assert plan["status"] == "hold" and not plan["production_release"]
        assert plan["minimum_side_gap_mm"] == .4 and plan["maximum_total_play_mm"] == 1.4
        job = DrawingJob.model_validate(plan["jobs"][0])
        assert job.drawing.title_block["designer"] == "AI"
        part = resolve_part(job.part)
        assert part.parameters["Outside"] == pytest.approx(width + 18)
        assert part.parameters["TrackL"] == 148 and part.parameters["Thick"] == 14
        sheet = plan_part_drawing(job.drawing, part, frame_left_mm=25)
        dims = {d.ref: d for d in sheet.dims}
        assert dims["Channel.width"].value == pytest.approx(width)
        assert dims["Channel"].text == "通槽 深8"
        assert "ord:top.x=0" not in dims and "ord:top.y=0" in dims
        assert str(width) in str(sheet.notes) and "[[=" not in str(sheet.notes)


def test_limits_and_unverified_pose():
    exact = plan_pass_guide(request(max_total_play_mm=1.4))
    assert exact["nominal_limits_mm"] == [43.1, 43.1] and exact["jobs"]
    tight = plan_pass_guide(request(max_total_play_mm=1.0))
    assert tight["status"] == "infeasible" and tight["conflict_mm"] == .4 and not tight["jobs"]
    unknown = plan_pass_guide(request(centered_parallel=False))
    assert unknown["status"] == "unproven" and not unknown["jobs"]
    for bad in (dict(product_min_mm=43), dict(depth_mm=-1), dict(product_source=" "),
                dict(width_deviation_mm=18), dict(centered_parallel="yes"), dict(max_total_play_mm=True)):
        with pytest.raises(ValueError):
            request(**bad)


def test_mcp_can_preflight_the_returned_job(svc):
    server = retired.init(svc)

    async def run():
        result = await server.call_tool("cad_plan_pass_guide", {"request": request().model_dump()})
        check = await server.call_tool("cad_preflight_sw_queue", {"jobs": result.structured_content["jobs"]})
        assert check.structured_content["status"] == "compiled"
        assert len(check.structured_content["documents"]) == 2
    anyio.run(run)


def test_family_extremes_and_provenance_without_a_cad_kernel():
    import math
    from cadmcp.product_family import GuideTrial, ProductFamily, _limits, _peak, _screen

    assert _peak(4, 3, math.radians(60)) == pytest.approx(5)
    trial = GuideTrial(part_no="P", material="AL6061", basis="simulation", length_mm=80, side_mm=10,
                       depth_mm=12, floor_mm=6, length_loss_mm=2, depth_loss_mm=1, center_error_mm=.2,
                       profile_error_mm=.1, yaw_deg=2, nominal_increment_mm=.1, width_deviation_mm=.05)
    row = dict(size_xyz_mm=[60, 20, 9])
    _screen(row, trial, .25, 6)
    assert not row["issues"]
    for i in range(201):
        angle = math.radians(i/100)
        assert row["minimum_span_mm"] <= 20*math.cos(angle) - 60*math.sin(angle) - .2
        assert row["centered_envelope_mm"] >= 20*math.cos(angle) + 60*math.sin(angle) + .6
    variant = dict(name="A", file="p.step", sha256="0"*64, pose_basis="given",
                   transform=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0])
    args = dict(project="P", revision="1", process="flow.pptx", process_sha256="1"*64,
                variants=[variant], pages=[2], count_anchor="2/3/1", gap_anchor="2/4/1")
    for change in [dict(operation_anchor="2/3/1"), dict(variants=[variant, dict(variant, name="B")]),
                   dict(variants=[variant, dict(variant, name="a", sha256="2"*64)])]:
        with pytest.raises(ValueError):
            ProductFamily(**{**args, **change})
    request = ProductFamily(**args)
    for count, gap in [("兼容3款产品", "单侧间隙≥4 cm"), ("兼容3款或4款", "单侧间隙≥2 mm"),
                       ("兼容3款产品", "单侧间隙≤2 mm"), ("兼容3款产品", "单侧间隙≥2 mm 或另议")]:
        with pytest.raises(ValueError):
            _limits(request, {"2/3/1": count, "2/4/1": gap})
