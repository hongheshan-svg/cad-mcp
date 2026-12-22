import asyncio
import hashlib

import pytest

from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.learn.step_shoulders import measure_step_shoulders
from cadmcp.learn.step_taps import TapLocations, review_sites
from test_step_shoulders import sample
from test_step_taps import _drawing_spec


def _case(**changes):
    data = sample(blind=True, tip=True)
    report = measure_step_shoulders(data)
    site = dict(site="A", entry_mm=[0, 0, 0], inward=[0, 0, 1],
                pilot_diameter_mm=5.5, thread_depth_mm=4.2,
                pilot_shortfall_mm=.1, thread_excess_mm=.05,
                tap_process=dict(basis="test cutter", lead_mm=.8, overtravel_mm=.1, bottom_clearance_mm=.2),
                blind_limits=dict(basis="test limits", stock_min_mm=10, tip_max_mm=2.8,
                                  pilot_excess_mm=.1, wall_min_mm=1, step_mm=.1))
    site.update(changes)
    spec = _drawing_spec(report, [site], 4.2, 6)
    return data, report, spec


def _change(report, spec):
    result = review_sites(report, TapLocations.model_validate(spec))
    plan = result["drawing_reviews"][0]["change_review"]
    assert not plan["production_release"] and plan["review_required"]
    return plan["sites"][0]


def test_round_up_after_process_and_error_budget():
    _, report, spec = _case()
    row = _change(report, spec)
    assert row["nominal_shortfall_mm"] == 0 and row["process_shortfall_mm"] == pytest.approx(1.15)
    assert row["required_straight_mm"] == 5.45 and row["trial_straight_mm"] == 5.5
    assert row["increase_mm"] == 1.2 and row["tip_wall_mm"] == 1.6
    assert row["remaining_axial_mm"] == .05 and row["max_straight_mm"] == 6.1
    spec["drawing_groups"][0]["quantity"] = 2
    held = _change(report, spec)
    assert held["action"] == "resolve_group_before_trial" and "trial_straight_mm" not in held


@pytest.mark.parametrize("stock,action", [(9.4, "trial_deeper_blind_pilot"), (9.39, "no_deeper_setting"),
                                          (8, "review_existing_tip_wall")])
def test_stock_includes_worst_tip_and_overcut(stock, action):
    _, report, spec = _case()
    spec["sites"][0]["blind_limits"]["stock_min_mm"] = stock
    row = _change(report, spec)
    assert row["action"] == action
    assert ("trial_straight_mm" in row) == (stock == 9.4)
    if stock == 9.39:
        assert row["extra_stock_for_next_step_mm"] == .01


@pytest.mark.parametrize("field", ["pilot_shortfall_mm", "thread_excess_mm", "tap_process", "blind_limits"])
def test_missing_evidence_never_implies_zero(field):
    _, report, spec = _case(**{field: None})
    row = _change(report, spec)
    assert row["pending"] == [field] and "trial_straight_mm" not in row


def test_independent_pilot_callout_blocks_mismatched_trial():
    _, report, spec = _case()
    group = spec["drawing_groups"][0]
    group["straight_pilot_mm"] = 4.3
    assert _change(report, spec)["review_pilot_callout"]
    group["straight_pilot_mm"] = 7.05
    row = _change(report, spec)
    assert row["pending"] == ["drawn_pilot_depth"] and "trial_straight_mm" not in row


def test_wrong_tip_bound_and_open_end():
    _, report, spec = _case()
    spec["sites"][0]["blind_limits"]["tip_max_mm"] = 2.7
    with pytest.raises(ValueError, match="drill point"):
        _change(report, spec)
    slope = measure_step_shoulders(sample(blind=True, slope="valid"))
    spec.update(sha256=slope["sha256"], solid=slope["solid"])
    with pytest.raises(ValueError, match="open segment"):
        _change(slope, spec)
    spec["sites"][0].pop("blind_limits")
    row = _change(slope, spec)
    assert row["short_side_deficit_mm"] == pytest.approx(1.9625)
    assert row["long_side_deficit_mm"] == 0 and "trial_straight_mm" not in row


def test_mcp_checks_both_sources_before_returning_trial(tmp_path, monkeypatch):
    svc = CadService.from_config(None, workspace_root=str(tmp_path / "workspace"))
    monkeypatch.setattr(server, "_svc", svc)
    data, _, spec = _case()
    step, pdf = tmp_path / "P.step", tmp_path / "P.pdf"
    step.write_bytes(data)
    pdf.write_bytes(b"%PDF-1.4\ntest only")
    group = spec["drawing_groups"][0]
    group["drawing_sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()

    def call():
        args = dict(file=str(step), pdf=str(pdf), request=spec)
        return asyncio.run(server.mcp.call_tool("cad_review_step_threads", args)).structured_content

    assert call()["error"]["code"] == "POLICY_DENIED"
    svc.policy.read_allow.append(pdf)
    assert call()["error"]["code"] == "POLICY_DENIED"
    svc.policy.read_allow.append(step)
    result = call()
    assert result["ok"] and result["hash_verified"] and not result["drawing_verified"]
    assert not result["native_executed"] and not result["production_release"]
    assert result["drawing_reviews"][0]["change_review"]["sites"][0]["trial_straight_mm"] == 5.5
    step.write_bytes(data+b" ")
    assert call()["error"]["code"] == "CHECKS_NOT_PASSED"
    step.write_bytes(data)
    pdf.write_bytes(b"%PDF-1.4\nchanged")
    assert call()["error"]["code"] == "CHECKS_NOT_PASSED"
    assert not svc.sessions
