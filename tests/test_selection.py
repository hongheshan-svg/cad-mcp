import pytest
from pydantic import ValidationError

from cadmcp.selection import SelectionReview, compare_selection


def option(name, risk=1, cost=100, manufacture=2, install=3):
    def metric(value):
        return dict(value=value, evidence="test report") if value is not None else None

    checks = {k: dict(status="pass", evidence="fixture") for k in
              ("function", "interface", "manufacturable", "installable", "moment", "life")}
    return dict(model=name, source="catalogue", checks=checks, residual_risk=metric(risk),
                total_cost_minor=metric(cost), manufacturing_difficulty=metric(manufacture),
                installation_difficulty=metric(install))


def review(*options):
    return compare_selection(SelectionReview(basis="test", cost_basis="one unit, CNY fen",
                                             safety_checks=["moment", "life"], options=list(options)))


def test_missing_or_failed_check_cannot_be_offset_by_price():
    a, b, c = [option(k, risk=0, cost=0) for k in "abc"]
    del a["checks"]["life"]
    b["checks"]["moment"]["status"] = "fail"
    c["checks"]["interface"]["status"] = "unknown"
    r = review(a, b, c, option("d", risk=None))
    assert [item["status"] for item in r["assessments"]] == ["pending", "rejected", "pending", "pending"]
    assert r["preferred"] == [] and r["status"] == "no_eligible_option"
    assert review(a, b, c, option("safe"))["preferred"] == ["safe"]


@pytest.mark.parametrize("other,level", [
    (option("cheap", 2, 1, 0, 0), 1), (option("easy", 1, 101, 0, 0), 2),
    (option("quick", 1, 100, 3, 0), 3), (option("slower", 1, 100, 2, 4), 4),
])
def test_fixed_priority(other, level):
    r = review(other, option("preferred"))
    assert r["preferred"] == ["preferred"] and len(r["comparisons"]) == level
    assert not r["purchase_authorized"] and not r["production_release"] and not r["evidence_verified"]


def test_one_decisive_reason_per_alternative_independent_of_input_order():
    options = [option("risk", 2, 1, 0, 0), option("cost", 1, 101, 0, 0),
               option("make", 1, 100, 3, 0), option("fit", 1, 100, 2, 4), option("best")]
    for sequence in (options, reversed(options)):
        report = review(*sequence)
        assert report["preferred"] == ["best"]
        assert [(s["criterion"], s["minimum"], s["excluded"]) for s in report["comparisons"]] == [
            ("residual_risk", 1, {"risk": 2}), ("total_cost_minor", 100, {"cost": 101}),
            ("manufacturing_difficulty", 2, {"make": 3}), ("installation_difficulty", 3, {"fit": 4})]


def test_recheck_mutated_safety_evidence_and_unquoted_safer_option():
    r = review(option("safer", risk=0, cost=None), option("cheap", risk=1, cost=1))
    assert not r["preferred"] and r["missing"] == ["safer"]
    request = SelectionReview(basis="test", cost_basis="test", safety_checks=["moment", "life"],
                              options=[option("A")])
    request.options[0].checks["life"].status = "unverified"
    with pytest.raises(ValidationError):
        compare_selection(request)


@pytest.mark.parametrize("field,metric", [
    ("manufacture", "manufacturing_difficulty"), ("install", "installation_difficulty")])
def test_early_lead_does_not_waive_other_principles(field, metric):
    first = option("first", risk=0, **{field: None})
    for others in ([], [option("riskier", cost=1)], [option("more expensive", risk=0, cost=101)]):
        result = review(*others, first)
        assert result["status"] == "incomplete_comparison" and result["preferred"] == []
        assert result["criterion"] == metric and result["missing"] == ["first"]
        assert not result["purchase_authorized"] and not result["production_release"]


def test_no_invented_cost_difficulty_or_tiebreak():
    assert review(option("A", cost=None))["preferred"] == []
    assert review(option("A", cost=None), option("B"))["criterion"] == "total_cost_minor"
    assert review(option("A", manufacture=None), option("B"))["criterion"] == "manufacturing_difficulty"
    assert review(option("A", install=None), option("B"))["criterion"] == "installation_difficulty"
    assert review(option("B"), option("A"))["preferred"] == ["A", "B"]
    with pytest.raises(ValidationError):
        review(option("A"), option("a"))
    with pytest.raises(ValidationError):
        review(option("A", cost=True))


def priced(name, purchase, fit, **kw):
    costs = {key: dict(value=value, evidence="fixture " + key) for key, value in
             zip(("procurement", "modifications", "manufacturing_inspection",
                  "installation_commissioning", "maintenance"), (purchase, 0, 10, fit, 5), strict=True)}
    return dict(option(name, cost=None, **kw), costs_minor=costs)


