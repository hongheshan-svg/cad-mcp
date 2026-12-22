import math

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.joint_loads import LoadState, distribute_loads
from cadmcp.through_fastening import FastenRequest, plan_fastening
from test_through_fastening import kit, setup_stack


def process(**changes):
    return dict(dict(name="trial", basis="synthetic limits", retention_status="supported", retention_basis="trial",
                     installed_min_N=1000, installed_max_N=1200, loss_max_N=80, gain_max_N=40, friction_min=.2,
                     screw_allowable_N=2400, thread_allowable_N=2050, seat_allowable_N=2300, required_overlap_mm=4,
                     nut_thread_loss_mm=.8), **changes)


def state(name, at, force, torque=0):
    return dict(case=name, forces=[dict(at_mm=at, force_N=force)], gravity_m_s2=[0, 0, 0],
                couple_Nmm=[0, 0, torque], design_factor=1.25)


def loaded(tmp_path):
    q, pair = setup_stack(tmp_path)
    q["loading"] = dict(basis="trial", residual_min_N=300, ring_pressure_MPa=40, plate_pressure_MPa=32,
                        states=[state("pull", [31.5, 0, 8], [0, 0, 400]),
                                state("slide", [0, 0, 8], [320, 0, 160], 5040)])
    q["options"] = dict(small=kit(preload=process(), cost=50), large=kit(preload=process(), head=kit()["nut"]))
    return q, pair


def run(q, pair):
    return plan_fastening(FastenRequest.model_validate(q), pair)


def test_offset_pull_and_twisting_change_the_native_job(tmp_path):
    q, pair = loaded(tmp_path)
    result = run(q, pair)
    assert result["scope"] == "preload_trial" and not result["load_verified"]
    assert not result["purchase_authorized"] and not result["production_release"]
    assert result["selected"] == "large" and result["head_side"] == "plate"
    info = result["loading"]
    pull, slide = info["cases"]
    for row, role, xy in [(pull, "opening_site", (31.5, 0)), (slide, "shear_site", (0, -31.5))]:
        loc = info["instances"][row[role]]
        assert loc["at_mm"] == pytest.approx([*xy, 8])
        item, = [t for t in result["trial"]["assembly"]["components"] if t["id"] == loc["bolt"]]
        assert item["place"]["offset"][:2] == pytest.approx(xy)
        assert row["force_residual_N"] < 1e-8 and row["moment_residual_Nmm"] < 1e-8
    assert pull["envelope"]["opening_N"] == pytest.approx(375)
    assert slide["envelope"]["transverse_N"] == pytest.approx(150)
    small = result["candidates"]["small"]
    assert set(small["issues"]) == {"plate_bearing", "empty_preload_window"}
    assert small["window"]["allowed_max_N"] == pytest.approx(math.pi*(4.95**2-3.45**2)*32-415)
    win = result["candidates"]["large"]["window"]
    assert win["required_min_N"] == pytest.approx(880) and win["allowed_max_N"] == pytest.approx(1635)
    assert win["cases"][1]["margins_N"]["slip"] == pytest.approx(24)
    assert result["trial"]["jobs"][2]["part"]["parameters"]["OD"] == 13
    del q["loading"]
    for option in q["options"].values():
        del option["preload"]
    geometry = run(q, pair)
    assert geometry["scope"] == "geometry_only" and geometry["selected"] == "small"
    assert geometry["trial"]["jobs"][2]["part"]["parameters"]["OD"] == 11


def test_all_load_modes_gate_before_price_and_no_geometry_fallback(tmp_path):
    q, pair = loaded(tmp_path)
    large = q["options"]["large"]
    modes = dict(slip=process(installed_min_N=879.999), thread=process(thread_allowable_N=1614.999),
                 retention_unknown=process(retention_status="unknown", retention_basis=None),
                 retention_failed=process(retention_status="failed"), missing_preload=None,
                 thread_rating_not_applicable=process(nut_thread_loss_mm=.901),
                 clamp=process(installed_min_N=754), screw=process(screw_allowable_N=1614),
                 seat=process(seat_allowable_N=1614))
    q["options"] = {name: dict(large, preload=proc) for name, proc in modes.items()}
    result = run(q, pair)
    assert "trial" not in result and "selected" not in result
    for name in modes:
        assert name in result["candidates"][name]["issues"]
    q["options"]["boundary"] = dict(large, preload=process(installed_min_N=880, installed_max_N=1635,
                                                          nut_thread_loss_mm=.9))
    assert run(q, pair)["selected"] == "boundary"


