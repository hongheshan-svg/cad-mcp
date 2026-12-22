import pytest
from pydantic import ValidationError

from cadmcp.captive_bracing import CaptiveBracing, fit_limits
from cadmcp.gateway import server
from test_adjuster_relief import invoke
from test_backed_fastening import _pin, request_data  # noqa: F401
from test_backed_loads import group  # noqa: F401
from test_backed_pins import _box
from test_pin_bracing import inputs


def sample(group, tmp_path):
    d = dict(basis="ideal", shaft_minus_mm=0, bore_plus_mm=0, side_location_mm=0, eccentricity_mm=0,
             head_diameter_pm_mm=0, seat_diameter_pm_mm=0, head_thickness_pm_mm=0, seat_depth_pm_mm=0,
             plate_thickness_pm_mm=0, length_pm_mm=0)
    return dict(inputs(group, tmp_path), service="loose_bench", deviations=d, flange_diameter_mm=6.,
                flange_thickness_mm=1., seat_diameter_mm=6.4, seat_depth_mm=1.2)


def run(q):
    return invoke("cad_trial_captive_pins", request=q)


def test_bench_only_and_longest_projection(group, tmp_path, svc):
    q = sample(group, tmp_path)
    r = run(q)
    assert r["ok"] and not svc.sessions and r["status"] == "hold" and not r["selection_review"]["preferred"]
    assert r["backing_motion"]["status"] == "bench_only"
    row, = r["layouts"]
    assert row["screening"] == "trial_only"
    assert row["geometry"]["guide_length_mm"] == pytest.approx(6.8)
    assert r["limits"]["projection_mm"] == pytest.approx([4., 4.2])
    assert all(c["root_bound_Nmm"] == pytest.approx(c["demand_N"]*4.2)
               for c in row["samples"][0]["cases"][0]["contacts"])
    assert r["uses"][0]["quantity"] == 8 and len(r["jobs"]) == 1
    assert r["uses"][0]["source"] == q["pin_part_no"]
    assert r["export"]["pin"]["scope"] == "trial_flange_pin"
    assert r["export"]["pin"]["length_mm"] == 12.
    assert len(r["export"]["assembly"]["members"]) == 15
    assert not any(r[k] for k in ("native_verified", "strength_verified", "service_verified",
                                  "assembly_authorized", "production_release", "purchase_authorized"))


def test_real_clearance_gives_no_credit(group, tmp_path):
    q = sample(group, tmp_path)
    q["deviations"].update(shaft_minus_mm=.01, bore_plus_mm=.02, side_location_mm=.02)
    r = run(q)
    assert not r["export"] and not r["limits"]["credit_ideal_contact"]
    assert r["limits"]["side_gap_mm"] == pytest.approx([-.035, .04])
    row, = r["layouts"]
    assert row["screening"] == "conflict" and row["samples"][0]["peak_pin_N"] == 0
    assert row["reserve_N"] == pytest.approx(r["baseline"]["window"]["reserve_N"])


@pytest.mark.parametrize("obstacle", [None, 7., 15.])
def test_unregistered_or_blocked_withdrawal(group, tmp_path, obstacle):
    q = sample(group, tmp_path)
    q.update(service="withdraw_backing", service_clearance_mm=.1)
    joint = q["template"]["joint"]
    if obstacle:
        joint["neighbors"]["crossbar"] = dict(part=_pin(tmp_path, "bar", _box(-9, -6, obstacle, 18, 12, 1)),
                                              pose=joint["clamped"]["pose"])
    r = run(q)
    assert r["ok"] and not r["export"] and not r["jobs"] and "backing_motion" in r["pending"]
    assert r["backing_motion"]["status"] == ("blocked" if obstacle else "unknown")


def test_stack_conflicts_and_contract(group, tmp_path):
    q = sample(group, tmp_path)
    q["deviations"].update(eccentricity_mm=1.1, seat_depth_pm_mm=.3, plate_thickness_pm_mm=.6)
    limits = fit_limits(CaptiveBracing.model_validate(q), 8.)
    assert set(limits["conflicts"]) == {"head_binding", "lost_shoulder", "flange_protrusion", "short_guide"}
    for change in [dict(flange_diameter_mm=4), dict(service="withdraw_backing"), dict(deviations={})]:
        with pytest.raises(ValidationError):
            CaptiveBracing.model_validate(dict(q, **change))


def test_activity(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=["captive-pins"])
    assert "cad_trial_captive_pins" in plan["activities"]["suggested_tools"]
    assert "cad_trial_captive_pins" in str(invoke("cad_get_workflow", topics=plan["topics"]))
