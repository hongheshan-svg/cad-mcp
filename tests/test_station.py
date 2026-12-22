"""Synthetic single-cycle schedules and review decisions. No CAD or plant data."""
from copy import deepcopy

import anyio
import pytest

from cadmcp.station import StationBrief, StationProposal, plan_station
from test_pneumatic_candidates import _candidate, _demand, _review


def _component(key, model, role, number=None, config="Default"):
    return dict(occurrence=key, model=model, role=role, part_no=number,
                configuration=config, basis="test bill of materials")


def _action(key, resource, *after):
    return dict(id=key, objective=key, source="test sequence", resources=[resource], after=list(after))


def _case():
    components = [_component("Tool/1", "Tool", "part", "T01"),
                  _component("Tool/2", "Tool", "part", "T01"),
                  _component("Tool/3", "Tool", "part", "T02", "Short"),
                  _component("Gauge", "Meter", "buy"),
                  _component("Act/1", "Drive", "cylinder"),
                  _component("Support", "Frame", "assembly", "A01")]
    # Supply actions and plans in independent orders. The gauge can measure
    # during advance, and release must wait for the slower of the two.
    actions = [_action("release", "Act/1", "measure", "advance"),
               _action("load", "Tool/1"),
               _action("measure", "Gauge", "load"),
               _action("advance", "Act/1", "load"),
               _action("eject", "Tool/1", "release")]
    brief = dict(project="Example", station="Test", revision="1", configuration="Run",
                 scope_source="test specification", input_state="loaded", output_state="tested",
                 safe_stop="stopped", safe_stop_source="test review", cycle_limit_s=.9,
                 cycle_source="test budget", components=components, actions=actions)
    plans = [dict(action=key, duration_s=duration, timing_source="test times", verification="test check")
             for key, duration in (("load", .1), ("advance", .3), ("release", .4), ("eject", .1),
                                   ("measure", .2))]
    plans[1]["demands"] = [_demand(occurrence="Act/1", required_push_N=90, required_pull_N=65)]
    plans[2]["demands"] = [_demand(occurrence="Act/1", duty_source="case B", supply_min_MPa=.35,
                                   required_push_N=75, required_pull_N=55)]
    cheap = _candidate("Cheap", cost_cny=1, push_area_mm2=230, pull_area_mm2=190)
    return brief, dict(plans=plans, candidates={"Act/1": [cheap, _candidate("Drive", cost_cny=175.3)]})


def _reasons(report):
    return {issue["reason"] for issue in report["issues"]}


def test_parallel_branch_critical_path_and_exact_decimal_boundary():
    brief, proposal = _case()
    saved = deepcopy((brief, proposal))
    report = plan_station(brief, proposal)
    assert (brief, proposal) == saved
    assert plan_station(StationBrief(**brief), StationProposal(**proposal)) == report
    assert report["status"] == "review_only" and report["production_release"] is False
    assert report["issues"] == [] and report["cycle_margin_s"] == 0
    assert report["single_cycle_s"] == .9
    assert report["critical_path"] == ["load", "advance", "release", "eject"]
    times = {row["id"]: (row["start_s"], row["end_s"]) for row in report["schedule"]}
    assert times == {"load": (0, .1), "advance": (.1, .4), "measure": (.1, .3),
                     "release": (.4, .8), "eject": (.8, .9)}
    proposal["plans"][-1]["duration_s"] = .35
    slower = plan_station(brief, proposal)
    assert slower["critical_path"] == ["load", "measure", "release", "eject"]
    assert slower["cycle_margin_s"] == -.05
    assert slower["status"] == "hold" and "cycle_limit_exceeded" in _reasons(slower)
    assert slower["brief_sha256"] == report["brief_sha256"]
    assert slower["proposal_sha256"] != report["proposal_sha256"]