def test_total_includes_adaptation_inspection_commissioning_and_upkeep():
    a, b = priced("low purchase", 10, 100), priced("low total", 50, 5)
    result = review(a, b)
    assert result["cost_mode"] == "itemized"
    assert [r["compared_cost_minor"] for r in result["assessments"]] == [125, 70]
    assert result["preferred"] == ["low total"]
    assert review(a, priced("safer", 500, 200, risk=0))["preferred"] == ["safer"]
    assert review(a, priced("unsafe", 1, 1, risk=2))["preferred"] == ["low purchase"]


def test_omitted_cost_never_becomes_free_and_declared_totals_do_not_fill_gaps():
    a = priced("first", 0, 0, risk=0, manufacture=None, install=None)
    del a["costs_minor"]["modifications"], a["costs_minor"]["maintenance"]
    r = review(a, option("cheaper", cost=1))
    assert r["preferred"] == [] and r["missing"] == ["first"]
    first, other = r["assessments"]
    assert first["compared_cost_minor"] is other["compared_cost_minor"] is None
    assert list(first["evidence_gaps"]) == r["priority"]
    assert list(first["evidence_gaps"].values()) == [
        [], ["modifications", "maintenance"], ["manufacturing_difficulty"], ["installation_difficulty"]]
    assert len(other["evidence_gaps"]["total_cost_minor"]) == 5
    assert review(priced("same risk", 1, 1), option("total only"))["missing"] == ["total only"]


def test_reconcile_and_collect_pending_evidence_without_scoring():
    a = priced("a", 10, 5)
    a["total_cost_minor"] = dict(value=30, evidence="summary")
    assert review(a)["preferred"] == ["a"]
    a["total_cost_minor"]["value"] = 29
    with pytest.raises(ValidationError, match="matching cost items"):
        review(a)
    del a["costs_minor"]["maintenance"]
    with pytest.raises(ValidationError, match="matching cost items"):
        review(a)
    b = option("b", risk=None, cost=None)
    del b["checks"]["life"], b["checks"]["manufacturable"]
    b["checks"]["installable"]["status"] = "unknown"
    result = review(b)
    assert result["preferred"] == [] and result["cost_mode"] == "declared_total"
    assert list(result["assessments"][0]["evidence_gaps"].values()) == [
        ["life", "residual_risk"], ["total_cost_minor"], ["manufacturable"], ["installable"]]


def tap_request(path):
    from cadmcp.changeset import _sha256

    group = dict(name="Tap", type="tapped", standard="ISO", size="M6", thread_depth_mm=8,
                 tap_layout=dict(bore_mm=5, sites=[dict(start_mm=[0, 0, 0], end_mm=[0, 0, 10])]))
    source = dict(file=path.name, sha256=_sha256(path), configuration="D", holes=[group])
    return SelectionReview(basis="test", cost_basis="test", safety_checks=["moment", "life"],
                           options=[option("low", cost=0), option("high", cost=20)],
                           tap_sources={"low": source, "high": source})


def tap_native(body="Plate"):
    import math

    def rim(z):
        return dict(center_mm=[0, 0, z], radius_mm=2.5, axis=[0, 0, 1])

    angle = math.radians(59)
    raw = dict(status="read", walls=[dict(body="Plate", diameter_mm=5, area_mm2=50*math.pi, rims=[rim(0), rim(10)])],
               sketches=[dict(name="S", normal=[0, 0, 1], points=[[0, 0, 0]])],
               tips=[dict(**rim(10), body=body, area_mm2=math.pi*2.5**2/math.sin(angle),
                          half_angle_rad=angle, rims=[rim(10)])])
    return dict(kind="part", configuration="D", features=[dict(name="Tap", type="HoleWzd", suppressed=False,
                hole_definition=dict(status="read", type="tapped", size="M6", standard="ISO", thread_depth_mm=8),
                tap_measurement=raw)])


@pytest.fixture
def tap_work(svc, monkeypatch):
    from cadmcp.gateway import drawing_pool

    # Mock CAD measurements must not depend on other projects running on this host.
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=16000))
    svc.change_begin("Trial")
    session = svc._session()
    path = session.work / "Plate.SLDPRT"
    path.write_bytes(b"test plate")
    return svc.targets[session.target_id].adapter, path


def test_binding_never_falls_back_to_unbound_selection(tap_work):
    _, path = tap_work
    request = tap_request(path)
    assert compare_selection(request)["preferred"] == []
    for key in ("thread_depth_mm", "tap_layout"):
        fields = request.model_dump()
        del fields["tap_sources"]["low"]["holes"][0][key]
        with pytest.raises(ValidationError):
            SelectionReview.model_validate(fields)
    with pytest.raises(ValidationError):
        SelectionReview.model_validate(dict(request.model_dump(), safety_checks=["moment", "life", "tap_source"]))
    request.tap_sources.pop("high")
    with pytest.raises(ValidationError):
        compare_selection(request)
