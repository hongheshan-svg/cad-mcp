"""Separate minimum grip from maximum deflection and check travel before ranking."""
import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from cadmcp.clevis_design import GripCase, PinTool
from cadmcp.errors import CadError
from cadmcp.finger_search import FingerSearch, bending, compare, limits


def request(**edits):
    return FingerSearch(**(dict(basis="trial", tool="finger", number="TEST-02", material="Q235A",
                                 material_density_kg_m3=7850,
                                 stocks=[dict(root_mm=r) for r in (5.5, 7, 8.5)], transitions_mm=[75, 95, 96, 97],
                                 mount_mm=22, bore_mm=3.4, pitch_mm=12, size_tolerance_mm=.04,
                                 station_tolerance_mm=.25, hole_wall_loss_mm=.02,
                                 normal_per_jaw_n=(2.9, 5.0), shoulder_factor=1.5) | edits))


def jaw(**edits):
    return PinTool(**(dict(name="finger", jaw_width_mm=7.5, jaw_thickness_mm=3.2, tail_setback_mm=4.6,
                          open_per_side_mm=1.2, blade_thickness_mm=7, pad_radius_mm=3,
                          backoff_mm=1.5, reach_mm=120, margin_mm=.4, far_engagement_mm=2) | edits))


def load(**edits):
    return GripCase(**(dict(basis="test", modulus_mpa=206000, bending_limit_mpa=90, friction_min=.22,
                            axial_demand_n=1.2, deflection_limit_mm=.4) | edits))


def test_integrate_two_regions_against_numeric_virtual_work():
    v = bending(request(), jaw(), load(), 7, 96)
    z = x = 0.
    for i in range(12000):
        distance = (i+.5)/100
        h = 3.16 if distance < 96.25 else 6.96
        z += 5*distance**2/(206000*(7.46*h**3/12))/100
        x += .6*distance**2/(206000*(h*7.46**3/12))/100
    assert v["contact_mm"] == pytest.approx((z*z+x*x)**.5)
    assert v["tip_mm"] == pytest.approx(0.418295, abs=1e-6)
    assert v["friction_bound_n"] == pytest.approx(1.276)
    assert v["tip_reserve_mm"] < 0
    assert v["issues"] == ["deflection_limit"] and not v["strength_verified"]


def test_opposite_force_extremes_and_stress():
    assert "insufficient_friction" in bending(
        request(normal_per_jaw_n=(2.7, 5.0)), jaw(), load(), 8, 95)["issues"]
    assert "deflection_limit" in bending(
        request(normal_per_jaw_n=(2.9, 5.2)), jaw(), load(), 8, 95)["issues"]
    assert "bending_limit" in bending(request(shoulder_factor=4), jaw(), load(), 8, 95)["issues"]


def test_costs_never_override_screen_and_unquoted_stock_is_labelled():
    paths = [dict(root_mm=r, transition_above_mm=94) for r in (5.5, 7, 8.5)]
    # At 5 N the lighter stock no longer passes even without gravity.
    strict = compare(request(), jaw(), load(), paths)
    assert [(strict["rows"][i]["root_mm"], strict["rows"][i]["transition_mm"])
            for i in strict["eligible"]] == [(8.5, 95)]
    report = compare(request(normal_per_jaw_n=(2.9, 4.85)), jaw(), load(), paths)
    assert report["comparison"] == "stock_volume_only"
    r = report["rows"][report["eligible"][0]]
    assert (r["root_mm"], r["transition_mm"]) == (7, 95)
    assert len(report["eligible"]) == 3
    priced = request(normal_per_jaw_n=(2.9, 4.85), stocks=[dict(root_mm=r, pair_cost=c) for r, c in ((5.5, 1), (7, 30), (8.5, 25))],
                     cost_basis="firm all-in, same quantity")
    report = compare(priced, jaw(), load(), paths)
    assert report["rows"][report["eligible"][0]]["root_mm"] == 8.5
    assert not report["purchase_authorized"]
    assert not compare(request(hole_wall_loss_mm=.15), jaw(), load(), paths)["eligible"]
    assert not compare(request(), jaw(), load(), [])["eligible"]


@pytest.mark.parametrize("fields", [
    dict(cost_basis="missing"), dict(stocks=[dict(root_mm=7, pair_cost=1)]),
    dict(transitions_mm=[12, 12]), dict(normal_per_jaw_n=(4, 3)), dict(shoulder_factor=.8),
    dict(stocks=[dict(root_mm=7)]*2), dict(transitions_mm=[120]), dict(size_tolerance_mm=2)])