def test_missing_timing_blocks_only_downstream_actions_and_total():
    brief, proposal = _case()
    proposal["plans"][1].pop("timing_source")
    report = plan_station(brief, proposal)
    assert report["status"] == "hold"
    assert dict(reason="missing_plan_input", action="advance", field="timing_source") in report["issues"]
    schedule = {row["id"]: row for row in report["schedule"]}
    assert schedule["advance"]["end_s"] is None and schedule["measure"]["end_s"] == .3
    assert schedule["release"]["start_s"] is schedule["eject"]["end_s"] is None
    assert report["single_cycle_s"] is report["cycle_margin_s"] is None
    assert not report["critical_path"]


@pytest.mark.parametrize("field", ["input_state", "output_state", "safe_stop", "safe_stop_source",
                                   "cycle_limit_s", "cycle_source"])
def test_missing_brief_is_not_filled_in_by_a_complete_proposal(field):
    brief, proposal = _case()
    brief.pop(field)
    report = plan_station(brief, proposal)
    assert report["status"] == "hold"
    assert report["issues"] == [dict(reason="missing_requirement", field=field)]
    if field.startswith("cycle_"):
        assert report["cycle_margin_s"] is None


@pytest.mark.parametrize("duration", [0, -1, True, "1", float("nan"), float("inf")])
def test_duration_must_be_a_positive_finite_number(duration):
    brief, proposal = _case()
    proposal["plans"][0]["duration_s"] = duration
    with pytest.raises(ValueError, match="duration_s"):
        plan_station(brief, proposal)


def test_exclusive_resource_order_is_transitive_and_never_inferred_from_input_order():
    brief, proposal = _case()
    # load and eject share Tool/1 with an indirect precedence path, which is valid.
    assert not plan_station(brief, proposal)["issues"]
    brief["actions"][2]["resources"] = ["Tool/2"]
    brief["actions"][3]["resources"].append("Tool/2")
    report = plan_station(brief, proposal)
    assert report["status"] == "hold"
    issue, = report["issues"]
    assert issue["reason"] == "unordered_resource" and issue["occurrence"] == "Tool/2"
    assert set(issue["actions"]) == {"measure", "advance"}


def test_drawing_reuse_key_includes_configuration_and_keeps_every_occurrence():
    report = plan_station(*_case())
    groups = {(g["model"], g["configuration"]): g for g in report["drawing_tasks"]}
    assert set(groups) == {("Tool", "Default"), ("Tool", "Short"), ("Frame", "Default")}
    assert groups["Tool", "Default"]["quantity"] == 2
    assert groups["Tool", "Default"]["occurrences"] == ["Tool/1", "Tool/2"]
    assert groups["Tool", "Short"]["part_no"] == "T02"
    assert sum(g["quantity"] for g in report["component_groups"]) == 6


def test_missing_scope_and_classification_hold_even_if_motion_is_feasible():
    brief, proposal = _case()
    brief["components"][2].pop("part_no")
    brief["components"][3].update(role="unresolved")
    brief["components"][5]["part_no"] = "T01"
    brief.update(safe_stop_source=None, cycle_source=None, unresolved=["fixture pending"])
    report = plan_station(brief, proposal)
    assert report["status"] == "hold" and report["cycle_margin_s"] is None
    assert {"component_basis", "missing_part_no", "conflicting_part_no", "unresolved"} <= _reasons(report)
    assert {i["field"] for i in report["issues"] if i["reason"] == "missing_requirement"} == {
        "safe_stop_source", "cycle_source",
    }


def test_empty_scope_or_missing_action_plan_never_passes_vacuously():
    brief, proposal = _case()
    empty = plan_station(dict(brief, actions=[], components=[]), {})
    assert empty["status"] == "hold" and empty["single_cycle_s"] is None
    assert empty["recommended_cylinders_cny"] is None
    assert {row["field"] for row in empty["issues"]} == {"components", "actions"}
    proposal["plans"].pop(2)
    brief["actions"][2]["resources"].clear()
    report = plan_station(brief, proposal)
    assert {"unassigned_action", "missing_plan_input", "cylinder_selection_pending"} <= _reasons(report)
    assert report["recommended_cylinders_cny"] is None
    assert report["cylinders"]["Act/1"]["demands"][1]["duty_source"] is None


