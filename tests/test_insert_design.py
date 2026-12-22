import json
from pathlib import Path

import anyio
import pytest

from cadmcp.gateway import server
from cadmcp.insert_design import InsertDesign, size_insert


def example():
    return json.loads((Path(__file__).parents[1]/"examples/hollow_insert.json").read_text("utf8"))


def test_interface_sizing_and_rounding():
    req = example()
    result, shape = size_insert(InsertDesign(**req))
    assert shape and not result["production_release"]
    assert result["min_nominal_bore_mm"] == 10.33
    assert result["max_nominal_bore_mm"] == 10.85
    assert result["trial_bore_mm"] == 10.4
    assert result["worst_radial_gap_mm"] == .135
    assert result["radial_wall_by_band_mm"] == [6.225, 1.725]
    assert result["critical_outer_index"] == 1
    assert result["required_outer_diameter_by_band_mm"] == [13.55, 15.55]
    req["passage"]["diameter_increment_mm"] = .01
    req["minimum_radial_wall_mm"] = 1.76
    result, shape = size_insert(InsertDesign(**req))
    assert shape and result["trial_bore_mm"] == result["max_nominal_bore_mm"] == 10.33


def test_opening_crosses_od_shoulder():
    req = example()
    del req["passage"]
    req.update(bore_mm=10.4, opening=dict(side="low_x", length_mm=7, diameter_gain_mm=2))
    result, shape = size_insert(InsertDesign(**req))
    assert shape["bore"] == [(0, 6.2), (7, 5.2), (21.5, 5.2)]
    assert result["radial_wall_by_band_mm"] == [5.225, 2.225]


@pytest.mark.parametrize("wall,issue", [(1.75, "diameter_grid_exceeds_wall_limit"),
                                         (2, "no_clearance_wall_solution")])
def test_infeasible_requests_have_no_operations(wall, issue):
    result = server.cad_design_hollow_insert(InsertDesign(**dict(example(), minimum_radial_wall_mm=wall)))
    assert result["issues"] == [issue] and "solidworks" not in result


@pytest.mark.parametrize("case", ["both", "neither", "gap", "oversize", "name"])
def test_invalid_design(case):
    req = example()
    if case == "both":
        req["bore_mm"] = 10
    elif case == "neither":
        del req["passage"]
    elif case == "gap":
        req["outer"][1]["start_mm"] += .1
    elif case == "name":
        req["part"] = "Demo\nother"
    else:
        req["opening"]["length_mm"] = 21.5
    with pytest.raises(ValueError):
        InsertDesign(**req)


def test_new_mcp_design_without_reference(svc):
    pytest.importorskip("OCP")
    api = server.init(svc)

    async def run():
        tool = next(t for t in await api.list_tools() if t.name == "cad_design_hollow_insert")
        assert tool.annotations.read_only_hint
        reply = await api.call_tool(tool.name, {"request": example()})
        result = reply.structured_content
        assert result["ok"] and not result["issues"]
        plan = result["solidworks"]
        assert plan["status"] == "offline_replayed" and not plan["executed"]
        assert plan["profiles"]["volume_mm3"] == pytest.approx(3226.022956155)
        assert plan["drawing"]["status"] == "offline_planned"
        assert "Demo-Flanged-01" in plan["drawing"]["preview_svg"]
        assert plan["operations"][2]["args"]["properties"]["DesignedBy"] == "AI"
        assert not plan["drawing"]["production_release"]

    anyio.run(run)


@pytest.mark.parametrize("pm", [0, .03, .04])
def test_sizing_deviation_matches_native_and_preview(pm):
    pytest.importorskip("OCP")
    from cadmcp.adapters.solidworks.review_run import compile_stages

    req = example()
    req.pop("passage")
    req.update(bore_pm_mm=pm, bore_mm=10.4)
    plan = server.cad_design_hollow_insert(InsertDesign(**req))["solidworks"]
    stages, names = compile_stages(plan)
    ops = stages[1]
    targets = ops[-3].args["targets"]
    dims = [op.args for op in ops if op.op == "overall_dimension"]
    for rows in (targets, dims):
        assert len(rows) == 7
        assert [t["ref"] for t in rows if "plus_minus_mm" in t] == (["turned_B1_1"] if pm else [])
        if pm:
            assert next(t for t in rows if t["ref"] == "turned_B1_1")["plus_minus_mm"] == pm
    preview = plan["drawing"]["preview_svg"]
    assert (f"Φ10.4±{pm:g}" in preview) == bool(pm)
    assert "±0<" not in preview
    assert "试算" in ops[-1].args["expected_notes"][-1]
    other = server.cad_design_hollow_insert(InsertDesign(**dict(req, bore_pm_mm=.02)))["solidworks"]
    assert other["profiles"] == plan["profiles"]
    assert compile_stages(other)[1] != names