def test_invalid_grid(fields):
    with pytest.raises(ValueError):
        limits(request(**fields), jaw())


@pytest.fixture(scope="module")
def scene():
    pytest.importorskip("OCP")
    from cadmcp.learn.clevis_body import make_clevis
    from cadmcp.learn.clevis_design import insertion
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_shape

    def cyl(d, start, end):
        return _cylinder((0, 0, 31), (1, 0, 0), d/2, start, end)

    from cadmcp.learn.channel_export import _solid
    pin = cyl(10, -22.5, 22.5)
    for a, b in ((18.5, 19.6), (-19.6, -18.5)):
        pin = _solid(_cut_shape(pin, _cut_shape(cyl(12, a, b), cyl(9.6, a-1, b+1))))
    anchor = make_clevis(length_mm=96, width_mm=34, base_mm=20, corner_mm=5, web_mm=10,
                         ear_width_mm=28, ear_thickness_mm=11, gap_mm=15, height_mm=42,
                         tip_chamfer_mm=4, axle_z_mm=31, axle_bore_mm=10, pitch_mm=68,
                         clearance_bore_mm=11, head_bore_mm=18, recess_mm=11)
    models = dict(anchor=anchor, axle=pin, left=_box(-92, -66, -40, 40, 0, 62),
                  right=_box(66, 92, -40, 40, 0, 62), rear=_box(-50, 50, -64, -58, 0, 58),
                  frame=_box(-52, 52, 41, 94.3, 41.2, 55.2))
    return models, insertion(models, (0, 31), 18.5, 10, 10)


@pytest.fixture(scope="module")
def trial(scene):
    from cadmcp.learn.finger_search import select

    spec = SimpleNamespace(tools=[jaw()], grip_case=load(), finger_search=request())
    files = {}
    report = select(spec, *scene, files.__setitem__)
    return report, files


def test_inverse_collision_threshold_and_saved_pair(trial):
    report, files = trial
    assert len(report["eligible"]) == 1
    assert report["illustrated"]["limiting"]["member"] == "frame"
    assert report["illustrated"]["transition_above_mm"] == pytest.approx(94.95002)
    assert report["proof"]["sha256"] == sha256(files["finger.step"]).hexdigest()
    assert report["handoff"]["sha256"] == sha256(files["finger-handoff.step"]).hexdigest()
    assert set(report["handoff"]["frames"]) == {"upper", "lower"}
    assert report["native"]["difference"]["same_solid"] and not report["production_release"]


def test_no_files_or_trial_when_all_options_fail(scene):
    from cadmcp.learn.finger_search import select
    from cadmcp.gateway.finger_trial import queue_for

    spec = SimpleNamespace(tools=[jaw()], grip_case=load(), finger_search=request(transitions_mm=[75]))
    files = {}
    report = select(spec, *scene, files.__setitem__)
    assert not files and not report["eligible"] and queue_for(dict(finger=report), "a"*64) is None


def test_digest_binding_and_wrong_pitch_at_identical_mass(trial, tmp_path):
    from cadmcp.gateway import finger_trial
    from cadmcp.learn.jaw_finger import export_finger

    report, files = trial
    queue = finger_trial.queue_for(dict(finger=report, issues=["hold"]), "a"*64)
    restored = json.loads(json.dumps(queue, sort_keys=True))
    checked = finger_trial._validate(restored, "test", True)
    assert checked.steps[0].expect.volume_mm3 == pytest.approx(report["proof"]["volume_mm3"])
    restored["steps"][1]["expect"]["pdf_pages"] = 2
    with pytest.raises(CadError, match="queue"):
        finger_trial._validate(restored, "test", True)
    file = tmp_path/"JawFinger.SLDPRT"
    file.write_bytes(b"native")
    bounds = [v for pair in zip(*report["proof"]["bounds_mm"]) for v in pair]
    result = dict(file=file, measured=dict(saved_part_sha256=sha256(b"native").hexdigest(),
                                             bbox_bounds_mm=bounds))
    picked = files["finger.step"]

    def export(path, fmt, out):
        out.write_bytes(picked)
        return out

    adapter = SimpleNamespace(export=export)
    assert finger_trial._part(adapter, checked.steps[0].spec, result, queue)["complete_solid_verified"]
    picked, changed = export_finger(**dict(report["dimensions"], pitch_mm=11))
    assert changed["volume_mm3"] == pytest.approx(report["proof"]["volume_mm3"])
    with pytest.raises(CadError):
        finger_trial._part(adapter, checked.steps[0].spec, result, queue)


