import json
import math
from pathlib import Path

import pytest

from cadmcp.insert_design import InsertDesign, size_insert
from cadmcp.insert_seat import verify_seat


def example():
    return json.loads((Path(__file__).parents[1]/"examples/hollow_insert_seat.json").read_text("utf8"))


@pytest.mark.parametrize("mirror", [False, True])
def test_entry_and_support(mirror):
    data = example()
    if mirror:
        for bands in [data["outer"], data["seat"]["min_bore"]]:
            bands.reverse()
            for b in bands:
                b["start_mm"], b["end_mm"] = -b["end_mm"], -b["start_mm"]
        data["seat"]["stop_face"] = "high_x"
        data["opening"]["side"] = "low_x"
    req = InsertDesign(**data)
    result, profiles = size_insert(req)
    assert not result["issues"] and profiles
    review = result["seat_review"]
    entry = review["entry"]
    wrong = "high_x" if entry == "low_x" else "low_x"
    forward, reverse = review["paths"][entry], review["paths"][wrong]
    assert forward["path_clear"] and not reverse["path_clear"]
    assert forward["worst_radial_gap_mm"] == .09
    assert not reverse["critical_pair"]["overlaps_at_final"]
    assert review["support_lower_bound_mm2"] == pytest.approx(math.pi*(11.27**2-8.54**2))
    pytest.importorskip("OCP")
    verify_seat(req, review)
    assert forward["analysis_envelope_overlap_mm3"] == 0
    assert reverse["analysis_envelope_overlap_mm3"] > 0


def test_earlier_bottleneck_blocks_clear_final_pose():
    data = example()
    data["outer"][-1]["end_mm"] = 9
    data["outer"].append(dict(start_mm=9, end_mm=21.5, diameter_mm=17))
    data["seat"]["min_bore"][1]["diameter_mm"] = 17.5
    report, profiles = size_insert(InsertDesign(**data))
    assert profiles is None and report["issues"] == ["seat_installation_gap"]
    path = report["seat_review"]["paths"]["low_x"]
    assert not path["critical_pair"]["overlaps_at_final"]
    assert path["critical_pair"]["profile_index"] == 2


def test_gap_threshold_and_unsupported_face():
    data = example()
    data["seat"]["required_radial_gap_mm"] = .09
    assert not size_insert(InsertDesign(**data))[0]["issues"]
    data["seat"].update(required_radial_gap_mm=.091, flat_inner_max_mm=23)
    report, profiles = size_insert(InsertDesign(**data))
    assert profiles is None and report["issues"] == ["seat_installation_gap", "seat_annular_support"]
    assert report["seat_review"]["support_radii_mm"] is None


@pytest.mark.parametrize("key", ["face", "gap", "orientation"])
def test_bad_seat(key):
    data = example()
    if key == "face":
        data["seat"]["flat_inner_max_mm"] = 10
    elif key == "gap":
        data["seat"]["min_bore"][1]["start_mm"] += 1
    else:
        data["seat"]["stop_face"] = "high_x"
    with pytest.raises(ValueError, match="seat_"):
        size_insert(InsertDesign(**data))


def test_failed_support_blocks_plan():
    pytest.importorskip("OCP")
    from cadmcp.gateway.server import cad_design_hollow_insert

    data = example()
    data["seat"]["required_support_mm2"] = 200
    report = cad_design_hollow_insert(InsertDesign(**data))
    assert report["issues"] == ["seat_annular_support"]
    assert "solidworks" not in report and not report["production_release"]


def shoulder_example():
    return json.loads((Path(__file__).parents[1]/"examples/hollow_insert_shoulder.json").read_text("utf8"))


@pytest.mark.parametrize("mirror", [False, True])
def test_shoulder_clearance_changes_selection_and_binds_drawing(mirror):
    pytest.importorskip("OCP")
    from cadmcp.gateway.server import cad_design_hollow_insert

    data = shoulder_example()
    if mirror:
        data["seat"]["stop_face"] = "high_x"
        for bands in (data["outer"], data["seat"]["min_bore"]):
            bands.reverse()
            for b in bands:
                b["start_mm"], b["end_mm"] = -b["end_mm"], -b["start_mm"]
        for choice in data["outer_choices"]:
            choice["diameters_mm"].reverse()
    result = cad_design_hollow_insert(InsertDesign(**data))
    rows = result["outer_selection"]["choices"]
    assert rows[4]["installation_gap_mm"] == .09 and rows[4]["root_gap_mm"] == -.01
    assert rows[4]["issues"] == ["seat_root_gap"]
    assert rows[6]["issues"] == ["seat_pilot_play"]
    assert result["outer_selection"]["selected_index"] == 5
    corner = result["seat_review"]["shoulder_review"]
    assert corner["radial_gap_mm"] == .09 and corner["margin_mm"] == .01
    assert corner["minimum_entry_chamfer_mm"] == .39
    assert corner["min_engagement_mm"] == 6.89 and corner["play_margin_mm"] == 0
    assert corner["warnings"] == ["pilot_play_at_limit"]
    assert "余量为零" in result["seat_review"]["preview_svg"]
    assert corner["root_envelope_overlap_mm3"] == 0
    drawing = result["solidworks"]["drawing"]
    assert drawing["section_layout"]["locator"]["neck_mm"] == 46.8
    assert any("R0.5" in op["args"].get("text", "") for op in drawing["operations"])
    assert not result["production_release"] and not corner["nominal_model_includes_root"]

    del data["outer_choices"]
    for band in data["outer"]:
        if band["diameter_mm"] == 66:
            band["diameter_mm"] = 70
    blocked = cad_design_hollow_insert(InsertDesign(**data))
    assert blocked["issues"] == ["seat_root_gap"] and "solidworks" not in blocked
    assert blocked["seat_review"]["shoulder_review"]["root_envelope_overlap_mm3"] > 0


@pytest.mark.parametrize("key,value", [("entry_bore_max_mm", 47.29), ("entry_chamfer_max_mm", .39),
                                        ("entry_chamfer_max_mm", .84)])
def test_inconsistent_pilot(key, value):
    data = shoulder_example()
    data["seat"]["shoulder"]["pilot"][key] = value
    with pytest.raises(ValueError, match="seat_"):
        InsertDesign(**data)


def test_engagement_and_square_entry_limits():
    from cadmcp.insert_design import select_insert
    data = shoulder_example()
    corner = data["seat"]["shoulder"]
    corner["pilot"]["minimum_engagement_mm"] = 6.891
    _, result, profiles = select_insert(InsertDesign(**data))
    assert not profiles and "seat_pilot_engagement" in result["issues"]
    del corner["pilot"]
    corner["entry_chamfer_min_mm"] = 0
    _, result, profiles = select_insert(InsertDesign(**data))
    assert not profiles and "seat_root_gap" in result["issues"]
    assert result["seat_review"]["shoulder_review"]["minimum_entry_chamfer_mm"] == .49