@pytest.mark.parametrize("wall,expected", [(1.5, "offline_planned"), (2, "design_withheld")])
def test_design_cli_without_step_or_sw(tmp_path, monkeypatch, capsys, wall, expected):
    pytest.importorskip("OCP")
    from cadmcp.cli import main
    from cadmcp.gateway import cad_owner

    monkeypatch.setattr(server, "_svc", None)
    monkeypatch.setattr(cad_owner, "acquire", lambda mode: pytest.fail("unexpected SW access"))
    path = tmp_path / "design.json"
    path.write_text(json.dumps(dict(example(), minimum_radial_wall_mm=wall)), "utf8")
    rc = main(["turned-review", str(path), "--workspace", str(tmp_path), "--component", "design"]
              + (["--execute-existing"] if wall == 2 else []))
    report = json.loads(capsys.readouterr().out)
    assert report["stage"] == expected and not report["executed"]
    assert report["sizing"]["trial_bore_mm"] == 10.4
    if wall == 2:
        assert rc == 1 and "files" not in report
        assert "no_clearance_wall_solution" in report["sizing"]["issues"]
    else:
        assert rc == 0 and len(report["files"]) == 3
        assert report["sizing"]["worst_radial_gap_mm"] == .135


def choices():
    return json.loads((Path(__file__).parents[1]/"examples/hollow_insert_choices.json").read_text("utf8"))


def test_outer_choice_reaches_geometry_and_drawing():
    pytest.importorskip("OCP")
    req = InsertDesign(**choices())
    result = server.cad_design_hollow_insert(req)
    assert result["ok"] and not result["issues"]
    selection = result["outer_selection"]
    assert req.outer[1].diameter_mm == 16
    assert selection["selected_index"] == 4
    assert [row["issues"] for row in selection["choices"]] == [
        ["diameter_grid_exceeds_wall_limit"], ["seat_installation_gap"], ["seat_annular_support"], [], []]
    assert selection["choices"][4]["installation_margin_mm"] == 0
    assert "无额外余量" in result["seat_review"]["preview_svg"]
    assert result["seat_review"]["paths"]["low_x"]["analysis_envelope_overlap_mm3"] == pytest.approx(0.)
    plan = result["solidworks"]
    assert plan["profiles"]["outer"][-1][1] == 8.01
    assert "Φ16.02" in plan["drawing"]["preview_svg"]
    dims = plan["drawing"]["operations"][-3]["args"]["targets"]
    assert next(d["value"] for d in dims if d["ref"] == "insert_od_2") == 16.02
    assert not result["production_release"]


def test_no_feasible_choice_never_compiles():
    pytest.importorskip("OCP")
    data = choices()
    data["outer_choices"] = data["outer_choices"][:3]
    result = server.cad_design_hollow_insert(InsertDesign(**data))
    assert result["outer_selection"]["selected_index"] is None
    assert "no_feasible_outer_choice" in result["issues"] and "solidworks" not in result
    assert result["outer_selection"]["choices"][0]["issues"] == ["diameter_grid_exceeds_wall_limit"]


def test_cost_tie_prefers_fewer_changes_then_source_order():
    from cadmcp.insert_design import select_insert

    data = choices()
    data["outer_choices"][3]["unit_cost"] = 8
    data["outer_choices"].append(dict(diameters_mm=[23, 16.01], unit_cost=8))
    selected, report, _ = select_insert(InsertDesign(**data))
    assert report["outer_selection"]["selected_index"] == 4
    assert selected.outer[1].diameter_mm == 16.02