def transport(**changes):
    return dict(basis="load bound", pin_density_kg_m3=7850, pin_mass_factor=1.02,
                vertical_m_s2=9.81, contact_span_min_mm=9.95, center_error_mm=.12,
                contact_mismatch_mm=.03, support_setback_mm=1.5, mount_motion_mm=.006) | changes


def test_preload_limits_against_contact_reactions_and_integrated_tip():
    from cadmcp.finger_search import pin_loading

    grid = request(transport=transport())
    beam = jaw()
    carried = pin_loading(grid, beam, 3500, 1, (-22.5, 22.5), 10)
    assert carried["offsets_mm"] == [15.15, 13.15]
    v = bending(grid, beam, load(), 8, 96, carried)
    force = 3500*7850e-9*1.02*9.81
    preload = v["preload_above_n"]
    couple = force*15.29+preload*.03
    # Normal and axial equilibrium, moment balance and incipient slip.
    weak = preload-force/2
    tangent = .22*weak
    assert (tangent-(1.2-tangent))*9.95/2 == pytest.approx(couple)
    assert "empty_preload_window" in v["issues"]
    assert preload > v["preload_below_n"]
    # Independent integration from the free end, including body load on the nose.
    q = 7.54*8.04*7850e-9*9.81
    dz = dx = 0.
    for i in range(12450):
        x = (i+.5)*.01-3
        h = 3.16 if x < 96.25 else 7.96
        m = (5+force/2)*max(0., x)+q*(x+3)**2/2
        dz += .01*m*(x+3)/(206000*7.46*h**3/12)
        dx += .01*(.6+(force*15.29+5*.03)/9.95)*max(0., x)*(x+3)/(206000*h*7.46**3/12)
    assert [v["dz_mm"], v["dx_mm"]] == pytest.approx([dz, dx], abs=1e-8)
    assert v["tip_reserve_mm"] == pytest.approx(.394-v["tip_mm"])
    for scale in [.99999, 1.00001]:
        limit = v["preload_below_n"]*scale
        new = request(transport=transport(), normal_per_jaw_n=(1, limit))
        test = bending(new, beam, load(), 8, 96, carried)
        assert ("deflection_limit" in test["issues"]) == (scale > 1)


@pytest.mark.parametrize("changes", [
    dict(contact_span_min_mm=10.01), dict(center_error_mm=3.72), dict(support_setback_mm=3.3),
    dict(pin_mass_factor=.99), dict(vertical_m_s2=0), dict(mount_motion_mm=-1)])
def test_reject_transport_outside_model(changes):
    from cadmcp.finger_search import pin_loading

    with pytest.raises(ValueError):
        pin_loading(request(transport=transport(**changes)), jaw(), 3500, 0, (-22.5, 22.5), 10)


def test_unstable_contact_couple_and_exhausted_mount_budget():
    from cadmcp.finger_search import pin_loading

    grid = request(transport=transport(contact_mismatch_mm=2.7, mount_motion_mm=.4))
    carried = pin_loading(grid, jaw(), 3500, 0, (-22.5, 22.5), 10)
    v = bending(grid, jaw(), load(), 6, 81, carried)
    assert v["preload_above_n"] is None and v["preload_below_n"] == 0
    assert "empty_preload_window" in v["issues"]
    with pytest.raises(ValueError):
        bending(grid, jaw(), load(), 6, 81)


def test_transport_blocks_infeasible_trial_and_rechecks_revision(scene):
    from cadmcp.learn.finger_search import select

    files = {}
    spec = SimpleNamespace(tools=[jaw()], grip_case=load(), finger_search=request(transport=transport()))
    blocked = select(spec, *scene, files.__setitem__)
    assert not files and not blocked["eligible"]
    assert blocked["loading"]["offsets_mm"] == pytest.approx([14.15, 14.15])
    assert all("empty_preload_window" in r["issues"] for r in blocked["rows"] if r["routes"])
    spec.tools = [jaw(jaw_thickness_mm=4, open_per_side_mm=.55)]
    spec.finger_search = request(transport=transport(), normal_per_jaw_n=(5.2, 5.6))
    better = select(spec, *scene, files.__setitem__)
    assert better["eligible"] and better["handoff"]["readback"]
    assert not better["production_release"] and not better["loading"]["transport_verified"]
    for i in better["eligible"]:
        v = better["rows"][i]["loads"]
        assert v["preload_above_n"] < 5.2 < 5.6 < v["preload_below_n"]
        assert v["tip_reserve_mm"] > 0 and v["friction_reserve_n"] > 0
