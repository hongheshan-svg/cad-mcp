from types import SimpleNamespace

import pytest

from cadmcp.pilot_comparison import PilotComparison, compare_pilots


def study():
    budget = dict(tap_process=dict(basis="test", lead_mm=1., overtravel_mm=.15, bottom_clearance_mm=.2),
                  pilot_shortfall_mm=.1, pilot_excess_mm=.2, thread_excess_mm=.05)
    req = dict(site=0, tap="Body", entry_mm=[0, 0, 0], min_wall_mm=.5, budget=budget)
    return dict(requirements=[req], diagnostic_only=False, basis="test", comparison_basis="same batch",
                options=[dict(name=n, settings=[dict(site=0, new_straight_mm=10.)], total_cost=5,
                              setups=2, installation_minutes=10) for n in ("one", "two")])


def compare(data, holds=(), run=None):
    def measure(depths):
        return [dict(status="screened", changes=[
            dict(site=0, status="above_supplied_limit", nearest_mm=13-depths[0])])]
    return compare_pilots(PilotComparison.model_validate(data), {0: SimpleNamespace(depth_mm=7)},
                          run or measure, holds)


@pytest.mark.parametrize("first,second,winner", [
    (dict(total_cost=6, setups=1), dict(total_cost=5, setups=3), "two"),
    (dict(setups=1, installation_minutes=50), dict(setups=2), "one"),
    (dict(installation_minutes=15), dict(installation_minutes=8), "two"),
    (dict(), dict(), None),
    (dict(total_cost=None, setups=1), dict(), None),
    (dict(setups=None, installation_minutes=0), dict(), None),
    (dict(installation_minutes=None), dict(), None)])
def test_ties_and_missing_evidence(first, second, winner):
    raw = study()
    raw["options"][0].update(first)
    raw["options"][1].update(second)
    for _ in range(2):
        result = compare(raw)
        assert result["selected_for_review"] == winner and not result["production_release"]
        raw["options"].reverse()


@pytest.mark.parametrize("depth", [8.5, 9., 12., 13.])
def test_cheaper_setting_cannot_override_smaller_or_failed_margin(depth):
    raw = study()
    cheap = raw["options"][0]
    cheap["settings"][0]["new_straight_mm"] = depth
    cheap["total_cost"] = 1
    result = compare(raw)
    assert result["selected_for_review"] == "two"
    a, b = result["options"]
    assert b["weakest_margin_mm"] == pytest.approx(1.5)
    assert b["limiting"] == [dict(site=0, kind="tap_reserve", margin_mm=1.5)]
    assert b["trials"][0]["changes"][0]["nearest_mm"] == pytest.approx(2.8)
    if depth in (8.5, 13.):
        assert a["weakest_margin_mm"] is None and a["issues"]


def test_no_recommendation_for_diagnostics_missing_process_or_unresolved_source():
    raw = study()
    raw["options"][0]["total_cost"] = 1
    assert compare(raw)["selected_for_review"] == "one"
    assert not compare(raw, ["baseline_review"])["selected_for_review"]
    raw.pop("diagnostic_only")
    assert compare(raw)["holds"] == ["diagnostic_only"]
    raw["diagnostic_only"] = False
    raw["requirements"][0].pop("budget")
    assert "missing_process_budget" in compare(raw)["holds"]
    assert not compare(raw)["selected_for_review"]


def test_option_cannot_skip_sites_or_change_limits():
    for change in [dict(site="0"), dict(site=True), dict(min_wall_mm=.01), dict(new_straight_mm=0)]:
        raw = study()
        raw["options"][0]["settings"][0].update(change)
        with pytest.raises(ValueError):
            PilotComparison.model_validate(raw)
    for change in [dict(comparison_basis=None), dict(diagnostic_only=0)]:
        with pytest.raises(ValueError):
            PilotComparison.model_validate(study() | change)


def search_data(count=1):
    raw = study()
    raw.pop("options")
    raw["requirements"] = [dict(raw["requirements"][0], site=i) for i in range(count)]
    raw["search"] = [dict(sites=[i], step_mm=.1, max_cut_mm=9.) for i in range(count)]
    return raw


def auto(raw, original=8., run=None):
    def measure(depths):
        return [dict(status="screened", changes=[
            dict(site=k, status="above_supplied_limit", nearest_mm=9.6-d) for k, d in depths.items()])]
    sites = [s["site"] for s in raw["requirements"]]
    return compare_pilots(PilotComparison.model_validate(raw),
                          {k: SimpleNamespace(depth_mm=7) for k in sites}, run or measure, [],
                          schedule={k: SimpleNamespace(drill_depth_mm=original) for k in sites})


def test_program_grid_respects_budget_and_overcut():
    plan = auto(search_data())
    grid, = plan["generation"]["grids"]
    assert grid["required_mm"] == 8.5 and grid["first_mm"] == 8.6
    assert grid["nominal_ceiling_mm"] == 8.8
    assert [o["settings"][0]["new_straight_mm"] for o in plan["options"]] == [8.6, 8.7, 8.8]
    assert plan["selected_for_review"] == "grid-2"
    assert plan["options"][2]["limiting"][0]["kind"] == "wall"
    assert not plan["production_release"]


def test_shared_program_uses_tightest_requirement_and_does_not_deepen_adequate_group():
    raw = search_data(2)
    raw["search"] = [dict(sites=[1, 0], step_mm=.1, max_cut_mm=9.2)]
    raw["requirements"][1]["budget"] = dict(raw["requirements"][1]["budget"],
                                             pilot_shortfall_mm=.25, pilot_excess_mm=.4)
    result = auto(raw)
    assert result["generation"]["combinations"] == "2"
    assert [[s["new_straight_mm"] for s in o["settings"]] for o in result["options"]] == [[8.7, 8.7], [8.8, 8.8]]
    unchanged = auto(raw, original=8.72)
    assert unchanged["generation"]["grids"][0]["retain"]
    assert unchanged["options"][0]["settings"][0]["new_straight_mm"] == 8.72


def test_empty_grid_skips_geometry():
    raw = search_data()
    raw["search"][0]["max_cut_mm"] = 8.79
    result = auto(raw, run=lambda _: pytest.fail("no candidate should be cut"))
    assert result["options"] == [] and "empty_depth_window" in result["holds"]
    assert not result["selected_for_review"]


@pytest.mark.parametrize("count,expected,complete", [(2, 9, True), (3, 16, False), (10, 12, False)])
def test_combined_grid_enumeration_is_bounded_and_distinct(count, expected, complete):
    result = auto(search_data(count))
    meta = result["generation"]
    assert int(meta["combinations"]) == 3**count and meta["exhaustive"] is complete
    choices = {tuple(s["new_straight_mm"] for s in o["settings"]) for o in result["options"]}
    assert len(choices) == meta["evaluated"] == expected
    assert (8.6,)*count in choices and (8.8,)*count in choices
    if not complete:
        assert "partial_depth_search" in result["holds"] and not result["selected_for_review"]


def test_search_rejects_mixed_modes_incomplete_groups_and_missing_process():
    for field, value in (("options", study()["options"]), ("search", []),
                         ("requirements", [dict(study()["requirements"][0], budget=None)])):
        with pytest.raises(ValueError):
            PilotComparison.model_validate(search_data() | {field: value})
    for change in [dict(sites=[0, 0]), dict(sites=["0"]), dict(step_mm=0), dict(max_cut_mm=True)]:
        raw = search_data()
        raw["search"][0].update(change)
        with pytest.raises(ValueError):
            PilotComparison.model_validate(raw)