@pytest.mark.parametrize("diameters", [[23], [16, 23], [23, 23], [23, 16.1], [23, 16, 17]])
def test_choice_cannot_change_topology_or_repeat(diameters):
    data = choices()
    data["outer_choices"][-1]["diameters_mm"] = diameters
    with pytest.raises(ValueError):
        InsertDesign(**data)


def ring():
    return json.loads((Path(__file__).parents[1]/"examples/hollow_insert_chamfer.json").read_text("utf8"))


@pytest.mark.parametrize("length", [5.5, 6.5, 11.0])
def test_four_chamfers_design_to_drawing(length):
    import math
    pytest.importorskip("OCP")
    from cadmcp.adapters.solidworks.review_run import compile_stages

    req = ring()
    req["outer"][0]["end_mm"] = length
    result = server.cad_design_hollow_insert(InsertDesign(**req))
    assert result["ok"] and result["trial_bore_mm"] == 25.1
    assert result["end_review"]["min_straight_mm"] == pytest.approx(length-1.1)
    assert result["end_review"]["min_flat_width_mm"] == 1.3
    plan = result["solidworks"]
    profile = plan["profiles"]
    assert profile["center_mm"][0] == pytest.approx(length/2)
    # In a transverse cut the two radial losses sum to 2*t and the
    # mean radius stays constant. Integrate the two triangular losses.
    assert profile["volume_mm3"] == pytest.approx(math.pi*(15+12.55)*((15-12.55)*length-2*.5**2))
    stages, _ = compile_stages(plan)
    drawing = stages[1]
    dims = drawing[-3].args["targets"]
    assert [d["value"] for d in dims] == [length, 25.1, 30]
    assert 253.5 < dims[0]["pos"][1] <= 260
    assert dims[1]["plus_minus_mm"] == .02
    for message in ("0.5 × 45°", "最大退让试算值 0.55 mm"):
        assert message in plan["drawing"]["preview_svg"]
        assert any(message in note for note in drawing[-1].args["expected_notes"])


def test_limit_consumes_straight_or_end_land():
    req = ring()
    req["outer"][0]["end_mm"] = 1.1
    report, shape = size_insert(InsertDesign(**req))
    assert shape is None and "chamfers_consume_straight" in report["issues"]
    req = ring()
    req["minimum_radial_wall_mm"] = 1.300001
    report, shape = size_insert(InsertDesign(**req))
    assert not shape and report["issues"] == ["no_clearance_wall_solution"]
    req["minimum_radial_wall_mm"] = 1.3
    assert size_insert(InsertDesign(**req))[1]


@pytest.mark.parametrize("case", ["oversize", "opening", "stepped"])
def test_incompatible_chamfer_spec(case):
    req = ring()
    if case == "oversize":
        req["end_chamfer"]["maximum_mm"] = .49
    elif case == "opening":
        req["opening"] = example()["opening"]
    else:
        req["outer"] = example()["outer"]
    with pytest.raises(ValueError):
        InsertDesign(**req)


def stack_example():
    return json.loads((Path(__file__).parents[1]/"examples/hollow_insert_stack.json").read_text("utf8"))


def test_stack_selects_valid_length_and_binds_tolerance():
    pytest.importorskip("OCP")
    from cadmcp.adapters.solidworks.review_run import compile_stages

    req = InsertDesign(**stack_example())
    report = server.cad_design_hollow_insert(req)
    review = report["stack_review"]
    assert req.outer[0].end_mm == 5.5
    assert review["nominal_length_interval_mm"] == [6.49, 6.51]
    assert review["selected_index"] == 1
    assert [r["issues"] for r in review["choices"]] == [
        ["stack_too_short", "straight_too_short"], [], ["stack_too_tall"]]
    chosen = review["choices"][1]
    assert chosen["height_interval_mm"] == [39.91, 40.09]
    assert chosen["height_margin_mm"] == .01
    assert chosen["min_straight_mm"] == report["end_review"]["min_straight_mm"] == 5.35
    plan = report["solidworks"]
    assert plan["profiles"]["outer"][-1][0] == 6.5
    stages, _ = compile_stages(plan)
    drawing = stages[1]
    target = drawing[-3].args["targets"][0]
    assert target["value"] == 6.5 and target["plus_minus_mm"] == .05
    assert any(op.op == "overall_dimension" and op.args.get("plus_minus_mm") == .05 for op in drawing)
    assert "6.5±0.05" in plan["drawing"]["preview_svg"]
    assert any("39.91～40.09" in s for s in drawing[-1].args["expected_notes"])


