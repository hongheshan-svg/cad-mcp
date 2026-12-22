import base64
import hashlib
import math

import pytest
from pydantic import ValidationError

from cadmcp.gateway import server
from cadmcp.pin_bracing import PinBracing, pin_reactions, pin_sites, PinLayout
from test_adjuster_relief import invoke
from test_backed_fastening import _pin, request_data  # noqa: F401
from test_backed_joint import _cut
from test_backed_loads import group  # noqa: F401
from test_backed_pins import _box


def inputs(group, tmp):
    q = group["joint"]
    plate = _box(-45, -30, -8, 90, 60, 8)
    for x, y in q["axes_mm"]:
        plate = _cut(plate, (x, y, -9), 2.5, 10)
    q["tapped"]["part"] = _pin(tmp, "wide", plate)
    q["backing"]["part"] = _pin(tmp, "wide_back", _box(-45, -30, 0, 90, 60, 7))
    group["states"] = [dict(case="eccentric", design_factor=2, gravity_m_s2=[0, 0, 0],
                            forces=[dict(force_N=[40, 0, 0], at_mm=[0, 20, -8])])]
    return dict(template=group, basis="synthetic", diameter_mm=4., insertion_mm=6., projection_mm=4.,
                web_min_mm=1., side_margin_mm=2., gap_mm=0., stiffness_ratios=[10., 20.],
                ratings=dict(basis="simulation", transverse_limit_N=200, root_moment_limit_Nmm=800,
                             minimum_insertion_mm=6.),
                layouts=[dict(code="XY", x_arm_mm=7., y_arm_mm=12.)], export_code="XY",
                pin_part_no="P01", pin_material="45#")


def run(q):
    return invoke("cad_trial_pin_bracing", request=q)


def test_opposed_lines_are_compressive_not_four_preloaded_sides():
    layout = PinLayout(code="X", x_arm_mm=5)
    center = (1, 2, 0)
    sites = pin_sites(layout, center, 0)
    for site in sites:
        site["axis_mm"] = (11 if site["side"] == "+X" else -9, site["offset_mm"])
    dist = dict(center_mm=center, points_mm=[(1+x, 2+y, 0) for x in (-5, 5) for y in (-5, 5)])
    case = dict(force_N=(80, 0, 0), moment_Nmm=(0, 0, 0))
    r = pin_reactions(dist, case, layout, sites, 4, 2)
    assert [v["site"] for v in r] == [1, 3] and [v["demand_N"] for v in r] == [20, 20]
    case.update(force_N=(0, 0, 0), moment_Nmm=(0, 0, 600))
    r = pin_reactions(dist, case, layout, sites, 4, 2)
    assert [v["site"] for v in r] == [1, 2]
    assert [v["transmitted_N"][0] for v in r] == [20, -20]
    assert not pin_reactions(dist, case, layout, sites, 4, 0)


def test_replay_and_bound_contact_height_per_line(group, tmp_path, svc):
    q = inputs(group, tmp_path)
    r = run(q)
    assert r["ok"] and r["status"] == "hold" and not svc.sessions
    assert r["baseline"]["screening"] == "conflict" and not r["selection_review"]["preferred"]
    row, = r["layouts"]
    assert row["screening"] == "trial_only"
    assert row["geometry"]["end_gap_mm"] == 2 and row["geometry"]["inverse_same_solid"]
    case = row["samples"][0]["cases"][0]
    assert case["height_vertices"] == 16 and len(case["contacts"]) == 4
    assert case["max_force_error_N"] < 1e-8 and case["max_moment_error_Nmm"] < 1e-7
    assert sum(s["transmitted_N"][0] for s in case["contacts"]) == pytest.approx(80*20/24)
    # Four screws, but only one pin of each opposed pair can be loaded.
    group_polar = 4*(12**2+7**2)
    engaged_polar = 2*12**2 + 2*7**2
    expected = -1600*group_polar/(group_polar+10*engaged_polar)
    assert case["worst"]["residual_moment_Nmm"][2] == pytest.approx(expected)
    assert r["uses"][0]["quantity"] == 8 and len(r["jobs"]) == 1
    assert len(r["export"]["assembly"]["members"]) == 15
    assert r["export"]["pin"]["length_mm"] == 10 and r["export"]["pin"]["diameter_mm"] == 4
    for data in r["export"].values():
        assert hashlib.sha256(base64.b64decode(data["step_base64"])).hexdigest() == data["sha256"]
    assert not any(r[k] for k in ("native_verified", "strength_verified", "assembly_authorized",
                                  "modify_existing_authorized", "production_release", "purchase_authorized"))


@pytest.mark.parametrize("issue", ["gap", "rating", "depth", "weak", "obstacle", "unspecified"])
def test_uncertain_or_unsuitable_contact_cannot_export(group, tmp_path, issue):
    q = inputs(group, tmp_path)
    if issue == "gap":
        q["gap_mm"] = .05
    if issue == "rating":
        q["ratings"]["root_moment_limit_Nmm"] = 1
    if issue == "depth":
        q["ratings"]["minimum_insertion_mm"] = 7
    if issue == "weak":
        q["stiffness_ratios"].append(.1)
    if issue == "unspecified":
        q.pop("ratings")
    if issue == "obstacle":
        group["joint"]["neighbors"]["stop"] = dict(
            part=_pin(tmp_path, "stop", _box(-35, -9, -23, 5, 4, 2)), pose=group["joint"]["clamped"]["pose"])
    r = run(q)
    assert r["ok"] and not r["export"] and not r["uses"]
    row, = r["layouts"]
    if issue == "obstacle":
        assert row["screening"] == "not_verified" and "insertion" in row["reason"]
    elif issue == "unspecified":
        assert row["screening"] == "incomplete"
    else:
        assert row["screening"] == "conflict"
        if issue == "gap":
            assert not row["samples"][0]["cases"][0]["contacts"]
            assert row["reserve_N"] == pytest.approx(r["baseline"]["window"]["reserve_N"])
        if issue == "weak":
            assert row["samples"][0]["screening"] == "trial_only"
        if issue == "rating":
            assert "pin_root" in row["samples"][0]["cases"][0]["contacts"][0]["failures"]


def test_require_explicit_unique_ratings_and_layout_identifiers(group, tmp_path):
    q = inputs(group, tmp_path)
    for change in [dict(export_code="Z"), dict(pin_part_no="Tap"), dict(layouts=q["layouts"]*2),
                   dict(layouts=[dict(code="XY")]), dict(stiffness_ratios=[1., 1.]),
                   dict(stiffness_ratios=[math.inf]), dict(template=dict(group, process=None))]:
        with pytest.raises(ValidationError):
            PinBracing.model_validate(dict(q, **change))


def test_bracing_activity(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=["pin-bracing"])
    assert "cad_trial_pin_bracing" in plan["activities"]["suggested_tools"]
    assert "cad_trial_pin_bracing" in str(invoke("cad_get_workflow", topics=plan["topics"]))