def test_one_candidate_must_meet_both_cases_and_is_costed_once_per_occurrence():
    brief, proposal = _case()
    report = plan_station(brief, proposal)
    drive = report["cylinders"]["Act/1"]
    assert drive["actions"] == ["advance", "release"] and drive["current_model"] == "Drive"
    assert drive["recommendation"] == "Drive"
    cheap, _ = drive["candidates"]
    assert cheap["duties"][0]["status"] == "eligible"
    assert set(cheap["duties"][1]["deficits"]) == {"push_N", "pull_N"}
    assert report["recommended_cylinders_cny"] == 175.3
    brief["components"].append(_component("Act/2", "Drive", "cylinder"))
    assert "missing_cylinder_actions" in _reasons(plan_station(brief, proposal))
    brief["actions"][3]["resources"].append("Act/2")
    proposal["plans"][1]["demands"].append(_demand(occurrence="Act/2"))
    missing = plan_station(brief, proposal)
    assert "missing_candidates" in _reasons(missing) and missing["recommended_cylinders_cny"] is None
    proposal["candidates"]["Act/2"] = [_candidate("Drive", cost_cny=175.4)]
    both = plan_station(brief, proposal)
    assert both["status"] == "review_only" and both["recommended_cylinders_cny"] == 350.7
    proposal["candidates"]["Act/2"][0]["safety_review"] = _review("rejected")
    unsafe = plan_station(brief, proposal)
    assert "cylinder_selection_pending" in _reasons(unsafe) and unsafe["recommended_cylinders_cny"] is None
    proposal["candidates"] = {key: [_candidate("Drive", cost_cny=1e308)] for key in ("Act/1", "Act/2")}
    with pytest.raises(ValueError, match="overflow"):
        plan_station(brief, proposal)


def test_safer_cylinder_wins_both_duties_before_price_and_ease():
    brief, proposal = _case()
    options = proposal["candidates"]["Act/1"]
    options[1]["safety_review"] = _review("preferred")
    options.append(_candidate("Less costly", cost_cny=1, manufacturing_review=_review("preferred"),
                              installation_review=_review("preferred")))
    report = plan_station(brief, proposal)
    drive = report["cylinders"]["Act/1"]
    assert drive["recommendation"] == "Drive" and report["recommended_cylinders_cny"] == 175.3
    assert drive["comparison"]["comparisons"] == [
        dict(criterion="residual_risk", minimum=0, remaining=["Drive"], excluded={"Less costly": 1})]
    options[1]["cost_source"] = None
    pending = plan_station(brief, proposal)
    assert "cylinder_selection_pending" in _reasons(pending)
    assert pending["recommended_cylinders_cny"] is None


def test_model_change_needs_review_and_equal_rank_does_not_select_silently():
    brief, proposal = _case()
    alternative = _candidate("Alternative", cost_cny=152)
    proposal["candidates"]["Act/1"].append(alternative)
    changed = plan_station(brief, proposal)
    assert changed["status"] == "hold" and "model_change_requires_review" in _reasons(changed)
    assert changed["recommended_cylinders_cny"] == 152
    alternative["cost_cny"] = 175.3
    tie = plan_station(brief, proposal)
    assert "cylinder_selection_pending" in _reasons(tie) and tie["recommended_cylinders_cny"] is None


@pytest.mark.parametrize("case", ["component", "action", "plan", "unknown_plan", "cycle", "predecessor",
                                   "resource", "unknown_resource", "demand", "duplicate_demand",
                                   "classification", "unknown_cylinder", "ambiguous_key", "overflow"])
