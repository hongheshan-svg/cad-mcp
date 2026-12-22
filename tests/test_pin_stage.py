from types import SimpleNamespace as NS

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway import pin_stage
from cadmcp.pin_stage import StageStudy, evaluate, move_time, rank


def study():
    axis = dict(basis="limits", carriage_kg=.1, fixed_kg=.3, drag_n=1., cable_n=.5, thrust_minus_n=10.,
                thrust_plus_n=24., static_hold_n=20., rated_mass_kg=1.5, rated_speed_mm_s=5.,
                settle_s=.01, loaded_residual_mm=.001, tracking_mm=.001)
    option = dict(basis="load", evidence="documented", y=axis, z=axis, gripper_kg=.3, moving_extras_kg=.1,
                  patch_spacing_mm=4., min_load_share=.4, power_loss_basis="test", risk=1, drive_cost_minor=110,
                  guide_cost_minor=30, integration_cost_minor=60, manufacturing=2, installation=2)
    variant = dict(basis="trial", pin_number="T-1", finger_number="T-2", tip_offset_mm=.2, travel_mm=.25,
                   options=dict(big=option, cheap=dict(option, risk=2, drive_cost_minor=1)))
    return StageStudy(reference=dict(file="test", sha256="0"*64), currency="test", cost_basis="whole",
                      duty=dict(basis="case", gravity_m_s2=10., acceleration_m_s2=.2, dwell_s=.1, load_factor=1.5,
                                inner="z"), variants=dict(a=variant))


def fixture():
    limits = {name: dict(required_mm=.2) for name in ("y_minus", "y_plus", "z_minus", "z_plus")}
    stop = NS(**{name: NS(spring_travel_mm=None) for name in limits}, tracking_error_mm=.002)
    spec = NS(pin_lead=NS(stop=stop), pin_entry=NS(centering=NS(residual_mm=.002)),
              tools=[NS(name="j", jaw_width_mm=6.)], grip_case=NS(friction_min=.2),
              finger_search=NS(tool="j", size_tolerance_mm=.01, transport=NS(center_error_mm=.01)))
    row = dict(row=0, drive="d", issues=[], routes=[dict(index=0, issues=[])], limits=limits, travel_required_mm=.2)
    transition = dict(screened=True, selected=[0, "d", 0], results=[row])
    report = dict(transition=transition, drive=dict(rows={"0": dict(requirements=dict(mass_per_finger_kg=.04))}),
                  rows=[dict(loads=dict(axial_per_contact_bound_n=.6, normal_min_n=3.5))],
                  loading=dict(pin_mass_bound_kg=.02, mismatch_mm=.02, offset_bound_mm=10.))
    return spec, report


def test_triangle_and_trapezoid():
    assert move_time(.05, 5., .2) == pytest.approx(2*(.05/200)**.5)
    assert move_time(.125, 5., .2) == pytest.approx(.05)
    assert move_time(.2, 5., .2) == pytest.approx(.065)


def test_nesting_gravity_and_power_loss_without_assisting_friction():
    s = study()
    o = s.variants["a"].options["big"]
    r = evaluate(o, s.duty, *fixture())
    assert r["screened"] and r["total_cost_minor"] == 200
    y, z = r["axes"]["y"], r["axes"]["z"]
    assert z["moving_kg"] == pytest.approx(.6)
    assert y["moving_kg"] == pytest.approx(1.)
    assert z["forces"]["plus"]["required_n"] == pytest.approx((6.+.12+1.+.5)*1.5)
    assert z["forces"]["minus"]["required_n"] == pytest.approx((.12+1.+.5)*1.5)
    assert z["holding_required_n"] == pytest.approx((6.+.5)*1.5)
    s.duty.inner = "y"
    assert evaluate(o, s.duty, *fixture())["axes"]["z"]["moving_kg"] == pytest.approx(1.)


@pytest.mark.parametrize("attr,limit,issue", [("static_hold_n", 3., "z_power_loss_hold"),
                                             ("rated_mass_kg", .2, "z_payload"),
                                             ("thrust_plus_n", 8., "z_plus_thrust"),
                                             ("thrust_minus_n", 2., "z_minus_thrust"),
                                             ("loaded_residual_mm", .002, "loaded_residual"),
                                             ("tracking_mm", .002, "tracking"),
                                             ("settle_s", .05, "dwell_time")])