@pytest.mark.parametrize("change,interval", [
    (dict(length_pm_mm=.061), None),
    (dict(lengths_mm=[5.5, 11]), [6.49, 6.51]),
    (dict(min_straight_mm=5.36), [6.51, 6.51]),
])
def test_infeasible_stack_never_draws(change, interval):
    data = stack_example()
    data["axial_stack"].update(change)
    report = server.cad_design_hollow_insert(InsertDesign(**data))
    assert report["issues"] == ["no_feasible_spacer_length"] and "solidworks" not in report
    assert report["stack_review"]["selected_index"] is None
    assert report["stack_review"]["nominal_length_interval_mm"] == interval


def test_stack_boundary_and_fixed_datum():
    from cadmcp.insert_design import select_insert

    data = stack_example()
    data["outer"][0].update(start_mm=-3, end_mm=2.5)
    data["axial_stack"].update(lengths_mm=[5.5, 6.49, 6.51, 6.5], min_straight_mm=5.35)
    chosen, report, profile = select_insert(InsertDesign(**data))
    assert chosen.outer[0].start_mm == -3 and chosen.outer[0].end_mm == 3.5
    assert report["stack_review"]["choices"][1]["issues"] == ["straight_too_short"]
    assert report["stack_review"]["choices"][2]["issues"] == []
    assert report["stack_review"]["selected_index"] == 3
    assert profile["center_mm"][0] == pytest.approx(.25)


@pytest.mark.parametrize("change", [dict(other_min_mm=34), dict(height_max_mm=39),
                                    dict(lengths_mm=[6.5]), dict(lengths_mm=[5.5, 5.5])])
def test_stack_rejects_bad_limits_and_missing_baseline(change):
    data = stack_example()
    data["axial_stack"].update(change)
    with pytest.raises(ValueError):
        InsertDesign(**data)


def offers_example():
    return json.loads((Path(__file__).parents[1]/"examples/hollow_insert_offers.json").read_text("utf8"))


def test_per_offer_tolerance_screening_and_binding():
    pytest.importorskip("OCP")
    from cadmcp.adapters.solidworks.review_run import compile_stages

    req = InsertDesign(**offers_example())
    result = server.cad_design_hollow_insert(req)
    review = result["stack_review"]
    assert review["selected_code"] == "Finish"
    assert review["selected_index"] == 3
    wide, standard, chosen, precision = review["choices"][1:5]
    assert wide["issues"] == ["stack_too_short", "stack_too_tall"]
    assert standard["issues"] == ["insufficient_height_margin"]
    assert standard["nominal_length_interval_mm"] is None
    assert chosen["nominal_length_interval_mm"] == [6.5, 6.5]
    assert chosen["height_interval_mm"] == [39.92, 40.08]
    assert chosen["height_margin_mm"] == .02
    assert precision["height_margin_mm"] == .04
    assert chosen["unit_cost"] < precision["unit_cost"]
    assert result["end_review"]["min_straight_mm"] == 5.36
    plan = result["solidworks"]
    stages, _ = compile_stages(plan)
    drawing = stages[1]
    assert drawing[-3].args["targets"][0]["plus_minus_mm"] == .04
    assert "6.5±0.04" in plan["drawing"]["preview_svg"]
    assert any("总高余量 0.02" in line for line in drawing[-1].args["expected_notes"])
    assert "unit_cost" not in json.dumps(plan["drawing"]["operations"])


@pytest.mark.parametrize("manufacture,install,expected", [
    (0, 5, "Precision"), (1, 0, "Precision"), (1, 2, "Finish"), (1, 1, "Precision"), (2, 0, "Finish")])
def test_offer_cost_tie_breakers(manufacture, install, expected):
    from cadmcp.insert_design import select_insert

    data = offers_example()
    data["axial_stack"]["offers"][4].update(unit_cost=7, manufacturing_rank=manufacture, installation_rank=install)
    _, report, _ = select_insert(InsertDesign(**data))
    assert report["stack_review"]["selected_code"] == expected