def test_invalid_sequence_scope_or_ambiguous_input_is_rejected(case):
    brief, proposal = _case()
    actions, components, plans = brief["actions"], brief["components"], proposal["plans"]
    if case == "component":
        components.append(components[0])
    elif case == "action":
        actions.append(actions[0])
    elif case == "plan":
        plans.append(plans[0])
    elif case == "unknown_plan":
        plans.append(dict(action="unknown"))
    elif case == "cycle":
        actions[1]["after"] = ["eject"]
    elif case == "predecessor":
        actions[2]["after"] = ["unlisted"]
    elif case == "resource":
        actions[0]["resources"] *= 2
    elif case == "unknown_resource":
        actions[0]["resources"] = ["unlisted"]
    elif case == "demand":
        plans[0]["demands"] = [_demand(occurrence="Act/1")]
    elif case == "duplicate_demand":
        plans[1]["demands"] *= 2
    elif case == "classification":
        components[1]["role"] = "buy"
    elif case == "unknown_cylinder":
        proposal["candidates"]["Gauge"] = [_candidate()]
    elif case == "ambiguous_key":
        proposal["candidates"][" Act/1 "] = [_candidate("Other")]
    elif case == "overflow":
        plans[0]["duration_s"] = plans[1]["duration_s"] = 1e308
    with pytest.raises(ValueError):
        plan_station(brief, proposal)


@pytest.mark.parametrize("index,missing_task", [(1, False), (2, True), (5, True)])
def test_independent_scope_detects_lost_quantity_and_drawing(index, missing_task):
    brief, proposal = _case()
    baseline = deepcopy(brief)
    removed = brief["components"].pop(index)
    unchecked = plan_station(brief, proposal)
    assert unchecked["status"] == "review_only" and unchecked["scope_comparison"] is None
    report = plan_station(brief, proposal, baseline)
    scope = report["scope_comparison"]
    assert report["status"] == "hold" and not report["production_release"]
    assert _reasons(report) == {"station_scope_changed"}
    assert scope["changes"] == [dict(reason="station_component_missing", key=removed["occurrence"],
                                     expected=removed, actual=None)]
    assert scope["baseline_drawing_tasks"] == plan_station(baseline, proposal)["drawing_tasks"]
    assert len(scope["baseline_drawing_tasks"]) == len(report["drawing_tasks"]) + int(missing_task)


def test_station_scope_tracks_revision_configuration_and_action_changes_by_stable_key():
    brief, proposal = _case()
    base = deepcopy(brief)
    brief["components"].reverse()
    brief["actions"].reverse()
    result = plan_station(brief, proposal, base)
    assert result["status"] == "review_only" and result["scope_comparison"]["changes"] == []
    brief["revision"] = "2"
    brief["components"][0]["configuration"] = "Modified"
    brief["actions"][0]["objective"] = "new goal"
    brief["components"].append(_component("Pilot", "Pin", "buy"))
    report = plan_station(brief, proposal, base)
    assert {c["reason"] for c in report["scope_comparison"]["changes"]} == {
        "station_component_changed", "station_requirement_changed",
        "station_action_changed", "station_component_added"}
    assert report["status"] == "hold"
    with pytest.raises(ValueError, match="baseline"):
        plan_station(brief, proposal, dict(base, components=[]))
    with pytest.raises(ValueError, match="duplicate"):
        plan_station(brief, proposal, dict(base, actions=base["actions"] * 2))


def test_mcp_station_plan_is_independent_of_cad_and_does_not_hide_invalid_sequences(monkeypatch):
    from cadmcp.gateway import server

    monkeypatch.setattr(server, "_svc", None)
    monkeypatch.setattr(server._jobs, "running", lambda: pytest.fail("unexpected CAD job query"))

    async def exercise():
        name = "cad_plan_station"
        tool = next(t for t in await server.mcp.list_tools() if t.name == name)
        assert tool.annotations.read_only_hint and tool.annotations.idempotent_hint
        assert not tool.annotations.destructive_hint and not tool.annotations.open_world_hint
        brief, proposal = _case()
        args = dict(brief=brief, proposal=proposal)
        result = (await server.mcp.call_tool(name, args)).structured_content
        assert result == {"ok": True, **plan_station(brief, proposal)}
        args["baseline"] = deepcopy(brief)
        brief["components"].pop(1)
        diff = (await server.mcp.call_tool(name, args)).structured_content
        assert diff["status"] == "hold"
        assert diff["scope_comparison"]["changes"][0]["key"] == "Tool/2"
        brief["actions"][1]["after"] = ["eject"]
        failed = (await server.mcp.call_tool(name, args)).structured_content
        assert not failed["ok"] and failed["error"]["code"] == "SPEC_INVALID"

    anyio.run(exercise)
