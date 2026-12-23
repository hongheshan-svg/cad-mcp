import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.mate_plate import plan_mate
from cadmcp.through_fastening import FastenRequest, _expected_solids, plan_fastening
from test_mate_plate import option, sample
import retired_entries as retired


def kit(length=24, side="either", cost=100, **changes):
    def end(d):
        return dict(diameter_max_mm=d, height_mm=5, height_error_mm=.1, bearing_min_mm=d-1, relief_max_mm=6.5,
                    tool_diameter_mm=16, extra_axial_mm=12)
    candidate = dict(head_side=side, bolt_thread="trial", nut_thread="trial", profile_verified=True,
                     shank_min_mm=5.5, shank_max_mm=5.7, length_mm=length, length_error_mm=.1,
                     first_full_max_mm=6, tip_loss_max_mm=1, socket_depth_min_mm=5, head=end(11), nut=end(13),
                     gauge_bore_mm=6, basis="trial", safety="pass", residual_risk=1, total_cost_minor=cost,
                     manufacturing_difficulty=2, installation_difficulty=1)
    return dict(candidate, **changes)


def setup_stack(tmp_path):
    pair, data, _, port = sample(tmp_path)
    offer = option(8)
    del offer["thickness_mm"], offer["thickness_error_mm"]
    pair.update(assembly_no="Pair", ring=dict(project=pair["project"], revision=pair["revision"], part_no="P2",
                material="AL6061", basis="trial", cost_basis="same", interface=port.model_dump(),
                minimum_web_mm=3.5, maximum_outer_mm=100, outer_radius_error_mm=.1, bore_radius_error_mm=.1,
                hole_radius_error_mm=.05, center_error_mm=.1, options=dict(one=dict(offer, outer_mm=88))))
    inputs = dict(pair=pair, assembly_no="Joint", bolt_no="G1", nut_no="G2", gauge_material="AL6061",
                  basis="trial", cost_basis="same scope", group=1,
                  ring_access=dict(depth_mm=28, center_keepout_mm=21, obstacles=[]),
                  plate_access=dict(depth_mm=55, center_keepout_mm=21, obstacles=[]),
                  minimum_tail_mm=1, maximum_tail_mm=4.5, tool_gap_mm=.5, radial_offset_mm=.05,
                  minimum_band_mm=1, options=dict(best=kit(), short=kit(20, cost=0), long=kit(28, cost=0),
                    reverse=kit(side="ring", cost=0), bad=kit(cost=0, nut_thread="other"),
                    unknown=kit(cost=0, safety="unknown"), risky=kit(23, cost=0, residual_risk=2),
                    hard=kit(23, manufacturing_difficulty=3), slow=kit(23, installation_difficulty=2)))
    req = FastenRequest(**inputs)
    return inputs, plan_mate(req.pair, data)


def test_joint_limits_direction_and_trial(tmp_path):
    q, pair = setup_stack(tmp_path)
    result = plan_fastening(FastenRequest(**q), pair)
    rows = result["candidates"]
    assert not result["purchase_authorized"] and not result["production_release"] and not result["load_verified"]
    assert result["selected"] == "best" and result["head_side"] == "plate"
    assert rows["best"]["directions"]["ring"]["issues"] == rows["reverse"]["issues"] == ["ring_stroke"]
    assert rows["best"]["projection_mm"] == pytest.approx([2.6, 3.4])
    assert rows["best"]["length_interval_mm"] == pytest.approx([22.4, 25.1])
    assert rows["short"]["issues"] == ["short"] and "long" in rows["long"]["issues"]
    assert rows["bad"]["issues"] == ["thread_pair"] and rows["unknown"]["issues"] == ["safety_unknown"]
    jobs = result["trial"]["jobs"]
    assert [j["drawing"]["title_block"]["Quantity"] for j in jobs] == ["1", "1", "4", "4"]
    components = result["trial"]["assembly"]["components"]
    assert len(components) == 10
    assert components[2]["place"]["offset"][2] == 21 and components[3]["place"]["offset"][2] == 0
    q["ring_access"]["depth_mm"], q["plate_access"]["depth_mm"] = 55, 28
    q["options"] = dict(best=kit())
    reverse = plan_fastening(FastenRequest(**q), pair)
    assert reverse["head_side"] == "ring"
    assert reverse["trial"]["assembly"]["components"][2]["place"]["offset"][2] == -5