def test_offer_all_fail_and_legacy_margin():
    data = offers_example()
    data["axial_stack"]["required_height_margin_mm"] = .041
    result = server.cad_design_hollow_insert(InsertDesign(**data))
    assert "solidworks" not in result and result["stack_review"]["selected_index"] is None
    legacy = stack_example()
    legacy["axial_stack"]["required_height_margin_mm"] = .02
    assert server.cad_design_hollow_insert(InsertDesign(**legacy))["issues"] == ["no_feasible_spacer_length"]


@pytest.mark.parametrize("case", ["duplicate", "mixed", "unpriced", "negative"])
def test_offer_validation(case):
    data = offers_example()
    stack = data["axial_stack"]
    if case == "duplicate":
        stack["offers"][1]["code"] = "base"
    if case == "mixed":
        stack["length_pm_mm"] = .04
    if case == "unpriced":
        del stack["offers"][2]["unit_cost"]
    if case == "negative":
        stack["offers"][1]["unit_cost"] = -1
    with pytest.raises(ValueError):
        InsertDesign(**data)


def locator_request():
    return json.loads((Path(__file__).parents[1]/"examples/hollow_insert_locator.json").read_text("utf8"))


@pytest.mark.parametrize("reverse", [False, True])
def test_locator_from_interfaces_through_drawing(reverse):
    pytest.importorskip("OCP")
    data = locator_request()
    if reverse:
        data["seat"]["stop_face"] = "high_x"
        for bands in (data["outer"], data["seat"]["min_bore"]):
            bands.reverse()
            for b in bands:
                b["start_mm"], b["end_mm"] = -b["end_mm"], -b["start_mm"]
        for choice in data["outer_choices"]:
            choice["diameters_mm"].reverse()
    report = server.cad_design_hollow_insert(InsertDesign(**data))
    assert not report["issues"] and not report["production_release"]
    selection = report["outer_selection"]
    assert selection["selected_index"] == 4
    assert [row["issues"] for row in selection["choices"]] == [
        ["seat_annular_support"], ["seat_installation_gap"], ["no_clearance_wall_solution"], [], []]
    end = report["end_review"]
    assert (end["min_flange_land_mm"], end["min_neck_land_mm"], end["min_flat_width_mm"]) == (2.9, 7.45, 7.33)
    seat = report["seat_review"]
    assert seat["paths"][seat["entry"]]["worst_radial_gap_mm"] == .09
    assert seat["support_lower_bound_mm2"] == pytest.approx(1819.250124)
    drawing = report["solidworks"]["drawing"]
    layout = drawing["section_layout"]
    assert layout["locator"]["flange_side"] == seat["entry"]
    assert [t["value"] for t in layout["dimensions"]] == [12, 30, 70, 47, 4]
    assert layout["dimensions"][1]["plus_minus_mm"] == .02
    assert any("5 × 0.5 × 45°" in op["args"].get("text", "") for op in drawing["operations"])


@pytest.mark.parametrize("change", ["no_seat", "edge", "opening", "oversize"])
def test_locator_rejects_inconsistent_interface(change):
    data = locator_request()
    if change == "no_seat":
        del data["seat"]
    elif change == "opening":
        data["opening"] = dict(side="high_x", length_mm=1, diameter_gain_mm=1)
    elif change == "edge":
        data["seat"]["flange_edge_loss_mm"] = .54
    else:
        data["locator_chamfer"]["size_mm"] = .56
    with pytest.raises(ValueError, match="locator_"):
        InsertDesign(**data)


@pytest.mark.parametrize("index,field,limit", [(0, "start_mm", 2.9), (1, "end_mm", 4.55)])
def test_locator_maximum_cut_consumes_land(index, field, limit):
    pytest.importorskip("OCP")
    data = locator_request()
    data["outer"][index][field] = limit
    report = server.cad_design_hollow_insert(InsertDesign(**data))
    assert "locator_chamfers_consume_land" in report["issues"]
    assert report["outer_selection"]["selected_index"] is None and "solidworks" not in report
