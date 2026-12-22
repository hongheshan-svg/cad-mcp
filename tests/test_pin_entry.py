"""Three separated bores constrain one axis throughout a handoff."""
import hashlib
import math
from types import SimpleNamespace

import pytest

from cadmcp.pin_drive import check_drive
from cadmcp.pin_entry import Centering, PinEntry, best_axis, corridor, projected_radius
from test_pin_drive import drive, evaluate, scene, setup, study


def prepare(mode="controlled", high=6.97):
    spec = setup(upper=high)
    spec.source = SimpleNamespace(axle_bore_mm=10)
    spec.fits.eye_mm = (9.996, 10.021)
    spec.pin_drive = study(A=drive(force=drive()["force"] | dict(high_N=high-.01)))
    control = dict(mode=mode, range_mm=.06 if mode != "locked" else 0)
    if mode == "controlled":
        control["residual_mm"] = .0015
    spec.pin_entry = PinEntry(basis="trial only", length_upper_mm=45.12, handoff_drift_mm=.0008,
                              travel_tilt_deg=.008, centering=control,
                              negative_ear=dict(offset_yz_mm=(0, 0), radial_error_mm=.0016),
                              positive_ear=dict(offset_yz_mm=(0, .0012), radial_error_mm=.0016),
                              eye=dict(offset_yz_mm=(.0012, .0026), radial_error_mm=.0025))
    return spec


def run(spec):
    req = evaluate(spec)
    tool = spec.tools[0]
    check = check_drive(spec.pin_drive.candidates["A"], spec.pin_drive, spec.finger_search, tool, req, spec.fits)
    assert not check["issues"] and not check["missing"]
    return corridor(spec, req, tool, check)


def test_disks_need_joint_intersection_even_when_every_pair_overlaps():
    # Circumradius > 1 while half the edge is less than 1.
    a = .95
    triangle = [((-a, 0), 1), ((a, 0), 1), ((0, math.sqrt(3)*a), 1)]
    p, gap = best_axis(triangle, 3)
    assert p == pytest.approx((0, a/math.sqrt(3)), abs=1e-8)
    assert gap == pytest.approx(1-2*a/math.sqrt(3)) and gap < 0


def test_positioning_limit_and_nested_disks():
    disks = [((2, 0), 1), ((2, 0), 3), ((1.5, 0), 1.5)]
    p, gap = best_axis(disks, 1.25)
    assert math.hypot(*p) <= 1.25+1e-12
    assert gap == pytest.approx(.25)
    assert best_axis(disks, 0) == ((0., 0.), -1.)


def test_radial_projection_matches_rotated_finite_cylinder():
    for tilt in (0., .01, 20., 85.):
        r, length = 4., 29.
        angle = math.radians(tilt)
        result = projected_radius(r, length, tilt)
        outer = max(math.hypot(length*math.sin(angle)+r*math.cos(angle)*math.cos(i*math.pi/5000),
                               r*math.sin(i*math.pi/5000)) for i in range(5001))
        assert result == pytest.approx(outer, abs=1e-6)


@pytest.mark.parametrize("fields", [
    dict(mode="controlled", range_mm=1), dict(mode="passive", range_mm=1, residual_mm=0),
    dict(mode="locked", range_mm=.02), dict(mode="passive", range_mm=0),
    dict(mode="controlled", range_mm=.1, residual_mm=-.1)])
def test_no_unearned_centering(fields):
    with pytest.raises(ValueError):
        Centering(**fields)


def test_no_three_bore_claim_without_eye_limits():
    spec = prepare()
    spec.fits.eye_mm = None
    assert run(spec)["issues"] == ["eye_limits_missing"]


def test_passive_slack_uses_adverse_limit_and_handoff_drift_matters():
    locked, free = (run(prepare(mode)) for mode in ("locked", "passive"))
    assert "no_common_axis" in locked["issues"]
    assert free["common_reserve_mm"] == pytest.approx(locked["common_reserve_mm"]-.06)
    assert "correction_outside_tool_sweep" in run(prepare(high=7.15))["issues"]
    spec = prepare()
    good = run(spec)
    assert good["screened"] and good["target_yz_mm"] != (0, 0)
    assert good["tool_reserve_mm"] == pytest.approx(good["common_reserve_mm"], abs=1e-8)
    spec.pin_entry.handoff_drift_mm = .009
    failed = run(spec)
    assert not failed["screened"] and failed["bores"][1]["push_reserve_mm"] < 0
    spec.pin_entry.centering.range_mm = .001
    assert "correction_travel" in run(spec)["issues"]


def test_eye_outside_travel_or_deficient_register_prevents_export(scene):
    from cadmcp.learn.finger_search import select
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_shape
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.clevis_design import insertion

    models, access = scene
    files = {}
    with pytest.raises(ValueError, match="missing registered"):
        select(prepare(), models, access, files.__setitem__)
    point, axis = (0, 0, 31), (1, 0, 0)
    eye = _solid(_cut_shape(_cylinder(point, axis, 6, -7.5, 7.5), _cylinder(point, axis, 5, -8.5, 8.5)))
    models = dict(models, link_rod=eye)
    access = insertion(models, (0, 31), 18.5, 10, 10)
    # Break the far wall without moving the original cylindrical surface.
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.finger_search import _entry_geometry

    open_eye = _solid(_cut_shape(eye, _box(-8.5, 8.5, -1, 1, 31, 38)))
    with pytest.raises(ValueError, match="interrupted"):
        _entry_geometry(prepare(), dict(models, link_rod=open_eye), access)
    spec = prepare()
    spec.pin_entry.length_upper_mm = 44
    with pytest.raises(ValueError, match="registered pin"):
        select(spec, models, access, files.__setitem__)
    blocked = select(prepare("passive"), models, access, files.__setitem__)
    assert not files and blocked["issues"] == ["no_screened_pin_entry"]
    report = select(prepare(), models, access, files.__setitem__)
    gauge = report["entry"]["gauge"]
    case = report["entry"]["rows"]["0"]["A"]
    assert gauge["readback"] and gauge["sha256"] == hashlib.sha256(files["entry-gauge.step"]).hexdigest()
    assert gauge["gaps_mm"]["eye"] == pytest.approx(case["common_reserve_mm"], abs=1e-7)
    assert not report["entry"]["installation_verified"] and not report["production_release"]
