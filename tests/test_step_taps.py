import json

import pytest

from cadmcp.cli import main
from cadmcp.learn.step_shoulders import measure_step_shoulders
from cadmcp.learn.step_taps import _depth_floor, review_tap_locations
from cadmcp.thread_fit import ThreadWall, screen_thread_wall
from test_step_shoulders import sample


def fixture(tmp_path):
    file = tmp_path / "sample.step"
    file.write_bytes(sample(junction="rim"))
    report = measure_step_shoulders(file.read_bytes())
    site = dict(site="tap", entry_mm=[0, 0, 9], inward=[0, 0, -1], pilot_diameter_mm=6, thread_depth_mm=7)
    spec = dict(sha256=report["sha256"], solid=report["solid"], part_no="plate", basis="section A", sites=[site])
    return file, report, spec


def test_cli_from_split_rim_to_fit_input(tmp_path, capsys):
    file, report, spec = fixture(tmp_path)
    path = tmp_path / "sites.json"
    path.write_text(json.dumps(spec), "utf-8")
    args = ["learn", "step-shoulders", str(file), "--thread-sites", str(path)]
    assert main(args) == 0
    item, = json.loads(capsys.readouterr().out)["thread_sites"]["sites"]
    assert item["status"] == "screened"
    assert item["screening"]["first_break_margin_mm"] == -1
    assert item["observed_pairs_depth_floor_mm"] == 6
    assert item["observed_pairs_floor_margin_mm"] == -1
    assert item["screening"] == screen_thread_wall(ThreadWall.model_validate(item["internal_wall"]))
    assert report["sha256"] in item["internal_wall"]["basis"]
    assert main(args + ["--all-solids"]) == 2
    for change in (dict(sha256="0"*64), dict(solid=spec["solid"]+1),
                   dict(sites=spec["sites"]*2), dict(sites=[dict(spec["sites"][0], inward=[0, 0, -2])])):
        path.write_text(json.dumps(dict(spec, **change)), "utf-8")
        assert main(args) == 2


def test_floor_is_independent_of_axis_origin_and_edge_endpoints(tmp_path):
    _, report, _ = fixture(tmp_path)
    hit, = report["cross_drill_edges"]
    rim, = hit["rim_depths"]
    other, = [w for w in hit["walls"] if w["face"] != rim["wall_face"]]
    other.update(axis=[-.8, 0, .6], origin_mm=[-8, 0, 6])
    # z = 6 at x = -3 is simultaneously on both infinite cylinders.
    assert _depth_floor(hit, rim) == pytest.approx(3)
    other.update(axis=[.8, 0, -.6], origin_mm=[0, 0, 0])
    assert _depth_floor(hit, rim) == pytest.approx(3)


def test_floor_before_thread_end_is_not_a_confirmed_interruption(tmp_path):
    _, report, spec = fixture(tmp_path)
    path = tmp_path / "sites.json"
    path.write_text(json.dumps(spec), "utf-8")
    hit, = report["cross_drill_edges"]
    hit["rim_depths"][0]["endpoint_depths_mm"] = [8, 9]
    item, = review_tap_locations(report, path)["sites"]
    assert item["observed_pairs_floor_margin_mm"] == -1
    assert item["screening"]["status"] == "unresolved"
    assert item["internal_wall"]["break_depths_mm"] == [8, 9]


def test_never_copy_or_infer_depth(tmp_path):
    _, report, spec = fixture(tmp_path)
    path = tmp_path / "sites.json"
    site, = spec["sites"]
    for change in (dict(inward=[0, 0, 1]), dict(entry_mm=[1, 0, 9]), dict(pilot_diameter_mm=6.1),
                   dict(thread_depth_mm=None)):
        path.write_text(json.dumps(dict(spec, sites=[dict(site, **change)])), "utf-8")
        item, = review_tap_locations(report, path)["sites"]
        assert item["status"] == ("missing_thread_depth" if "thread_depth_mm" in change else "no_matching_witness")
        assert "internal_wall" not in item
    path.write_text(json.dumps(dict(spec, sites=[site, dict(site, site="second")])), "utf-8")
    assert all(v["status"] == "shared_rim" for v in review_tap_locations(report, path)["sites"])


