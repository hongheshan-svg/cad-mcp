import math

import pytest
from pydantic import ValidationError

from cadmcp.backed_loads import BackedLoads
from cadmcp.gateway import server
from test_adjuster_relief import invoke
from test_backed_fastening import _pin, request_data
from test_backed_joint import _block, _cut
from test_joint_loads import member


@pytest.fixture
def group(request_data, tmp_path):
    q = request_data
    q["axes_mm"] = [(12, 7), (-12, -7), (12, -7), (-12, 7)]
    plate, support = _block(-20, 12), _block(-8, 8)
    for x, y in q["axes_mm"]:
        plate = _cut(_cut(plate, (x, y, -21), 3.3, 14), (x, y, -21), 5.5, 5)
        support = _cut(support, (x, y, -9), 2.5, 10)
    q["clamped"]["part"] = _pin(tmp_path, "plate", plate)
    q["tapped"]["part"] = _pin(tmp_path, "support", support)
    return dict(joint=q, basis="fixture", screw_code="Sample14",
                bearing_outer_min_mm=9.8, bearing_inner_max_mm=7.,
                parts=[], carried_instances=[],
                states=[dict(case="push", design_factor=1, gravity_m_s2=[0, 0, 0],
                             forces=[dict(at_mm=[0, 0, -8], force_N=[0, 0, 400])])],
                process=dict(name="fixture", basis="simulation", installed_min_N=150, installed_max_N=200,
                             friction_min=.2, loss_max_N=10, gain_max_N=20, required_overlap_mm=4.5,
                             screw_allowable_N=800, thread_allowable_N=750, seat_allowable_N=720,
                             head_pressure_limit_MPa=20, interface_pressure_limit_MPa=10, residual_min_N=30))


def run(group):
    return invoke("cad_review_backed_joint_loads", request=group)


def test_compression_loads_interface_without_crediting_friction(group, svc):
    r = run(group)
    assert r["ok"] and r["screening"] == "trial_only" and not svc.sessions
    assert r["status"] == "hold" and "retention" in r["missing"]
    assert not any(r[key] for key in ("strength_verified", "purchase_authorized", "production_release",
                                      "assembly_authorized", "thread_verified", "native_verified"))
    assert r["distribution"]["center_mm"] == [0, 0, -8]
    area = math.pi*(9.7**2-7.1**2)/4
    rows = r["distribution"]["cases"][0]["sites"]
    for s in rows:
        assert s["axial_N"] == -100 and s["compression_bound_N"] == 100
        assert s["window"]["head_MPa"] == pytest.approx(220/area)
        assert s["window"]["interface_MPa"] == pytest.approx(320/area)
        assert s["window"]["margins_N"]["slip"] == 28
    assert r["window"]["allowed_max_N"] == pytest.approx(10*area-120)
    group["process"]["interface_pressure_limit_MPa"] = 9
    r = run(group)
    assert r["screening"] == "conflict"
    assert r["distribution"]["cases"][0]["sites"][0]["window"]["failures"] == ["interface_pressure"]


def test_off_plane_force_uses_interface_and_shared_window(group):
    group["states"].append(dict(case="side", design_factor=2, gravity_m_s2=[0, 0, 0],
                                forces=[dict(at_mm=[10, 0, -48], force_N=[0, 100, 0])]))
    r = run(group)
    assert r["screening"] == "conflict" and r["window"]["empty"]
    c = r["distribution"]["cases"][1]
    assert c["moment_Nmm"] == pytest.approx([8000, 0, 2000])
    assert c["sites"][1]["opening_bound_N"] == pytest.approx(8000/28)
    assert c["sites"][0]["compression_bound_N"] == pytest.approx(8000/28)
    assert c["sites"][2]["shear_N"] > c["sites"][1]["shear_N"]
    assert r["window"]["lower_at"] == ["side", 2]
    assert "slip" in c["sites"][2]["window"]["failures"]
    assert "interface_pressure" in c["sites"][0]["window"]["failures"]


def test_motion_bound_both_sides_and_missing_process(group):
    group["parts"] = [member()]
    group["carried_instances"] = ["Plate"]
    group["states"][0].update(rotation=dict(origin_mm=[100, 0, 0], axis=[1, 0, 0],
                                            speed_rad_s=20, acceleration_rad_s2=2))
    del group["process"]
    r = run(group)
    assert r["screening"] == "incomplete" and not r["window"]
    c, = r["distribution"]["cases"]
    assert c["spin_bound_Nmm"] > 0
    assert all(s["opening_bound_N"] > 0 and s["compression_bound_N"] > 100 for s in c["sites"])


def test_geometry_and_installed_ratings_are_independent(group):
    group["process"].update(required_overlap_mm=4.8, retention_status="failed")
    r = run(group)
    assert r["screening"] == "conflict" and not r["window"]["empty"]
    assert set(r["distribution"]["cases"][0]["sites"][0]["window"]["failures"]) == {
        "thread_rating_not_applicable", "retention_failed"}
    group["joint"]["required_overlap_mm"] = 4.8
    r = run(group)
    assert r["screening"] == "geometry_blocked" and not r["window"] and not r["distribution"]


def test_reject_stale_sources_synthetic_area_and_zero_wrench(group):
    group["bearing_inner_max_mm"] = 5
    assert "error" in run(group)
    group["bearing_inner_max_mm"] = 8
    assert "bearing_width_below_minimum" in run(group)["missing"]
    group["bearing_inner_max_mm"] = 7
    group["states"][0]["forces"] = []
    assert "error" in run(group)
    group["states"][0]["couple_Nmm"] = [1, 2, 3]
    group["joint"]["tapped"]["part"]["sha256"] = "f"*64
    assert "error" in run(group)


def test_invalid_reference_and_motion_scope(group):
    for changes in (dict(carried_instances=["missing"]), dict(parts=[member()]),
                    dict(states=group["states"]*2), dict(screw_code="Other"),
                    dict(states=[dict(group["states"][0], gravity_m_s2=[0, 0, 9.8])])):
        with pytest.raises(ValidationError):
            BackedLoads.model_validate(dict(group, **changes))


def test_loads_activity(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=["backed-loads"])
    assert "cad_review_backed_joint_loads" in plan["activities"]["suggested_tools"]
    assert "cad_review_backed_joint_loads" in str(invoke("cad_get_workflow", topics=plan["topics"]))
