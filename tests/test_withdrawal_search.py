import pytest
from pydantic import ValidationError

from cadmcp.withdrawal_search import WithdrawalSearch, classify_shift, propose_shifts, review_order


def _request(**changes):
    args = dict(name="trial", basis="synthetic", clearance_mm=.2, step_mm=1.,
                directions=[dict(axis=a, limit_mm=100) for a in ("+X", "-X", "-Z")])
    return WithdrawalSearch(**(args | changes))


def test_bands_include_handle_and_reversed_axis():
    row = dict(origin_mm=[423, 61, 12], outward=[0, 0, -1], site=4, sections=[
        dict(name=n, start_mm=a, end_mm=b, swept_diameter_mm=d)
        for n, a, b, d in [("head", 0, 40, 11.4), ("rod", 8, 160, 6.6), ("handle", 95, 230, 40.6)]])
    pos, neg, down = propose_shifts(_request(), ([410, -12, -51], [486, 96, -30]), [row])
    assert pos["withdrawal_mm"] == [17, 0, 0]
    assert neg["withdrawal_mm"] == [-67, 0, 0]
    assert down["governing_band"]["section"] == "handle"
    assert down["withdrawal_mm"] == [0, 0, -189]


def test_disjoint_band_does_not_force_a_long_jump():
    row = dict(origin_mm=[0, 0, 0], outward=[1, 0, 0], site=0, sections=[
        dict(name="near", start_mm=0, end_mm=5, swept_diameter_mm=4),
        dict(name="far", start_mm=10, end_mm=20, swept_diameter_mm=4)])
    option = next(propose_shifts(_request(), ([0, 0, 0], [2, 2, 2]), [row]))
    assert option["distance_mm"] == 6
    row["sections"][1]["start_mm"] = 8
    assert next(propose_shifts(_request(), ([0, 0, 0], [2, 2, 2]), [row]))["distance_mm"] == 21


@pytest.mark.parametrize("changes", [dict(clearance_mm=0), dict(step_mm=True), dict(basis=" "),
    dict(directions=[dict(axis="X", limit_mm=10)]), dict(directions=[dict(axis="+X", limit_mm=10)]*2),
    dict(directions=[dict(axis="+X", limit_mm=10, cost=3), dict(axis="-X", limit_mm=10)])])
def test_reject_ambiguous_inputs(changes):
    with pytest.raises(ValidationError):
        _request(**changes)


def test_priority_and_route_uncertainty():
    base = dict(endpoint_hits=[], intermediate_samples=[], groups=[dict(missing_or_unclear=[])],
                endpoint_results=[dict(status="clear")], travel_box_overlaps=[], travel_box_contacts=[])
    assert classify_shift(base) == "clearance_review"
    assert classify_shift(base | dict(travel_box_overlaps=["A"])) == "route_unresolved"
    assert classify_shift(base | dict(groups=[dict(missing_or_unclear=[1])])) == "release_unverified"
    assert classify_shift(base | dict(endpoint_results=[dict(status="review")])) == "access_not_clear"
    assert classify_shift(base | dict(intermediate_samples=[dict(hits=[dict(status="blocked")])])) == "collision"
    assert classify_shift(base | dict(travel_box_contacts=[dict(status="unresolved")])) == "route_unresolved"
    rows = [dict(axis=a, status=s, cost=c, distance_mm=d) for a, s, c, d in [
        ("+X", "collision", 0, 1), ("-X", "contact_review", 1, 1),
        ("-Y", "clearance_review", 2, 9), ("+Y", "clearance_review", 3, 2)]]
    assert review_order(rows) == ["-Y", "+Y", "-X"]
