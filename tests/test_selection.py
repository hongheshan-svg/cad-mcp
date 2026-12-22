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


def test_tap_selection_blocks_readback_on_commit_pressure(svc, tap_work, monkeypatch):
    from cadmcp.errors import CadError
    from cadmcp.gateway import drawing_pool

    adapter, path = tap_work
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=16000, available_commit_mb=5000))
    monkeypatch.setattr(adapter, "inspect_with_hole_walls", lambda *a, **kw: pytest.fail("unexpected CAD read"),
                        raising=False)
    with pytest.raises(CadError) as exc:
        svc.compare_tap_selection(tap_request(path))
    assert exc.value.code == "TARGET_BUSY"
    assert exc.value.details["shortfall_mb"]["available_commit_mb"] > 0


def test_mcp_native_selection_reads_once_per_call_and_never_offsets_cross_body_tip(svc, tap_work, monkeypatch):
    import anyio

    from cadmcp.gateway.server import init

    adapter, path = tap_work
    calls = []

    def measure(file, walls, *, tap_layout):
        assert file == path and tap_layout and not walls
        calls.append(file)
        return tap_native("Plate" if len(calls) == 1 else "Tube")

    monkeypatch.setattr(adapter, "inspect_with_hole_walls", measure, raising=False)
    request = tap_request(path)
    server = init(svc)

    async def run():
        for preferred in (["low"], []):
            result = await server.call_tool("cad_compare_selection", {"request": request.model_dump(mode="json")})
            r = result.structured_content
            assert r["ok"] and r["preferred"] == preferred and not r["production_release"]
        for row in r["assessments"]:
            assert row["status"] == "pending" and row["evidence_gaps"]["residual_risk"] == ["tap_source"]
            assert row["tap_source"]["holes"][0]["geometry"]["actual"]["reason"] == "cross_body_tip"

    anyio.run(run)
    assert len(calls) == 2


@pytest.mark.parametrize("case", ["configuration", "depth", "sites", "extra", "unknown", "stale_layout"])
def test_bound_selection_checks_complete_tapped_scope(svc, tap_work, monkeypatch, case):
    adapter, path = tap_work
    request = tap_request(path)
    data = tap_native()
    tap = data["features"][0]
    if case == "configuration":
        data["configuration"] = "Other"
    elif case == "depth":
        tap["hole_definition"]["thread_depth_mm"] += 1
    elif case == "sites":
        request.tap_sources["low"].holes[0].tap_layout.sites[0].end_mm[2] = 9.
    elif case == "extra":
        data["features"].append(dict(tap, name="Extra"))
    elif case == "unknown":
        data["features"].append(dict(name="Other", type="HoleWzd", hole_definition={"status": "unreadable"}))
    elif case == "stale_layout":
        tap.pop("tap_measurement")
        tap["tap_layout"] = dict(status="located", **request.tap_sources["low"].holes[0].tap_layout.model_dump())
    monkeypatch.setattr(adapter, "inspect_with_hole_walls", lambda *a, **kw: data, raising=False)
    r = svc.compare_tap_selection(request)
    assert r["preferred"] == (["high"] if case == "sites" else [])
    assert r["assessments"][0]["pending"] == ["tap_source"]


@pytest.mark.parametrize("case", ["before", "during", "after", "conflict", "outside"])
def test_change_to_bound_source_aborts_comparison(svc, tap_work, monkeypatch, case):
    from cadmcp.errors import CadError

    adapter, path = tap_work
    request = tap_request(path)
    calls = []
    high = request.tap_sources["high"]
    if case == "before":
        path.write_bytes(b"changed")
    elif case == "conflict":
        high.sha256 = "0"*64
    elif case == "after":
        second = path.with_name("Second.SLDPRT")
        second.write_bytes(path.read_bytes())
        high.file = second.name
    elif case == "outside":
        outside = path.parent.parent / "Outside.SLDPRT"
        outside.write_bytes(path.read_bytes())
        high.file = str(outside)

    def measure(file, *a, **kw):
        calls.append(file)
        if case == "during" or (case == "after" and file != path):
            path.write_bytes(b"changed")
        return tap_native()

    monkeypatch.setattr(adapter, "inspect_with_hole_walls", measure, raising=False)
    with pytest.raises(CadError):
        svc.compare_tap_selection(request)
    if case in ("before", "outside"):
        assert not calls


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


def test_bound_batch_pins_one_host_and_checks_each_document(svc, tap_work, monkeypatch):
    from contextlib import contextmanager

    adapter, path = tap_work
    other = path.with_name("Other.SLDPRT")
    other.write_bytes(path.read_bytes())
    request = tap_request(path)
    request.tap_sources["high"].file = other.name
    sequence = []

    @contextmanager
    def pin():
        sequence.append("pin")
        yield 123
        sequence.append("unpin")

    @contextmanager
    def sample(pid):
        assert pid == 123
        sequence.append("sample")
        yield
        sequence.append("stop")

    def measure(file, *a, **kw):
        sequence.append(file.name)
        return tap_native()

    monkeypatch.setattr(adapter, "single_project", pin, raising=False)
    monkeypatch.setattr(adapter, "project_memory", sample, raising=False)
    monkeypatch.setattr(adapter, "inspect_with_hole_walls", measure, raising=False)
    monkeypatch.setattr(svc.drawing_pool, "require_document_headroom", lambda a: sequence.append("budget"))
    assert svc.compare_tap_selection(request)["preferred"] == ["low"]
    assert sequence == ["pin", "sample", "budget", path.name, "budget", other.name, "stop", "unpin"]