def test_second_rim_with_same_dimensions_stays_ambiguous(tmp_path):
    _, report, spec = fixture(tmp_path)
    path = tmp_path / "sites.json"
    path.write_text(json.dumps(spec), "utf-8")
    hit, = report["cross_drill_edges"]
    rim, = hit["rim_depths"]
    hit["rim_depths"].append(dict(rim, rim_edges=[10001, 10002]))
    item, = review_tap_locations(report, path)["sites"]
    assert item["status"] == "ambiguous"
    assert "internal_wall" not in item


@pytest.mark.parametrize("depth,status", [(None, "missing_thread_depth"), (3, "blind_pilot"),
                                          (4.3, "thread_at_cone_boundary"), (5, "thread_past_straight_wall")])
def test_drill_point_cannot_count_as_thread_stock(tmp_path, depth, status):
    report = measure_step_shoulders(sample(blind=True, tip=True))
    site = dict(site="T", entry_mm=[0, 0, 0], inward=[0, 0, 1], pilot_diameter_mm=5.5, thread_depth_mm=depth)
    spec = dict(sha256=report["sha256"], solid=report["solid"], part_no="P", basis="print", sites=[site])
    path = tmp_path / "sites.json"
    path.write_text(json.dumps(spec), "utf-8")
    result = review_tap_locations(report, path)
    item, = result["sites"]
    assert item["status"] == status
    assert item["pilot"]["straight_depth_mm"] == 4.3
    assert item["pilot"]["total_depth_mm"] == 7.05
    assert item["pilot"]["tip"]["angle_deg"] == 90
    assert "internal_wall" not in item and not result["production_release"]
    if depth is not None:
        assert item["straight_margin_mm"] == pytest.approx(4.3-depth)


def test_only_complete_split_rims_and_verified_cones():
    data = sample(blind=True, tip=True)
    for invalid in (sample(tip=True), sample(blind=True), data.replace(b"7.05", b"7.15"),
                    data.replace(b".RADIAN.", b".UNSURE."), data.replace(b"0.7853981633974483", b"0.75")):
        assert not measure_step_shoulders(invalid)["blind_pilots"]


def _drawing_spec(report, sites, depth, nominal):
    group = dict(drawing_sha256="a"*64, page=1, revision="B", callout="detail A",
                 nominal_mm=nominal, depth_mm=depth, quantity=len(sites), sites=[s["site"] for s in sites])
    return dict(sha256=report["sha256"], solid=report["solid"], part_no="P",
                basis="registered front view", sites=sites, drawing_groups=[group])


@pytest.mark.parametrize("depth,nominal,agrees", [(3, 6, True), (3.08, 6, False), (3, 7, False)])
def test_drawing_surface_comparison_does_not_override_callout(tmp_path, depth, nominal, agrees):
    report = measure_step_shoulders(sample(blind=True, tip=True, sheets=[(3., 0., 2.75)]))
    site = dict(site="S", entry_mm=[0, 0, 0], inward=[0, 0, 1], pilot_diameter_mm=5.5, thread_depth_mm=depth)
    spec = _drawing_spec(report, [site], depth, nominal)
    path = tmp_path / "sites.json"
    path.write_text(json.dumps(spec), "utf-8")
    result = review_tap_locations(report, path)
    review, = result["drawing_reviews"]
    assert not review["drawing_verified"] and not review["thread_confirmed"]
    assert review["quantity_agrees"] and not review["mixed_end_conditions"]
    row, = review["comparisons"]
    assert row["surface_agrees"] is agrees
    assert row["surface_minus_drawing_mm"] == pytest.approx(3-depth)
    assert row["diameter_minus_nominal_mm"] == 6-nominal
    assert result["sites"][0]["straight_margin_mm"] == pytest.approx(4.3-depth)
    for change in [dict(depth_mm=2), dict(nominal_mm=4), dict(sites=["?"]), dict(sites=["S", "S"])]:
        group = spec["drawing_groups"][0] | change
        path.write_text(json.dumps(dict(spec, drawing_groups=[group])), "utf-8")
        with pytest.raises(ValueError):
            review_tap_locations(report, path)


