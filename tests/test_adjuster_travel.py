from itertools import product

import pytest
from pydantic import ValidationError

from cadmcp.adjuster_travel import AdjusterTravel, plan_adjuster_travel


def screw(code="A", length=43, first=5, last=1):
    return dict(code=code, length_mm=length, length_error_mm=.2, underhead_loss_mm=first, tip_loss_mm=last)


def inputs(**changes):
    data = dict(basis="synthetic limits", target_mm=[-2, 6], mechanism_mm=[-28, 27],
                seat_to_entry_mm=30, head_float_mm=.6, stack_error_mm=.2,
                thread_window_mm=[2, 17], min_engagement_mm=7, tip_limit_mm=33, end_reserve_mm=1,
                slot=dict(width_mm=10, center_distance_mm=20, rod_diameter_mm=8, gap_mm=.5,
                          transverse_offset_mm=0, axial_error_mm=0),
                layouts={"pair": [-3, 5]}, candidates=[screw()])
    return {**data, **changes}


def report(**changes):
    return plan_adjuster_travel(AdjusterTravel.model_validate(inputs(**changes)))


def test_length_bounds_and_no_release_even_with_references():
    sizes = [42.999, 43, 55.6, 55.601]
    r = report(candidates=[screw(str(size), size) for size in sizes], thread_basis="callout", load_basis="case")
    assert r["matching_codes"] == ["43", "55.6"]
    assert r["status"] == "hold" and r["holds"]
    assert not r["production_release"] and not r["purchase_authorized"]
    assert not r["selection_review"]["preferred"]
    assert r["layouts"] == {"pair": [-5.5, 7.5]}
    assert all(t["target_length_range_mm"] == [43, 55.6] for t in r["candidates"])
    low, high = r["candidates"][1:3]
    assert low["intervals_mm"] == {"pair": [-2, 7.5]}
    assert low["target_min_engagement_mm"] == 7
    assert high["target_min_end_gap_mm"] == 1
    assert high["intervals_mm"] == {"pair": [-5.5, 6]}


def test_independent_thread_intersection_including_head_runout_and_tip_collision():
    screws = [screw(), screw("long_plain", 55, 35.8), screw("too_long", 58), screw("short_thread", 43, 35)]
    r = report(candidates=screws)
    for trial, row in zip(screws, r["candidates"], strict=True):
        engagement, gap = [], []
        for shift, stack, head, length_error in product((-2, 6), (-.2, .2), (0, .6), (-.2, .2)):
            entry = 30 - shift + stack + head
            length = trial["length_mm"] + length_error
            engagement.append(max(0, min(length-1, entry+17) - max(trial["underhead_loss_mm"], entry+2)))
            gap.append(entry + 33 - length)
        assert row["target_min_engagement_mm"] == pytest.approx(min(engagement))
        assert row["target_min_end_gap_mm"] == pytest.approx(min(gap))
    assert r["matching_codes"] == ["A"]
    assert r["candidates"][1]["upper_limits_mm"]["underhead_thread"] == 4
    assert r["candidates"][1]["target_length_range_mm"] is None
    assert r["candidates"][2]["target_min_end_gap_mm"] < 0
    assert r["candidates"][3]["insufficient_thread"] == ["external_thread"]
    assert r["candidates"][3]["intervals_mm"]["pair"] is None
    assert "thread_compatibility_unverified" in r["holds"]
    assert "required_engagement_unverified" in r["holds"]


def test_no_combining_separate_mountings_even_if_they_overlap():
    r = report(layouts={"left": [-9, -1], "right": [3, 11], "impossible": [-11, 11]})
    assert r["layouts"] == {"left": [-11.5, 1.5], "right": [.5, 13.5], "impossible": None}
    assert r["candidates"][0]["intervals_mm"] == {"left": [-2, 1.5], "right": [.5, 13.5], "impossible": None}
    assert not r["matching_codes"] and r["candidates"][0]["target_length_range_mm"] is None
    assert "no_single_layout_covers_target" in r["holds"]


def test_radial_budget_and_single_position_contact():
    slot = dict(inputs()["slot"], transverse_offset_mm=.3, axial_error_mm=.4)
    r = report(slot=slot, layouts={"one": [0], "point": [-10, 10]})
    assert r["layouts"] == {"one": [-10, 10], "point": [0, 0]}
    assert r["candidates"][0]["matching_layouts"] == ["one"]
    blocked = report(slot={**slot, "transverse_offset_mm": .501}, layouts={"pair": [-5, 5]})
    assert "transverse_clearance" in blocked["holds"]
    assert blocked["layouts"] == {"pair": None}
    assert not blocked["matching_codes"]
    with pytest.raises(ValidationError):
        report(slot=slot, layouts={"too_close": [0, 8.79]})


def test_mechanical_stop_and_insufficient_internal_threads():
    limited = report(mechanism_mm=[-1, 5])
    assert limited["candidates"][0]["intervals_mm"]["pair"] == [-1, 5]
    assert not limited["matching_codes"]
    short = report(thread_window_mm=[2, 8.99], end_reserve_mm=0)
    assert short["candidates"][0]["insufficient_thread"] == ["internal_thread"]
    assert short["candidates"][0]["target_length_range_mm"] is None
    assert "zero_end_reserve" in short["holds"]


@pytest.mark.parametrize("bad", [
    dict(head_float_mm=True), dict(stack_error_mm=-1), dict(seat_to_entry_mm=.2),
    dict(target_mm=[0, 0]), dict(mechanism_mm=[4, -1]), dict(thread_window_mm=[4, 4]),
    dict(thread_window_mm=[2, 34]), dict(layouts={"bad": [-2, 5]}), dict(layouts={"bad": []}),
    dict(candidates=[screw(), screw()]), dict(candidates=[screw(length=6.2)]),
    dict(candidates=[{"code": "A", "length_mm": 40}]), dict(basis=" "), dict(tip_limit_mm=float("inf")),
    dict(min_engagement_mm=0), dict(slot={"width_mm": 8}), dict(production_release=True),
])
def test_reject_missing_or_ambiguous_inputs(bad):
    with pytest.raises(ValidationError):
        report(**bad)
