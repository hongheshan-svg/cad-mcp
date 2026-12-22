import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.gateway.sleeve_design import _saved_part, _saved_print, build, review
from cadmcp.sleeve_design import SleeveRequest, plan


def limits(low, high):
    return dict(low=low, high=high)


def request(**overrides):
    fit = dict(basis="simulated", shaft=limits(17.01, 17.03), housing=limits(32.06, 32.08),
               bore_clearance=limits(.05, .13), seat_clearance=limits(.04, .10), bore_pm=.01,
               outside_pm=.01, length_mm=4, length_pm=.05, axis_offset_max=.03, min_wall=7.2,
               nominal_grid_mm=.01)
    data = dict(name="RingReview", number="T-RING", title="Ring", mode="design", fit=fit,
                material="Q235A", material_basis="simulated", material_density_kg_m3=7850)
    return data | overrides


def route(code, risk, cost):
    def value(n):
        return dict(value=n, evidence="simulated")
    return dict(code=code, basis="simulated", material="Q235A", form="bar", outside_min=34,
                inside_max=0, outside_offset_max=.1, bore_offset_max=0, outside_cleanup_radial=.5,
                bore_cleanup_radial=0, usable_length=1000, facing_each_end=.5, kerf=2,
                bar_minor=cost, setup_minor=3000, processing_each_minor=60, installation_each_minor=15,
                service_each_minor=5, residual_risk=value(risk), manufacturing_difficulty=value(3),
                installation_difficulty=value(2), checks={k: dict(status="pass", evidence="simulated")
                for k in ("function", "interface", "manufacturable", "installable", "safety")})


def test_nominal_grid_and_minimum_wall():
    q = SleeveRequest(**request())
    result = plan(q)
    assert result["windows"]["common_margin_mm"] == .01
    t = result["target"]
    assert t["bore_gap_mm"] == [.07, .11] and t["seat_gap_mm"] == [.05, .09]
    assert t["worst_wall_mm"] == 7.405
    q.fit.min_wall = 7.42
    constrained = plan(q)["target"]
    assert constrained["outer_mm"] == 32.01 and constrained["inner_mm"] == 17.09
    q.fit.min_wall = 7.42001
    assert plan(q)["target"] is None


def test_batch_stock_yield_and_risk_before_price():
    tube = route("tube", 0, 50) | dict(form="tube", inside_max=16.8, bore_offset_max=.1, bore_cleanup_radial=.2)
    batch = dict(quantity=142, basis="simulated", cost_basis="cents",
                 routes=[tube, route("lower-risk", 1, 7000), route("cheap", 2, 50)])
    report = plan(SleeveRequest(**request(batch=batch)))["batch"]
    assert report["lots"][0]["problems"] == ["bore_cleanup"]
    assert report["lots"][1]["pieces_per_bar"] == 141 and report["lots"][1]["bars"] == 2
    assert sum(report["lots"][1]["costs_minor"].values()) == 7000*2 + 3000 + 80*142
    assert report["review"]["preferred"] == ["lower-risk"]
    batch["routes"][1]["checks"].pop("safety")
    batch["routes"][2]["usable_length"] = 4
    assert not plan(SleeveRequest(**request(batch=batch)))["batch"]["review"]["preferred"]


@pytest.mark.parametrize("overrides", [dict(mode="redesign"), dict(mode="reproduce"), dict(fit=None),
                                      dict(material_density_kg_m3=True), dict(hide=True)])
def test_invalid_request(overrides):
    with pytest.raises(ValidationError):
        SleeveRequest(**request(**overrides))


def save(tmp_path, data):
    path = tmp_path / "sleeve.json"
    path.write_bytes(json.dumps(data).encode())
    return str(path), hashlib.sha256(path.read_bytes()).hexdigest()


def test_compact_replay_and_source_guard(svc, tmp_path):
    svc.policy.read_allow.append(tmp_path)
    args = save(tmp_path, request())
    brief = review(svc, *args)
    assert brief["trial_available"] and not brief["native_executed"]
    assert set(brief["warning_rules"]) >= {"R001", "D008"}
    assert "steps" not in brief and "evidence" not in brief
    full = review(svc, *args, "evidence")
    assert len(json.dumps(brief))*3 < len(json.dumps(full))
    steps = review(svc, *args, "steps")["steps"]
    assert steps[0]["expect"]["bbox_mm"] == [32, 32, 4]
    assert steps[1]["expect"] == {"pdf_pages": 1}
    assert "±0.01" in steps[1]["spec"]["notes"][0]
    change = svc.change_begin("Sleeve")["change_id"]
    stamp = brief["plan_sha256"]
    assert build(svc, *args, stamp, change)["check_level"] == "specification"
    with pytest.raises(CadError, match="SW 2024"):
        build(svc, *args, stamp, change, 10, dry_run=False)
    changed = save(tmp_path, request(material_basis="other"))
    with pytest.raises(CadError, match="source digest"):
        build(svc, *args, stamp, change)
    with pytest.raises(CadError, match="plan changed"):
        build(svc, *changed, stamp, change)


def test_infeasible_withholds_steps(svc, tmp_path):
    svc.policy.read_allow.append(tmp_path)
    data = request()
    data["fit"]["nominal_grid_mm"] = 1
    result = review(svc, *save(tmp_path, data), "steps")
    assert result["holds"] and not result["trial_available"] and result["steps"] == []


def test_redesign_preserves_source_problems(svc, tmp_path):
    pytest.importorskip("OCP")
    from cadmcp.learn.step_pair import _write_step
    from test_round_sleeve import tube

    svc.policy.read_allow.append(tmp_path)
    data = _write_step(tube())
    path = tmp_path / "input.stp"
    path.write_bytes(data)
    ref = dict(step=dict(file=str(path), sha256=hashlib.sha256(data).hexdigest()), solid_index=0)
    q = request(mode="reproduce", source=ref)
    assert review(svc, *save(tmp_path, q))["holds"]
    result = review(svc, *save(tmp_path, q | dict(mode="redesign")))
    assert "min_wall" in result["source_problems"] and result["target"]["inner_mm"] == 17.11
    args = save(tmp_path, q | dict(fit=None))
    result = review(svc, *args)
    assert not result["fit_checked"] and result["target"]["inner_mm"] == 18
    assert _saved_part(data, result["target"])["whole_length_verified"]
    with pytest.raises(CadError, match="wrong saved"):
        _saved_part(_write_step(tube(center=(1, 0, 0))), result["target"])
    path.write_bytes(data+b" ")
    with pytest.raises(CadError, match="source digest"):
        review(svc, *args)


def test_saved_print_requires_correct_associations_and_signature():
    part = Path("Sleeve.SLDPRT")
    expected = dict(step0_dia=32., bore0_dia=17., overall_z=4.)
    native = dict(references=[str(part)], dangling=0, section=True,
                  dimensions=[dict(associative=True, ref=k, value_mm=v) for k, v in expected.items()])
    inspection = dict(page_count=1, design_signature=dict(status="verified"))
    assert _saved_print(native, inspection, part, expected) == expected
    with pytest.raises(CadError):
        _saved_print(native, {}, part, expected)
    native["dimensions"][1]["associative"] = False
    with pytest.raises(CadError):
        _saved_print(native, inspection, part, expected)