@pytest.mark.parametrize("depth,status", [(29, "plane_to_plane_bore"), (30, "thread_at_far_rim"),
                                          (31, "thread_past_far_rim")])
def test_two_openings_share_one_wall_and_report_counterbore(tmp_path, depth, status):
    report = measure_step_shoulders(sample(plate=True, bore=True, cross=True, side=True))
    sites = [dict(site=name, entry_mm=[15, y, 0], inward=[0, direction, 0],
                  pilot_diameter_mm=3.2, thread_depth_mm=depth)
             for name, y, direction in [("left", -9, 1), ("right", 21, -1)]]
    spec = _drawing_spec(report, sites, depth, 4)
    path = tmp_path / "sites.json"
    path.write_text(json.dumps(spec), "utf-8")
    result = review_tap_locations(report, path)
    review, = result["drawing_reviews"]
    assert review["distinct_bores"] == 1 and not review["quantity_agrees"]
    a, b = review["comparisons"]
    assert a["entry_shoulder"] and b["far_shoulder"] and not a["far_shoulder"]
    assert a["status"] == b["status"] == status
    assert "surface_agrees" not in a
    assert a["straight_minus_drawing_mm"] == 30-depth


def test_opposite_rims_need_opposed_entry_directions():
    assert not measure_step_shoulders(sample(plate=True, bore=True))["plane_to_plane_bores"]


def test_incomplete_cone_reports_rim_without_crediting_depth(tmp_path):
    report = measure_step_shoulders(sample(blind=True, tip=True).replace(b"7.05", b"7.15"))
    site = dict(site="S", entry_mm=[0, 0, 0], inward=[0, 0, 1], pilot_diameter_mm=5.5, thread_depth_mm=3)
    path = tmp_path / "sites.json"
    path.write_text(json.dumps(_drawing_spec(report, [site], 3, 6)), "utf-8")
    result = review_tap_locations(report, path)
    item, = result["sites"]
    assert item["status"] == "rim_only" and "straight_margin_mm" not in item
    review, = result["drawing_reviews"]
    assert review["distinct_bores"] == 0 and not review["quantity_agrees"]


@pytest.mark.parametrize("depth,status", [(1, "oblique_exit"), (2.2375, "thread_reaches_oblique_exit"),
                                          (4, "thread_reaches_oblique_exit"), (7, "thread_beyond_oblique_exit")])
def test_oblique_exit_uses_both_extremes(tmp_path, depth, status):
    report = measure_step_shoulders(sample(blind=True, slope="valid"))
    bore, = report["oblique_exits"]
    assert bore["axial_depth_mm"] == pytest.approx(4.3)
    assert bore["min_depth_mm"] == pytest.approx(4.3-2.75*.75)
    assert bore["max_depth_mm"] == pytest.approx(4.3+2.75*.75)
    site = dict(site="S", entry_mm=[0, 0, 0], inward=[0, 0, 1], pilot_diameter_mm=5.5, thread_depth_mm=depth)
    path = tmp_path / "sites.json"
    path.write_text(json.dumps(_drawing_spec(report, [site], depth, 6)), "utf-8")
    result = review_tap_locations(report, path)
    item, = result["sites"]
    assert item["status"] == status and "straight_margin_mm" not in item
    review, = result["drawing_reviews"]
    assert review["quantity_agrees"] and not review["thread_confirmed"]
    row, = review["comparisons"]
    assert row["min_exit_minus_drawing_mm"] == pytest.approx(2.2375-depth)
    assert row["max_exit_minus_drawing_mm"] == pytest.approx(6.3625-depth)


@pytest.mark.parametrize("slope", ["same_half", "off_plane", "flipped"])
def test_inconsistent_slope_evidence_keeps_rim_only(slope):
    report = measure_step_shoulders(sample(blind=True, slope=slope))
    assert not report["oblique_exits"] and report["planar_rims"]
