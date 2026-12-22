import json
from pathlib import Path

import pytest

from cadmcp.insert_design import InsertDesign, select_insert, size_insert


def example():
    return json.loads((Path(__file__).parents[1]/"examples/hollow_insert_pilot.json").read_text("utf8"))


@pytest.mark.parametrize("mirror", [False, True])
def test_selected_pilot_to_native_plan(mirror):
    pytest.importorskip("OCP")
    from cadmcp.gateway.server import cad_design_hollow_insert

    data = example()
    if mirror:
        data["seat"]["stop_face"] = "high_x"
        for bands in (data["outer"], data["seat"]["min_bore"]):
            bands.reverse()
            for band in bands:
                band["start_mm"], band["end_mm"] = -band["end_mm"], -band["start_mm"]
    result = cad_design_hollow_insert(InsertDesign(**data))
    assert not result["issues"] and not result["production_release"]
    report = result["pilot_selection"]
    assert report["lower_mm"] == {"play": 46.808, "wall": 46.74}
    assert report["upper_mm"] == {"root": 46.812, "path": 47.012}
    assert report["grid_interval_mm"] == [46.81, 46.81] and report["grid_count"] == 1
    assert report["minimum_extra_radial_margin_mm"] == .001
    corner = result["seat_review"]["shoulder_review"]
    assert corner["play_margin_mm"] == corner["margin_mm"] == .005
    drawing = result["solidworks"]["drawing"]
    assert drawing["section_layout"]["locator"]["neck_mm"] == 46.81
    assert any("试算预留" in row["args"].get("text", "") for row in drawing["operations"])


@pytest.mark.parametrize("step,play,gap", [(.01, 0, 0), (.001, .004, .004), (.003, .002, .001),
                                         (.005, .001, .004), (.002, .005, .005)])
def test_grid_matches_direct_trials(step, play, gap):
    data = example()
    data["pilot_search"].update(diameter_increment_mm=step, play_reserve_mm=play, gap_reserve_mm=gap)
    _, result, profiles = select_insert(InsertDesign(**data))
    del data["pilot_search"]
    feasible = []
    for i in range(46790, 46831):
        if i % round(step*1000):
            continue
        d = i/1000
        data["outer"][1]["diameter_mm"] = d
        report, shape = size_insert(InsertDesign(**data))
        corner = report["seat_review"]["shoulder_review"]
        if shape and corner["play_margin_mm"] >= play and corner["margin_mm"] >= gap:
            extra = min(corner["play_margin_mm"]-play, corner["margin_mm"]-gap)
            feasible.append((round(extra, 9), -abs(i-46800), d))
    assert profiles
    selected = result["pilot_selection"]
    assert selected["grid_count"] == len(feasible)
    assert selected["selected_mm"] == max(feasible)[2]


@pytest.mark.parametrize("change,issue", [
    ({"diameter_increment_mm": .02}, "pilot_no_grid_point"),
    ({"gap_reserve_mm": .007}, "pilot_limits_conflict"),
])
def test_infeasible_search_never_falls_back_to_seed(change, issue):
    data = example()
    data["pilot_search"].update(change)
    _, report, profiles = select_insert(InsertDesign(**data))
    assert not profiles and issue in report["issues"]
    search = report["pilot_selection"]
    assert search["selected_mm"] is None
    assert search["limiting_lower"] == ["play"] and search["limiting_upper"] == ["root"]
    if issue == "pilot_no_grid_point":
        assert search["adjacent_grid_mm"] == [46.8, 46.82]
    else:
        assert search["conflict_mm"] == .002


def test_axial_and_support_limits():
    data = example()
    data["pilot_search"].update(play_reserve_mm=0, gap_reserve_mm=0, diameter_increment_mm=.001)
    data["seat"]["flange_edge_loss_mm"] = 1.3
    fixed = dict(data)
    del fixed["pilot_search"]
    fixed["outer"][1]["diameter_mm"] = 46.807
    report, _ = size_insert(InsertDesign(**fixed))
    data["seat"]["required_support_mm2"] = report["seat_review"]["support_lower_bound_mm2"]
    _, report, _ = select_insert(InsertDesign(**data))
    assert report["pilot_selection"]["grid_interval_mm"] == [46.8, 46.807]
    data["seat"]["shoulder"]["pilot"]["minimum_engagement_mm"] = 7
    _, report, shape = select_insert(InsertDesign(**data))
    assert not shape and "seat_pilot_engagement" in report["pilot_selection"]["first_grid_issues"]


def test_reject_unbound_or_ambiguous_search():
    data = example()
    with pytest.raises(ValueError, match="use_select_insert"):
        size_insert(InsertDesign(**data))
    del data["seat"]["shoulder"]["pilot"]
    with pytest.raises(ValueError, match="pilot_search_requires"):
        InsertDesign(**data)
