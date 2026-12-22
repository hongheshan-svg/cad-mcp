import base64
import hashlib

import pytest
from pydantic import ValidationError

from cadmcp.pickup_plate import PickupPlate
from cadmcp.pickup_search import PickupSearch
from test_station_input import product_inputs  # noqa: F401


def grid():
    return dict(basis="trial", pitch_mm=dict(start=18, stop=20, step=1),
                shift_x_mm=dict(start=-1, stop=1, step=1))


@pytest.fixture
def study(product_inputs):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    _, write, _, plan, request = product_inputs
    a = request["variants"][0]
    b = dict(a, **write("short", BRepPrimAPI_MakeBox(39, 18, 4).Solid()), name="short")
    request.update(variants=[a, b], operation_anchor="1/9/1", count_anchor="1/9/2")
    payloads = {v["name"]: dict(sha256=v["sha256"], basis="test", mass_upper_kg=.01,
                                center_mm="uniform_step_centroid", center_error_mm=[.1, .1, .1])
                for v in (a, b)}
    duty = dict(basis="test", evidence="trial", payloads=payloads, accel_abs_mm_s2=[2000, 1000, 4000],
                factor=2, vacuum_min_kpa=45)
    opt = dict(name="A", basis="test", max_lip_mm=6, stem_min_mm=7.98, stem_max_mm=8,
               bore_mm=8.5, bore_deviation_mm=.05, tool_radius_mm=8)
    t = dict(basis="test", part_no="T", material="AL6061", center_xy_mm=[20, 9],
             length_mm=78, width_mm=34, thickness_mm=8, mount_pitch_mm=60, mount_bore_mm=4.5,
             mount_radius_mm=5, min_web_mm=2, min_radial_fit_mm=.1, position_error_mm=.2,
             edge_reserve_mm=.25, backing_depth_mm=1, duty=duty, options=[opt],
             search=grid(), key=dict(xy_mm=[23, 11.5], pin_max_mm=4, bore_mm=4.6,
                                     deviation_mm=.05, error_mm=.12))
    opt["capacity"] = dict(basis="test", evidence="trial", vacuum_required_kpa=40,
                           normal_N=1, lateral_N=1, roll_Nmm=5, residual_risk=1,
                           manufacturing=1, installation=1, total_cost_minor=10)
    request["pickup_plate"] = t
    return plan, t, t["search"]


def test_grids():
    s = grid()
    s["shift_x_mm"] = dict(start=-.2, stop=.1, step=.1)
    assert PickupSearch(**s).shift_x_mm.values() == [-.2, -.1, 0., .1]
    for stop, step in [(18.3, .2), (17, 1), (84, 1), (20, 0)]:
        with pytest.raises(ValidationError):
            PickupSearch(**dict(s, pitch_mm=dict(start=18, stop=stop, step=step)))


def test_trial_roundtrip_and_wrong_sign(study, tmp_path):
    plan, _, s = study
    s.update(export_step=True, shift_x_mm=dict(start=-1, stop=-1, step=1))
    r = plan()
    a = r["pickup"]
    assert len(r["jobs"]) == 1 and not r["production_release"]
    assert a["search"]["evaluated"] == 3
    assert a["selected"]["shift_x_mm"] == -1
    p = a["trial"]
    assert p["independent_layout"]["matched"] and p["inverse_same_solid"]
    assert p["hole_count"] == 5 and not p["native_verified"]
    file = tmp_path / "trial.step"
    raw = base64.b64decode(p["step_base64"])
    assert hashlib.sha256(raw).hexdigest() == p["sha256"]
    file.write_bytes(raw)
    built = dict(file=str(file), sha256=p["sha256"])
    assert plan(built_pickup_plate=built)["pickup"]["export_check"]["matched"]
    s["shift_x_mm"].update(start=1, stop=1)
    changed = plan(built_pickup_plate=built)
    assert not changed["jobs"] and not changed["pickup"]["export_check"]["matched"]
    assert changed["pickup"]["trial"]["volume_mm3"] == pytest.approx(p["volume_mm3"])


def stock(h, risk=1, cost=10):
    return dict(thickness_mm=h, basis="trial",
                ratings={"A": dict(residual_risk=risk, total_cost_minor=cost,
                                   manufacturing=2, installation=1)})


def test_scope_and_risk(study):
    plan, t, s = study
    s["stocks"] = [stock(8, 2, 1), stock(10)]
    r = plan()
    assert r["jobs"][0]["part"]["parameters"]["Thick"] == 10
    assert "step_base64" not in r["pickup"]["trial"]
    assert r["pickup"]["search"]["evaluated"] == 18
    s["stocks"][0] = stock(8, 1, 1)
    assert plan()["pickup"]["selected"]["stock"] == 0
    for cost in (10, None):
        s["stocks"][0] = stock(8, 1, cost)
        assert not plan()["jobs"]
    for stocks in [[stock(10)], [stock(8, 0)], [stock(8), stock(8)], [dict(stock(8), ratings={"B": stock(8)["ratings"]["A"]})]]:
        s["stocks"] = stocks
        with pytest.raises(ValidationError):
            PickupPlate(**t)


def test_infeasible_original_stock_cannot_borrow_thicker_reference(study):
    from test_opposed_ports import ends

    plan, t, s = study
    cap = dict(t["options"][0]["capacity"], maker="Test", part_number="F", report_sha256="1"*64)
    t["options"] = [dict(name="A", ports=ends(), nominal_lip_mm=6, max_lip_mm=6.8,
                         theoretical_normal_N=1.4, reference_vacuum_kpa=60,
                         reference_surface="test", capacity=cap)]
    s["stocks"] = [stock(8), stock(12)]
    t["patterns"] = [dict(pitch_mm=20, shift_x_mm=0)]
    t["duty"]["preserve"] = dict(option="A", pattern=0)
    r = plan()
    assert not r["jobs"]
    assert r["pickup"]["preservation"]["status"] == "reference_geometry_unavailable"
    t["duty"].pop("preserve")
    free = plan()
    assert free["pickup"]["selected"]["thickness_mm"] == 12
    assert not free["pickup"]["trial"]["thread_verified"]


def test_seed_required_for_preservation(study):
    plan, t, s = study
    t["duty"]["preserve"] = dict(option="A", pattern=0)
    with pytest.raises(ValidationError):
        PickupPlate(**t)
    t["patterns"] = [dict(pitch_mm=20, shift_x_mm=0)]
    s["stocks"] = [stock(8), stock(10, 2)]
    a = plan()["pickup"]
    assert a["preservation"]["status"] == "compared"
    assert a["search"]["patterns"][0]["pitch_mm"] == 20
    assert a["search"]["evaluated"] == 18
    t.pop("search")
    t.pop("patterns")
    with pytest.raises(ValidationError):
        PickupPlate(**t)


@pytest.mark.parametrize("field,value,reason", [
    ("min_surface_margin_mm", 10, "surface_reserve"),
    ("min_installation_margin_mm", 10, "installation_reserve"),
    ("max_combined_use", .01, "combined_reserve"),
])
def test_reserves(study, field, value, reason):
    plan, _, s = study
    s[field] = value
    r = plan()
    assert not r["jobs"] and reason in r["pickup"]["search"]["issues"]


def test_no_orientation_or_rating(study):
    plan, t, s = study
    s["shift_x_mm"].update(stop=-1)
    t.pop("key")
    r = plan()
    assert not r["jobs"] and "missing_orientation_key" in r["pickup"]["search"]["issues"]
    s["shift_x_mm"].update(stop=0)
    t["options"][0].pop("capacity")
    assert not plan()["jobs"]