def test_inclusive_length_limits_and_adjacent_rejections(tmp_path):
    q, pair = setup_stack(tmp_path)
    for length, expected in ((22.399, "short"), (22.4, None), (25.1, None), (25.101, "long")):
        q["options"] = dict(test=kit(length, side="plate"))
        result = plan_fastening(FastenRequest(**q), pair)
        assert ("trial" in result) == (expected is None)
        assert "trial" not in result["pair"] and "job" not in result["pair"]
        if expected:
            assert expected in result["candidates"]["test"]["issues"]


def test_obstructed_site_and_rejected_offers(tmp_path):
    q, pair = setup_stack(tmp_path)
    q["plate_access"]["obstacles"] = [[-31.5, 8, 1]]
    hold = plan_fastening(FastenRequest(**q), pair)
    assert hold["issues"] == ["no_eligible_option"] and "trial" not in hold
    assert "plate_tool" in hold["candidates"]["best"]["issues"]
    q["plate_access"]["obstacles"] = []
    q["options"] = dict(a=kit(), b=kit(23))
    assert plan_fastening(FastenRequest(**q), pair)["issues"] == ["tied"]
    q["options"] = dict(one=kit(total_cost_minor=None))
    assert plan_fastening(FastenRequest(**q), pair)["issues"] == ["incomplete_comparison"]
    q["options"] = dict(one=kit(first_full_max_mm=16, shank_max_mm=5.9, profile_verified=False))
    q["minimum_band_mm"] = 2
    row = plan_fastening(FastenRequest(**q), pair)["candidates"]["one"]
    assert {"passage", "thread_start", "thread_pair", "plate_seat"} <= set(row["issues"])
    q["group"] = 2
    with pytest.raises(ValidationError):
        FastenRequest(**q)


def test_repeated_hardware_pose_and_geometry_binding(tmp_path):
    q, pair = setup_stack(tmp_path)
    roles = {"RingPlate": "ring", "MatePlate": "plate", "BoltGauge": "bolt", "NutGauge": "nut"}
    q["capture"] = dict(structure="file", structure_sha256="1"*64, assembly_sha256="2"*64, configuration="A",
                        **{v: dict(step=v, sha256="3"*64, native=k, native_sha256="4"*64, configuration="A")
                           for k, v in roles.items()})
    req = FastenRequest(**q)
    solids = _expected_solids(req, pair, req.options["best"])
    del q["capture"]
    trial = plan_fastening(FastenRequest(**q), pair)["trial"]
    parts = {}
    for item in trial["assembly"]["components"]:
        loc = item["place"]
        matrix = matmul(translate(*loc["offset"]), rotate_xyz(*loc["rotate"]))
        parts[item["id"]] = item["source"].split(":")[1], "A", matrix
    good = plan_fastening(req, pair, (parts, solids))
    assert good["capture"]["matched"] and good["capture"]["pairs_checked"] == 45
    bad = plan_fastening(req, pair, (parts, dict(solids, nut=solids["bolt"])))
    assert "nut_export" in bad["capture"]["issues"] and "trial" not in bad
    parts["Nut2"][2][2][3] += .1
    bad = plan_fastening(req, pair, (parts, solids))
    assert "Nut2_pose" in bad["capture"]["issues"] and "trial" not in bad


def test_mcp_routes_and_compiles_gauge_set(svc, tmp_path):
    folder = tmp_path/"ws"
    folder.mkdir(exist_ok=True)
    q, _ = setup_stack(folder)
    api = retired.init(svc)

    async def run():
        async def call(tool, **kw):
            return (await api.call_tool("cad_"+tool, kw)).structured_content

        route = await call("plan_workflow", specs=[], activities=["through-fastening"])
        assert "method/screw-length" in retired.recommended(route["activities"])
        assert "length_interval_mm" in str((await call("get_workflow", topics=route["topics"]))["references"])
        trial = (await call("plan_through_fastening", request=q))["trial"]
        pre = await call("preflight_sw_queue", jobs=trial["jobs"], assembly=trial["assembly"],
                         assembly_drawing=trial["assembly_drawing"], quantity_per_assembly=True)
        assert pre["status"] == "compiled"
        q["pair"]["source"]["sha256"] = "0"*64
        assert "error" in await call("plan_through_fastening", request=q)

    anyio.run(run)
