import math

import pytest

from cadmcp.indexed_preload import IndexedCase, resolve_case
from cadmcp.indexed_samples import IndexedSamples, check_samples
from test_indexed_samples import catalog, request, samples


def state(station, arm=(26.25, -18., -9.), force=(20., 0., 0.), frame="device"):
    return dict(name="port", station=station, factor=1.5, couple_Nmm=[0., 0., 0.],
                forces=[dict(frame=frame, at_mm=list(arm), force_N=list(force))])


def process(**changes):
    p = dict(name="mid", basis="hypothetical", option="plate40", washer="A", nut="H", locking="unknown",
             installed_min_N=180., installed_max_N=260., friction_min=.2, loss_max_N=30., gain_max_N=10.,
             required_overlap_mm=2.4, screw_allowable_N=700., thread_allowable_N=600., seat_allowable_N=650.,
             plate_end_MPa=60., device_end_MPa=60., washer_plate_MPa=40., device_plate_MPa=80.)
    return dict(p, **changes)


def run(*, cases=None, processes=None, **changes):
    loading = dict(basis="test", evidence="trial", adhesive_allowed=None, residual_min_N=20.,
                   cases=cases or [state("A"), state("B")], processes=processes or [process()])
    q = IndexedSamples.model_validate(dict(request().model_dump(), variants=catalog(), loading=dict(loading, **changes)))
    return check_samples(q, *samples())["loading"]


def test_moment_shear_and_conditional_limits():
    r = run()
    one, two = r["cases"][0]["sites"]
    assert one["opening_N"] == two["closing_N"] == 10.
    assert one["shear_y_N"] == (-20., -20.)
    assert two["shear_y_N"] == (20., 20.)
    p = r["processes"]["mid"]
    assert p["window_N"][0] == pytest.approx(30+10+math.hypot(15., 20.)/.2)
    assert p["lower_slots"] == [1] and p["reserve_N"] > 0
    assert p["issues"] == ["retention_unverified"]
    assert p["sites"][0]["cases"][0]["friction_required"] == pytest.approx(math.hypot(15., 20.)/140.)
    assert r["status"] == "hold" and not any(r[k] for k in ("production_release", "purchase_authorized", "motion_authorized"))


def test_station_fixed_load_has_hidden_row_moment_off_center():
    c = state("B", frame="station")
    r = run(cases=[state("A"), c])
    assert r["cases"][1]["row_moment_Nmm"] == pytest.approx(
        [s*1.5*20*9*math.sin(math.radians(6)) for s in (-1, 1)])
    assert "unresolved_row_moment" in r["processes"]["mid"]["issues"]
    assert r["processes"]["mid"]["window_N"] is None and not r["processes"]["mid"]["sites"]


def test_station_force_internal_extrema_bound_all_angles():
    item = state("A", (4., 0., -6.), (10., .3, -5.), "station")
    item["couple_Nmm"] = [1., 2., 3.]
    result = resolve_case(IndexedCase(**item), 20., 7.)
    assert result["sites"][1]["shear_x_N"][1] == pytest.approx(.75*math.hypot(10., .3))
    for i in range(-700, 701):
        theta = math.radians(i/100)
        x, y = 10*math.cos(theta)+.3*math.sin(theta), .3*math.cos(theta)-10*math.sin(theta)
        for sign, site in zip((-1, 1), result["sites"]):
            opening = 1.5*(2.5+sign*(22.-6*x)/20)
            shear = 1.5*math.hypot(x/2, y/2+sign*(3.+4*y)/20)
            assert site["signed_opening_N"][0]-1e-8 <= opening <= site["signed_opening_N"][1]+1e-8
            assert shear <= site["transverse_N"]+1e-8


def test_compression_limits_contact_without_improving_slip():
    cases = [state(s, (0., 0., 0.), (0., 0., 120.)) for s in ("A", "B")]
    p = run(cases=cases, processes=[process(installed_max_N=550., device_plate_MPa=45.)])["processes"]["mid"]
    site = p["sites"][0]
    assert site["cases"][0]["remaining_N"] == 150.
    assert site["cases"][0]["failures"] == ["device_plate"]
    assert site["allowed_max_N"] == pytest.approx(site["bearing_limits_N"]["device_plate"]-100.)
    assert "process_limits" in p["issues"]


def test_geometry_and_retention_do_not_transfer():
    rows = run(processes=[process(name="original", nut="STEP", washer="STEP"),
                          process(name="glue", locking="adhesive"),
                          process(name="added", locking="extra_washer"),
                          process(name="short", required_overlap_mm=4.1),
                          process(name="failed", retention_status="failed", locking="unchanged_stack"),
                          process(name="no", washer_plate_MPa=.1)], adhesive_allowed=False)["processes"]
    assert "geometry" in rows["original"]["issues"]
    assert "adhesive_prohibited" in rows["glue"]["issues"]
    assert "rebuild_stack" in rows["added"]["issues"]
    assert "thread_rating_not_applicable" in rows["short"]["issues"]
    assert "retention_failed" in rows["failed"]["issues"]
    assert "no_common_window" in rows["no"]["issues"]
    assert all(rows[k]["window_N"] is None for k in ("original", "added", "short", "no"))


def test_process_and_station_identity():
    with pytest.raises(ValueError, match="stations"):
        run(cases=[state("A")])
    with pytest.raises(ValueError, match="duplicate station"):
        run(cases=[state("A"), state("A")])
    with pytest.raises(ValueError, match="unknown washer"):
        run(processes=[process(washer="unknown")])
    with pytest.raises(ValueError, match="measured screw"):
        run(processes=[process(option="valve35")])