def test_weak_stage_cannot_win(attr, limit, issue):
    s = study()
    o = s.variants["a"].options["cheap"]
    setattr(o.z, attr, limit)
    r = evaluate(o, s.duty, *fixture())
    assert not r["screened"] and issue in r["issues"]


def test_unknown_hold_not_zero_and_weak_grip_fails():
    s = study()
    o = s.variants["a"].options["big"]
    o.y.static_hold_n = None
    o.power_loss_basis = None
    o.min_load_share = .001
    spec, rep = fixture()
    spec.pin_lead.stop.z_plus.spring_travel_mm = .27
    r = evaluate(o, s.duty, spec, rep)
    assert not r["screened"] and r["issues"] == ["combined_slip"]
    assert set(r["missing"]) == {"power_loss_basis", "y_power_loss_hold", "z_spring_pair"}
    rep["transition"]["results"][0]["routes"][0]["issues"] = ["obstacle"]
    with pytest.raises(ValueError):
        evaluate(o, s.duty, spec, rep)


def test_coupling_rotation_and_mounting_offset():
    s = study()
    o = s.variants["a"].options["big"]
    o = type(o).model_validate(dict(o.model_dump(), coupling=dict(mounting_error_mm=.03,
        head=dict(basis="trial", stem_max_mm=9.6, bore_min_mm=10.1, head_od_max_mm=15., flats_max_mm=13.,
                  pocket_min_mm=14., corner_r_max_mm=1.5, rotation_deg=2.))))
    assert evaluate(o, s.duty, *fixture())["screened"]
    o.coupling.head.rotation_deg = 8.
    assert "coupling_clearance" in evaluate(o, s.duty, *fixture())["issues"]
    o.coupling.head.rotation_deg = 0.
    o.coupling.mounting_error_mm = .05
    assert not evaluate(o, s.duty, *fixture())["screened"]


def test_four_priorities_no_unpriced_fallback():
    s = study()
    a, b = s.variants["a"].options.values()

    def ranking():
        return rank(s, {k: evaluate(o, s.duty, *fixture()) for k, o in s.variants["a"].options.items()})

    assert ranking()["preferred"] == ["big"]
    b.risk = a.risk
    assert ranking()["preferred"] == ["cheap"]
    b.integration_cost_minor = None
    assert not ranking()["preferred"]
    b.integration_cost_minor = 60
    b.drive_cost_minor = a.drive_cost_minor
    b.manufacturing, b.installation = 3, 1
    assert ranking()["preferred"] == ["big"]
    b.manufacturing = 2
    assert ranking()["preferred"] == ["cheap"]
    a.evidence = "assumed"
    assert ranking()["hypothetical_order"] == ["cheap"] and not ranking()["preferred"]


def test_gateway_shares_geometry_and_detects_change(svc, monkeypatch):
    root = svc.policy.workspace_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    source = pin_stage._put(root/"study.json", study().model_dump(mode="json"))
    counts = []
    spec, report = fixture()
    spec.model_dump = lambda **kw: {"case": 1}
    monkeypatch.setattr(pin_stage, "_request", lambda *a: (spec, None))
    monkeypatch.setattr(pin_stage, "derive", lambda *a: spec)

    def plan(service, file, digest):
        counts.append(file)
        return dict(**pin_stage._put(root/"report.json", dict(request={"case": 1}, source_sha256=digest,
                                                            finger=report)), issues=["assembly"], dwell_screened=True)

    monkeypatch.setattr(pin_stage, "plan", plan)
    r = pin_stage.compare(svc, source["file"], source["sha256"])
    assert len(counts) == 1 and len(r["screened"]) == 2
    assert r["assembly_issues"] == ["assembly"] and not r["purchase_authorized"]
    read = lambda: pin_stage.detail(svc, r["file"], r["sha256"], "cheap")
    assert read()["trial_request"]["file"] == counts[0]
    (root/"report.json").write_bytes(b"{}")
    with pytest.raises(CadError):
        read()
    with pytest.raises(CadError):
        pin_stage.compare(svc, source["file"], "1"*64)
