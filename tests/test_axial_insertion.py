from cadmcp.axial_insertion import insertion_review
from cadmcp.mating_land import MatingLand
from cadmcp.turned_evidence import BoreTolerance
import pytest


ROWS = [("外圆", "X", 0, 0, 17, 16, 16), ("B1", "X", 0, 0, 6, 9.06, 9.06),
        ("B1", "X", 0, 6, 17, 10.3, 10.3)]
TOLS = [BoreTolerance(bore="B1", diameter_mm=d, plus_minus_mm=t) for d, t in [(9.06, .04), (10.3, .06)]]
OD = [(-3, -1.8, 7.5), (-1.8, 0, 12.4), (0, 11, 9)]


def review(profile=OD, rows=ROWS, tolerances=TOLS):
    land = MatingLand(part="bush", basis="free state", bore="B1", start_mm=0, end_mm=11, diameter_mm=9,
                      insertion_profile=[dict(start_mm=a, end_mm=b, diameter_mm=d) for a, b, d in profile])
    return insertion_review(land, tolerances, rows)


def test_flange_seats_on_face_but_cannot_cross_bore():
    sweep = review()
    low, high = sweep["from_low_x"], sweep["from_high_x"]
    assert not sweep["production_release"]
    assert low["travel_mm"] == 11 and low["min_bore_radial_gap_mm"] == .01
    assert {pair["profile_index"] for pair in low["pairs"]} == {2}
    assert high["travel_mm"] == 20 and high["status"] == "nominal_interference"
    hit = high["critical"]
    assert hit["profile_index"] == 1 and not hit["overlaps_at_final"]
    assert (hit["travel_enter_mm"], hit["travel_exit_mm"]) == (12.2, 20)
    assert hit["min_bore_radial_gap_mm"] == -1.69


def test_submicron_transient_crossing_and_tolerance_contact():
    high = review([(-.0001, 0, 9.02), OD[-1]])["from_high_x"]
    assert high["status"] == "contact_risk"
    assert high["critical"]["min_bore_radial_gap_mm"] == 0
    assert high["nominal_radial_gap_mm"] == .02


def test_large_trailing_band_in_large_bore_crosses_small_bore():
    result = review([OD[-1], (11, 15, 10.1)])
    assert result["from_low_x"]["status"] == "nominal_interference"
    assert result["from_high_x"]["status"] == "nominal_land_clear_at_min_bore"


@pytest.mark.parametrize("profile", [[], OD[:-1], OD[::-1], [OD[0], OD[2]],
                                    [(-1, 1, 10), OD[-1]], [(0, 0, 9)], [(0, 11, 8)]])
def test_invalid_profile(profile):
    with pytest.raises(ValueError):
        review(profile)


@pytest.mark.parametrize("last", [("B1", "X", 0, 6, 15, 10.3, 10.3), ("B1", "X", 0, 7, 17, 10.3, 10.3),
                                  ("B1", "X", 1, 6, 17, 10.3, 10.3), ("B1", "Z", 0, 6, 17, 10.3, 10.3),
                                  ("B1", "X", 0, 6, 17, 10.3, 10.6)])
def test_unsupported_bore(last):
    with pytest.raises(ValueError):
        review(rows=[*ROWS[:2], last])


def test_no_unverified_diameters():
    with pytest.raises(ValueError):
        review(tolerances=TOLS[:1])
