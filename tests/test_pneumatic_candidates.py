"""Synthetic comparison cases. No vendor, pricing or project duty evidence."""
import math

import pytest

from cadmcp.pneumatic_candidates import Candidate, Demand, Review, compare_candidates, compare_duties


def _demand(**changes):
    return dict(occurrence="Station/Drive", duty_source="case A", required_stroke_mm=148,
                required_push_N=110, required_pull_N=90, supply_min_MPa=.5, exhaust_max_MPa=.06) | changes


def _review(verdict="acceptable"):
    return dict(source="review record", verdict=verdict)


def _candidate(model="Test", **changes):
    return dict(model=model, geometry_source="test drawing", push_area_mm2=310, pull_area_mm2=260,
                usable_stroke_mm=160, push_loss_N=8, pull_loss_N=6, cost_cny=260,
                cost_source="test quote", safety_review=_review(), manufacturing_review=_review(),
                installation_review=_review()) | changes


def test_supported_margins_and_auditable_sources():
    candidate = Candidate(**_candidate())
    result = compare_candidates(Demand(**_demand()), [candidate])
    assert result["status"] == "review_only" and result["production_release"] is False
    assert result["recommendation"] == "Test" and result["ranking"] == ["Test"]
    row, = result["candidates"]
    assert row["status"] == "eligible" and not row["missing"] and not row["failed_reviews"]
    assert row["available"] == pytest.approx({"push_N": 131.4, "pull_N": 105.4})
    assert row["margins"] == pytest.approx({"stroke_mm": 12, "push_N": 21.4, "pull_N": 15.4})
    assert row["inputs"] == {**_demand(), **candidate.model_dump()}


def test_missing_demand_or_candidate_fields_are_never_assumed():
    result = compare_candidates({"occurrence": "Drive"}, [dict(model="T")])
    row, = result["candidates"]
    assert row["status"] == "missing_inputs" and not row["available"] and not row["margins"]
    assert set(row["missing"]) == (_demand().keys() | _candidate().keys()) - {"occurrence", "model"}
    assert result["status"] == "hold" and not result["ranking"] and result["recommendation"] is None
    assert compare_candidates(_demand(), [])["status"] == "hold"


@pytest.mark.parametrize("key", sorted((_demand().keys() | _candidate().keys()) - {"occurrence", "model"}))
def test_each_missing_item_blocks_an_otherwise_acceptable_model(key):
    demand, candidate = _demand(), _candidate()
    (candidate if key in candidate else demand).pop(key)
    result = compare_candidates(demand, [candidate])
    row, = result["candidates"]
    assert row["missing"] == [key]
    assert result["recommendation"] is None and not result["ranking"]


@pytest.mark.parametrize("key", ["safety_review", "manufacturing_review", "installation_review"])
def test_no_low_price_can_offset_a_negative_review(key):
    bad = _candidate("Cheap", cost_cny=1, **{key: _review("rejected")})
    result = compare_candidates(_demand(), [bad, _candidate()])
    row = result["candidates"][0]
    assert row["failed_reviews"] == [key] and row["status"] == "rejected"
    assert result["ranking"] == ["Test"] and result["recommendation"] == "Test"


def test_deficits_and_missing_evidence_are_both_visible():
    row, = compare_candidates(_demand(required_pull_N=110), [
        _candidate(usable_stroke_mm=145, cost_source=None, geometry_source=None),
    ])["candidates"]
    assert row["deficits"] == ["stroke_mm", "pull_N"]
    assert row["margins"] == pytest.approx({"stroke_mm": -3, "push_N": 21.4, "pull_N": -4.6})
    assert row["missing"] == ["geometry_source", "cost_source"] and row["status"] == "rejected"


def test_price_then_manufacture_then_installation_and_no_arbitrary_tie_break():
    preferred = _review("preferred")
    options = [_candidate("Install", installation_review=preferred),
               _candidate("Manufacture", manufacturing_review=preferred),
               _candidate("Both", installation_review=preferred, manufacturing_review=preferred),
               _candidate("Affordable", cost_cny=195)]
    result = compare_candidates(_demand(), options)
    assert result["ranking"] == ["Affordable", "Both", "Manufacture", "Install"]
    assert result["recommendation"] == "Affordable"
    tie = compare_candidates(_demand(), options + [_candidate("Equal", cost_cny=195)])
    assert tie["tied_first"] == ["Affordable", "Equal"] and tie["recommendation"] is None
    assert tie["production_release"] is False


