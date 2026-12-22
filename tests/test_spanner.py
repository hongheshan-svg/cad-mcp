import math
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from cadmcp.spanner import SpannerCheck, spanner_review
from cadmcp.spanner_sheet import spanner_page


@pytest.fixture
def profiles():
    return dict(flats=[[5, 12, 5, 5], [5, 12, -5, -5]], outer=[[0, 6], [14, 6]], bores=[])


@pytest.fixture
def neighbor():
    return dict(bounds_mm=[[-28.5, -7.5, -7.5], [4.5, 7.5, 7.5]], sha256="1"*64,
                preassembly_trials=[dict(approach_neighbor="from_high_x", host_neighbor_path="thread_zone_only")])


def tool(**kwargs):
    return SpannerCheck(**(dict(basis="trial", head_thickness_max_mm=6, opening_min_mm=10.1,
                              opening_max_mm=10.3, axial_clearance_mm=.2) | kwargs))


def test_nominal(profiles, neighbor):
    report = spanner_review(tool(), profiles, neighbor)
    assert report["status"] == "nominal_candidate"
    assert report["center_open_interval_mm"] == [8.2, 8.8]
    assert report["neighbor_to_flat_mm"] == .5
    assert report["chord_mm"] == pytest.approx(math.sqrt(44))
    assert not report["production_release"] and not report["handle_sweep_verified"]


def test_unknown_limits_and_page(profiles, neighbor):
    req = SpannerCheck(basis="only geometry")
    report = spanner_review(req, profiles, neighbor)
    assert report["status"] == "missing_tool_limits" and len(report["missing"]) == 3
    assert report["thickness_exclusive_limit_mm"] == 7
    page = spanner_page(SimpleNamespace(part_no="ABC"), req, report, neighbor,
                        [[(0, 0), (14, 0), (14, 6)]], (0, 14, 6), 2, "d"*64)
    ElementTree.fromstring(page)
    assert "头厚须小于 7 mm" in page and "禁止投产" in page and "2 / 2" in page


@pytest.mark.parametrize("values,reason", [
    (dict(head_thickness_max_mm=6.6), "no_axial_reserve"),
    (dict(opening_min_mm=10), "no_guaranteed_opening_clearance"),
    (dict(opening_max_mm=12), "opening_can_clear_round_stock"),
    (dict(axial_clearance_mm=3.5), "axial_window_closed"),
])
def test_strict_limits(profiles, neighbor, values, reason):
    report = spanner_review(tool(**values), profiles, neighbor)
    assert report["status"] == "risk" and reason in report["reasons"]


def test_opposite_approach_clips_right_edge(profiles, neighbor):
    neighbor["preassembly_trials"][0]["approach_neighbor"] = "from_low_x"
    neighbor["bounds_mm"] = [[11, -8, -8], [30, 8, 8]]
    report = spanner_review(tool(), profiles, neighbor)
    assert report["neighbor_to_flat_mm"] == -1
    assert report["thickness_exclusive_limit_mm"] == 5.6
    assert report["center_open_interval_mm"] is None


@pytest.mark.parametrize("update", [dict(flats=[[1, 5, -5, -5]]),
    dict(flats=[[5, 12, -5, -5], [5, 11, 5, 5]]), dict(bores=[(2, 0, [])]),
    dict(rims=[[12, 6, .2, True, 11.8]])])
def test_unsupported_grips(profiles, neighbor, update):
    with pytest.raises(ValueError):
        spanner_review(tool(), profiles | update, neighbor)


def test_missing_trial_or_bad_opening(profiles, neighbor):
    with pytest.raises(ValueError):
        tool(opening_min_mm=11)
    neighbor["preassembly_trials"].clear()
    with pytest.raises(ValueError):
        spanner_review(tool(), profiles, neighbor)