def test_reversing_head_exchanges_seats_but_not_applied_load(tmp_path):
    q, pair = loaded(tmp_path)
    q["ring_access"]["depth_mm"] = 47
    r = run(q, pair)
    assert r["selected"] == "small" and r["head_side"] == "ring"
    dirs = r["candidates"]["small"]["directions"]
    assert dirs["ring"]["issues"] == [] and "plate_bearing" in dirs["plate"]["issues"]
    for row in dirs.values():
        assert row["window"]["cases"][0]["peak_N"] == pytest.approx(1615)


def test_unsupported_inputs_cannot_be_silently_ignored(tmp_path):
    q, pair = loaded(tmp_path)
    states = q["loading"]["states"]
    states.append(state("compress", [0, 0, 8], [0, 0, -200]))
    blocked = run(q, pair)
    assert blocked["loading"]["not_screened"] == ["compress"] and "trial" not in blocked
    states[-1]["case"] = " PULL "
    with pytest.raises(ValidationError, match="duplicate"):
        FastenRequest(**q)
    states.pop()
    states[0]["gravity_m_s2"][2] = -9.81
    with pytest.raises(ValidationError, match="equivalent forces"):
        FastenRequest(**q)
    del q["loading"]
    with pytest.raises(ValidationError, match="preload parameters"):
        FastenRequest(**q)


def test_single_row_does_not_establish_a_flange_plane():
    with pytest.raises(ValueError, match="collinear"):
        distribute_loads([(10, y, 8) for y in (-20, 0, 20)], (0, 0, 1), [], [])


@pytest.mark.parametrize("n", [3, 4, 7, 36])
def test_translated_clocked_ring_matches_closed_form(n):
    # On a uniform circle each centroidal second moment is n*r²/2.
    radius = 53
    angles = [0.37 + math.tau*i/n for i in range(n)]
    points = [(17+radius*math.cos(a), -22+radius*math.sin(a), 8) for a in angles]
    case = state("overhung", [27, -2, 38], [20, 30, 60], 400)
    report, _ = distribute_loads(points, (0, 0, 1), [LoadState(**case)], [])
    # (10,20,30) cross (20,30,60) plus the free torque.
    mx, my, mz = 300, 0, 300
    for (x, y, _), site in zip(points, report["cases"][0]["sites"], strict=True):
        a, b = x-17, y+22
        components = (20-mz*b/radius**2, 30+mz*a/radius**2, 60+2*(mx*b-my*a)/radius**2)
        assert site["force_N"] == pytest.approx([1.25*f/n for f in components])


def test_mcp_trial_and_loaded_skill(svc, tmp_path):
    folder = tmp_path/"ws"
    folder.mkdir(exist_ok=True)
    q, _ = loaded(folder)
    api = init(svc)

    async def run_api():
        async def call(name, **kw):
            return (await api.call_tool("cad_"+name, kw)).structured_content

        route = await call("plan_workflow", specs=[], activities=["through-fastening"])
        assert "nut_thread_loss_mm" in str((await call("get_workflow", topics=route["topics"]))["references"])
        result = await call("plan_through_fastening", request=q)
        assert result["selected"] == "large" and result["scope"] == "preload_trial"
        trial = result["trial"]
        status = await call("preflight_sw_queue", jobs=trial["jobs"], assembly=trial["assembly"],
                            assembly_drawing=trial["assembly_drawing"], quantity_per_assembly=True)
        assert status["status"] == "compiled"
        q["loading"]["plate_pressure_MPa"] = 10
        rejected = await call("plan_through_fastening", request=q)
        assert "trial" not in rejected and rejected["issues"] == ["no_eligible_option"]

    anyio.run(run_api)