@pytest.mark.parametrize("unpriced", [dict(cost_cny=None), dict(cost_source=None)])
def test_unpriced_model_cannot_be_skipped_at_equal_or_better_safety(unpriced):
    for verdict in ["preferred", "acceptable"]:
        pending = _candidate("Pending", safety_review=_review(verdict), **unpriced)
        result = compare_candidates(_demand(), [_candidate(), pending])
        assert result["status"] == "hold" and not result["ranking"]
        assert result["recommendation"] is None and result["comparison"]["missing"] == ["Pending"]
        assert result["comparison"]["criterion"] == "cost_cny"
    safer = _candidate(safety_review=_review("preferred"))
    assert compare_candidates(_demand(), [pending, safer])["recommendation"] == "Test"


def test_same_risk_and_price_compare_manufacture_before_installation():
    options = [_candidate("Install", installation_review=_review("preferred")),
               _candidate("Make", manufacturing_review=_review("preferred"))]
    for order in (options, options[::-1]):
        result = compare_candidates(_demand(), order)
        assert result["recommendation"] == "Make"
        assert [step["criterion"] for step in result["comparison"]["comparisons"]] == [
            "residual_risk", "cost_cny", "manufacturing_difficulty"]
        assert not result["purchase_authorized"] and not result["evidence_verified"]
    with pytest.raises(ValueError, match="duplicate"):
        compare_candidates(_demand(), [_candidate(), _candidate("test")])


def test_one_model_must_meet_every_duty_without_borrowing_force_from_other_cases():
    demands = [_demand(required_pull_N=105.4, required_push_N=12),
               _demand(duty_source="case B", required_pull_N=40, required_push_N=100,
                       supply_min_MPa=.35, required_stroke_mm=160)]
    strong = _candidate("Stronger", push_area_mm2=380, pull_area_mm2=300, cost_cny=310)
    result = compare_duties(demands, [_candidate(), strong])
    first, second = result["candidates"]
    assert first["duties"][0]["margins"]["pull_N"] == pytest.approx(0, abs=1e-9)
    assert first["duties"][1]["margins"]["push_N"] == pytest.approx(-15.1)
    assert first["margins"] == pytest.approx({"push_N": -15.1, "pull_N": 0, "stroke_mm": 0}, abs=1e-9)
    assert first["deficits"] == ["push_N"] and first["failed_reviews"] == []
    assert second["status"] == "eligible" and result["ranking"] == ["Stronger"]
    assert result["recommendation"] == "Stronger"
    assert [d["inputs"]["duty_source"] for d in second["duties"]] == ["case A", "case B"]


def test_no_aggregate_force_if_one_case_lacks_pressure():
    cases = [_demand(), _demand(duty_source="case B", supply_min_MPa=None)]
    result = compare_duties(cases, [_candidate()])
    row, = result["candidates"]
    assert row["available"] == {} and row["margins"] == {"stroke_mm": 12}
    assert row["missing"] == ["supply_min_MPa"] and row["status"] == "missing_inputs"
    assert row["duties"][0]["available"]["push_N"] == pytest.approx(131.4)
    assert result["status"] == "hold" and result["recommendation"] is None


@pytest.mark.parametrize("fields", [
    dict(occurrence="  "), dict(required_stroke_mm=0), dict(required_push_N=True),
    dict(required_push_N=0, required_pull_N=0), dict(supply_min_MPa="0.5"),
    dict(exhaust_max_MPa=math.inf), dict(unknown=0),
])
def test_strict_demand(fields):
    with pytest.raises(ValueError):
        Demand(**_demand(**fields))


@pytest.mark.parametrize("fields", [
    dict(model=" "), dict(push_area_mm2=False), dict(cost_cny=-1), dict(cost_cny=math.nan),
    dict(cost_source=" "), dict(pull_loss_N=-.1), dict(installation_review=True),
    dict(safety_review={"verdict": "preferred"}), dict(safety_review={"source": "file"}),
    dict(manufacturing_review=_review("unverified")), dict(unused=2),
])
def test_strict_candidate_and_reviews(fields):
    with pytest.raises(ValueError):
        Candidate(**_candidate(**fields))


def test_invalid_mutated_inputs_are_rechecked():
    candidate = Candidate(**_candidate())
    candidate.safety_review = Review.model_construct(source=" ", verdict="preferred")
    with pytest.raises(ValueError):
        compare_candidates(_demand(), [candidate])
    with pytest.raises(ValueError, match="overflow"):
        compare_candidates(_demand(supply_min_MPa=1e307), [_candidate()])


def test_invalid_scope_cannot_return_a_ranking():
    with pytest.raises(ValueError, match="same occurrence"):
        compare_duties([_demand(), _demand(occurrence="Other")], [_candidate()])
    with pytest.raises(ValueError, match="demands"):
        compare_duties([], [_candidate()])
    with pytest.raises(ValueError, match="candidates"):
        compare_candidates(_demand(), (_candidate(),))
    with pytest.raises(ValueError, match="duplicate"):
        compare_candidates(_demand(), [_candidate(), _candidate(" Test ")])
