import anyio
import pytest
from pydantic import ValidationError

from cadmcp.design_workflow import plan_workflow
from cadmcp.gateway.server import init
from cadmcp.ir import PartSpec
from cadmcp.joint_preload import JointPreload, screen_joint_preload
from cadmcp.library import Library
import retired_entries as retired


def site(x, plate="Jaw"):
    return dict(plate=plate, tap="Bed", entry_mm=[x, 0, 0], inward=[0, 0, -1],
                drill_diameter_mm=5, drill_depth_mm=15, clearance_diameter_mm=6.6,
                web_mm=9.4, seat_diameter_mm=11, seat_depth_mm=8.6)


def process(name="baseline", **kw):
    return dict(dict(name=name, screw_code="M6x20", basis="synthetic data",
                     retention_status="supported", retention_basis="test fixture",
                     installed_min_N=2400, installed_max_N=3000, loss_max_N=400, gain_max_N=100,
                     friction_min=.2, screw_allowable_N=5000, thread_allowable_N=4200,
                     required_overlap_mm=6, seat_allowable_N=4000, process_cost=3), **kw)


def request(**kw):
    joint = dict(basis="test only", prefix="Test", gauge_material="S45C", gauge_density_kg_m3=7850,
                 sites=[site(0), site(50)], tap_type="through", thread_depth_mm=15, thread_depth_error_mm=.1,
                 pilot_depth_error_mm=.1, grip_error_mm=.1, tap_entry_loss_mm=1, tap_end_loss_mm=1,
                 major_mm=6, pitch_mm=1, head_diameter_mm=10, head_height_mm=6, radial_allowance_mm=.1,
                 recess_allowance_mm=.1, min_tip_reserve_mm=.5, min_overlap_mm=6,
                 options=[dict(code=f"M6x{i}", length_mm=i, length_error_mm=.2,
                               full_start_mm=1, tip_loss_mm=1, unit_cost=2) for i in (16, 20, 25)])
    data = dict(joint=joint, evidence="trial", basis="per fastener, factored", residual_min_N=200,
                loads=[dict(case="pull", opening_N=800, transverse_N=20),
                       dict(case="slide", opening_N=200, transverse_N=340)], processes=[process()])
    return JointPreload.model_validate({**data, **kw})


def test_preload_window_intersects_cases_before_selection():
    report = screen_joint_preload(request())
    assert report["status"] == "trial_only" and report["selected"] is None and report["trial"] == 0
    row, = report["processes"]
    assert (row["required_min_N"], row["allowed_max_N"], row["reserve_N"]) == (2300, 3100, 100)
    pull, slide = row["cases"]
    assert pull["peak_N"] == 3900 and pull["remaining_N"] == 1200
    assert pull["margins_N"]["seat"] == 100 and slide["margins_N"]["slip"] == 20
    assert not report["production_release"]


def test_safety_and_geometry_before_cost():
    rows = [process("short", screw_code="M6x16", process_cost=0),
            process("failed", retention_status="failed", process_cost=0),
            process("overload", installed_max_N=3200, process_cost=0),
            process("loss", loss_max_N=600, process_cost=1),
            process("expensive"), process("low", process_cost=2)]
    result = screen_joint_preload(request(evidence="documented", processes=rows))
    assert result["status"] == "review_only" and result["selected"] == 5 and result["trial"] is None
    short, failed, high, low, a, b = result["processes"]
    assert "insufficient_overlap" in short["failures"] and "retention_failed" in failed["failures"]
    assert high["cases"][0]["failures"] == ["seat"] and low["cases"][1]["failures"] == ["slip"]
    assert result["cost_compared"] and b["total_cost"] == 8 and a["total_cost"] == 10
    rows[5]["process_cost"] = None
    result = screen_joint_preload(request(evidence="documented", processes=rows))
    assert not result["cost_compared"] and result["selected"] == 4


def test_insufficient_evidence_and_inapplicable_rating():
    doc = screen_joint_preload(request(loads=[], processes=[], residual_min_N=None))
    assert set(doc["missing"]) == {"loads", "processes", "residual_min_N"}
    assert doc["status"] == "incomplete" and doc["selected"] is None and not doc["processes"]
    result = screen_joint_preload(request(processes=[process(retention_status="unknown")]))
    assert result["missing"] == ["retention_basis"] and result["trial"] is None
    result = screen_joint_preload(request(processes=[process(required_overlap_mm=9)]))
    assert result["status"] == "conflict"
    assert "thread_rating_not_applicable" in result["processes"][0]["failures"]
    assert result["inspection"] is None


def test_inspection_tracks_screened_length_not_cheapest_geometry():
    data = request().model_dump(mode="json")
    opts = data["joint"]["options"]
    opts.append(dict(opts[1], code="M6x21", length_mm=21, unit_cost=4))
    data["processes"] = [process(retention_status="failed"), process("second", screw_code="M6x21")]
    result = screen_joint_preload(JointPreload.model_validate(data))
    assert result["trial"] == 1 and result["inspection"]["inspection_only"]
    assert result["inspection"]["part"]["parameters"]["Length"] == 21


def test_separation_no_negative_friction_and_no_solution():
    result = screen_joint_preload(request(loads=[dict(case="peak", opening_N=2500, transverse_N=5)]))
    row, = result["processes"]
    assert "empty_preload_window" in row["failures"] and result["status"] == "conflict"
    case, = row["cases"]
    assert case["margins_N"]["slip"] == -5 and case["remaining_N"] == -500
    assert set(case["failures"]) == {"clamp", "slip", "seat", "thread", "screw"}


@pytest.mark.parametrize("kw", [dict(screw_code="other"), dict(installed_min_N=5000), dict(friction_min=0),
                                dict(retention_basis=None), dict(loss_max_N=-1), dict(seat_allowable_N=True),
                                dict(screw_allowable_N=float("inf")), dict(basis=" ")])
def test_bad_process(kw):
    with pytest.raises(ValidationError):
        request(processes=[process(**kw)])


def test_distinct_instances_and_cases():
    data = request().model_dump(mode="json")
    data["joint"]["sites"][1]["plate"] = "Another"
    with pytest.raises(ValidationError):
        JointPreload.model_validate(data)
    with pytest.raises(ValidationError):
        request(loads=[dict(case="zero", opening_N=0, transverse_N=0)])
    with pytest.raises(ValidationError):
        request(processes=[process(), process("BASELINE")])


def test_mcp(svc):
    server = retired.init(svc)
    part = PartSpec(name="Plate", part_no="Test", title="试板", material="Q235",
                    base=dict(type="extrude", profile=dict(shape="rect", width=80, height=40), thickness=10))
    assert "counterbore-joint#受力前提与判据" not in plan_workflow([part], Library.default())["topics"]
    flow = plan_workflow([part], Library.default(), activities=["joint-preload"])
    assert "method/joint-preload" in retired.recommended(flow["activities"])
    assert "counterbore-joint#受力前提与判据" in flow["topics"]

    async def run():
        tool = next(t for t in await server.list_tools() if t.name == "cad_screen_joint_preload")
        assert tool.annotations.read_only_hint
        req = request()
        res = await server.call_tool(tool.name, {"request": req.model_dump(mode="json")})
        assert res.structured_content == screen_joint_preload(req)

    anyio.run(run)
