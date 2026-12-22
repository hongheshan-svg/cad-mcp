import math

import pytest

from cadmcp.pickup_reselection import CupSearch, diameter_bound, search_cups
from cadmcp.pickup_surface import PickupSurface
from test_cup_redesign import evaluate, inputs


def request():
    d = inputs()
    ref = dict(source="catalog", part_number="cup", max_lip_mm=4.7, theoretical_normal_N=.4, reference_kpa=60)
    d["vacuum"]["reselection"] = dict(basis="synthetic", friction=.5, minimum_kpa=[45, 45],
        catalog=dict(small=ref), scenarios=dict(heavy=dict(comparison_mass_kg=.2, basis="stress", friction=.5),
                                               split=dict(basis="trial", friction=.5, separate_lift=True)))
    return d


def study(d, height=4., edge=4.):
    mass = dict(sha256="1"*64, basis="test", mass_upper_kg=.005, center_mm=[0, 0, -height],
                center_error_mm=[0]*3, center_z_bounds_mm=[-height, -height])
    ends = [dict(edge_distance_mm=edge)]*2
    trials = [dict(pitch_mm=p, each_shift_mm=(p-12)/2, source=ends, destination=ends) for p in [12., 10.]]
    return search_cups(PickupSurface(**d), trials, mass)


def test_continuous_bound_accounts_for_unmeasured_interior_and_unloaded_end():
    assert diameter_bound([(10, 4), (14, 4)], 0, .1) == 6
    assert diameter_bound([(10, 4), (14, 4)], 13, .1) == 5
    assert diameter_bound([(10, 4), (14, 4)], 14, .1) == 0
    assert diameter_bound([(10, 14)], 9, .1) == pytest.approx(9.8)


def test_mass_does_not_change_arm_or_replace_registered_load():
    r = study(request())
    a, b = (r["scenarios"][k] for k in ("registered", "heavy"))
    assert a["mass_kg"] == .005 and not a["comparison_only"] and b["comparison_only"]
    assert b["no_normal_solution_in_span"] and not a["no_normal_solution_in_span"]
    assert a["exclusive_min_pitch_mm"] == b["exclusive_min_pitch_mm"]
    assert b["ideal_min_diameter_mm"] == pytest.approx(math.sqrt(4000*.2*2*14.81/(90*math.pi)))
    assert a["options"]["small"]["candidate_count"] == 2 and not b["options"]["small"]["next_trial"]
    assert not r["motion_authorized"] and not r["production_release"] and not r["purchase_authorized"]


def test_overlap_retry_keeps_full_separate_peaks_and_never_modifies_input():
    data = request()
    result = study(data, height=6)
    original = result["scenarios"]["registered"]
    assert not original["options"]["small"]["next_trial"]
    alt = result["overlap_search"]["alternatives"]["small"]
    assert alt["overlap_horizontal_scale"] == .9
    assert alt["motions_mm_s2"]["horizontal/run"] == (5000, 0, 0)
    assert alt["motions_mm_s2"]["overlap/run"] == (4500, 0, 5000)
    assert data["vacuum"]["motions"]["run"] == [5000, 0, 5000]
    assert result["scenarios"]["split"]["options"]["small"]["candidate_count"] == 2


def test_physical_area_and_conditions_cannot_be_swapped():
    data = request()
    s = data["vacuum"]["reselection"]
    s["catalog"]["small"]["part_number"] = "other"
    with pytest.raises(ValueError, match="catalog identifiers"):
        PickupSurface(**data)
    s["catalog"]["small"]["theoretical_normal_N"] = 100
    with pytest.raises(ValueError, match="outer disk"):
        CupSearch(**s)


def test_asymmetric_supply_and_unmodelled_acceleration_cannot_pass():
    data = request()
    data["redesign"]["options"]["small"]["vacuum"]["minimum_kpa"] = [1, 85]
    data["vacuum"]["reselection"]["minimum_kpa"] = [1, 85]
    r = study(data)["scenarios"]["registered"]["options"]["small"]
    assert r["estimated_normal_N"] == pytest.approx([.4/60, .4])
    assert r["rejected_first"]["force"] == 2
    data["vacuum"]["motions"]["run"][2] = 9810
    v = study(data)["scenarios"]["registered"]
    assert v["upper_outer_diameter_mm"] is None and not v["no_normal_solution_in_span"]
    assert v["options"]["small"]["rejected_first"]["contact"] == 2


def test_through_pilot_reopens_as_two_continuous_bores():
    data = request()
    o = data["redesign"]["options"]["small"]
    o["through_pilot"] = True
    with pytest.raises(ValueError, match="matching front"):
        PickupSurface(**data)
    o["front"]["male_thread"] = "M5"
    row = evaluate(data)["options"]["small"]
    assert row["front_pilot_reserve_mm"] is None
    holes = row["seat_trial"]["new_holes_mm"]
    assert len(holes) == 2
    for hole in holes:
        assert hole[2:] == pytest.approx([4.2, 5.5, 26])


def test_friction_failure_blocks_seat_even_if_comparison_is_light():
    data = request()
    search = data["vacuum"]["reselection"]
    search["friction"] = .01
    row = evaluate(data)["options"]["small"]
    assert row["seat_trial"] is None
    assert all("reselection_excluded" in c["issues"] for c in row["checks"])


def test_retry_next_pitch_only_after_geometry_conflict(monkeypatch):
    import cadmcp.learn.cup_redesign as build
    real = build._geometry
    calls = []

    def conflict(*args):
        calls.append(args[-1])
        if len(calls) == 1:
            raise ValueError("test tool conflict")
        return real(*args)

    monkeypatch.setattr(build, "_geometry", conflict)
    row = evaluate(request())["options"]["small"]
    assert len(calls) == 2 and calls[1] != calls[0]
    assert row["seat_trial"]["pitch_mm"] == calls[1]
    assert any("seat_geometry" in r["issues"] for r in row["checks"])
