import pytest
from pydantic import ValidationError

from cadmcp.pickup_plate import PickupPlate
from cadmcp.pickup_travel import PickupTravel, screen_travel
from test_pickup_search import study  # noqa: F401
from test_station_input import product_inputs  # noqa: F401


def spec():
    return dict(basis="trial", plate_top_z_mm=32, z_error_mm=.1,
                min_plate_gap_mm=8, min_margin_mm=.05, contact_force_N=[.18, .8], max_pair_force_N=1.6,
                options={"A": dict(basis="trial", projection_mm=[19, 22], step_mm=.1,
                                   compression_mm=[.3, 1.2], preload_N=[.12, .18],
                                   rate_N_per_mm=[.25, .32])})


def travel(**changes):
    s = spec()
    s["options"]["A"].update(changes)
    return screen_travel(PickupTravel(**s), "A", 8, {"low": 4., "high": 4.8})


def test_controlled_force_and_recomputed_grid():
    failed = travel()
    assert not failed["passed"] and failed["gap_mm"] == pytest.approx(.1)
    t = travel(compression_mm=[.3, 1.8])
    assert t["passed"] and t["adjustment_index"] == 17
    assert t["lip_z_mm"] == 3.3 and t["projection_mm"] == 20.7
    assert t["margin_mm"] == .2  # The ideal 20.65 mm is between two grid points.
    assert t["cases"]["low"]["compression_mm"] == pytest.approx([.6, .8])
    assert t["cases"]["high"]["contact_force_N"] == pytest.approx([.47, .692])
    assert t["cases"]["high"]["pair_upper_N"] == pytest.approx(1.384)
    assert not t["dynamic_contact_verified"] and not t["production_release"]


@pytest.mark.parametrize("changes,issue", [
    (dict(rate_N_per_mm=[0, .4]), "insufficient_preload"),
    (dict(preload_N=[.1, 1]), "excess_preload"),
    (dict(rate_N_per_mm=[.01, 1]), "no_force_window"),
    (dict(step_mm=3), "no_grid_point"),
    (dict(projection_mm=[20, 20]), "outside_adjustment"),
    (dict(projection_mm=[20.4, 20.4]), "compression_reserve"),
])
def test_rejected_limits(changes, issue):
    result = travel(compression_mm=[.3, 1.8], **changes)
    assert not result["passed"] and result["issue"] == issue


def test_linear_force_window_and_board_gap():
    s = spec()
    s["max_pair_force_N"] = .9
    r = screen_travel(PickupTravel(**s), "A", 8, {"part": 4})
    assert r["passed"] and r["effective_compression_mm"] == pytest.approx([.3, .84375])
    assert r["cases"]["part"]["pair_upper_N"] <= .9
    s["min_plate_gap_mm"] = 20
    assert screen_travel(PickupTravel(**s), "A", 8, {"part": 4})["issue"] == "plate_gap"


def test_distinct_work_heights_require_a_feasible_adjustment(study, product_inputs):
    _, _, _, plan, request = product_inputs
    _, t, s = study
    second = request["variants"][1]
    second["transform"] = second["transform"].copy()
    second["transform"][11] = .0008
    assert not plan()["jobs"]
    s["travel"] = spec()
    a = plan()
    assert not a["jobs"] and "vertical_travel" in a["pickup"]["search"]["issues"]
    o = t["options"][0]
    t["options"].append(dict(o, name="B", capacity=dict(o["capacity"], total_cost_minor=1000),
                             stem_min_mm=8.98, stem_max_mm=9, bore_mm=9.5))
    travel_options = s["travel"]["options"]
    travel_options["B"] = dict(travel_options["A"], compression_mm=[.3, 1.8])
    r = plan()
    assert r["pickup"]["selected"]["option"] == "B" and not r["production_release"]
    job, = r["jobs"]
    assert job["part"]["parameters"]["StemD"] == 9.5
    projection = r["pickup"]["selected"]["projection_mm"]
    assert str(projection) in job["drawing"]["notes"][-1]
    t["patterns"] = [dict(pitch_mm=20, shift_x_mm=0)]
    t["duty"]["preserve"] = dict(option="A", pattern=0)
    hold = plan()
    assert not hold["jobs"] and hold["pickup"]["preservation"]["status"] == "reference_geometry_unavailable"


def test_each_stock_uses_its_own_underside(study):
    from test_pickup_search import stock

    plan, _, s = study
    s.update(travel=spec(), stocks=[stock(8, cost=20), stock(10, cost=1)])
    s["travel"]["options"]["A"]["projection_mm"] = [19.4, 22]
    r = plan()
    assert r["pickup"]["selected"]["stock"] == 0
    assert r["pickup"]["travel"]["1/A"]["issue"] == "outside_adjustment"
    assert r["jobs"][0]["part"]["parameters"]["Thick"] == 8


def test_invalid_grid_and_option_set(study):
    _, t, s = study
    s["travel"] = spec()
    option = s["travel"]["options"].pop("A")
    s["travel"]["options"]["other"] = option
    with pytest.raises(ValidationError, match="exact pickup"):
        PickupPlate(**t)
    option.update(step_mm=.7)
    with pytest.raises(ValidationError, match="same grid"):
        PickupTravel(**s["travel"])
