"""Independent nominal cut and STEP checks on the actual pickup drawing job."""
import hashlib
import json
import math
from types import SimpleNamespace

import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前

from cadmcp.ir import PartSpec
from cadmcp.learn import pickup_trial
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _read, _volume
from cadmcp.opposed_ports import ThreadedCup
from cadmcp.pickup_plate import _job


def _part(*, threaded=False, key=True, shift=-5.):
    option = SimpleNamespace(bore_mm=8.5, bore_deviation_mm=.05)
    if threaded:
        end = dict(maker="Trial", source="Trial", male_thread="M5", projection_mm=3.,
                   projection_error_mm=.1, lost_thread_mm=.5, min_engagement_mm=2.,
                   wrench_flats_mm=8., tool_radius_mm=6.)
        ports = dict(basis="Trial", thickness_loss_mm=.1, min_end_gap_mm=1., radial_error_mm=.1,
                     front=dict(end, part_number="A"), rear=dict(end, part_number="B"))
        option = ThreadedCup(name="Air", ports=ports, nominal_lip_mm=6., max_lip_mm=6.8,
                             theoretical_normal_N=1.4, reference_vacuum_kpa=60., reference_surface="Trial")
    pin = SimpleNamespace(xy_mm=[23., 11.5], bore_mm=4.6, deviation_mm=.05)
    plate = SimpleNamespace(part_no="T", material="AL6061", length_mm=78., width_mm=34., thickness_mm=8.,
                            mount_pitch_mm=60., mount_bore_mm=4.5, key=pin if key else None)
    request = SimpleNamespace(project="Trial", revision="A", pickup_plate=plate)
    job, _ = _job(request, option, SimpleNamespace(pitch_mm=20., shift_x_mm=shift))
    return job["part"]


@pytest.mark.parametrize(("threaded", "key", "shift"), [(False, True, -5.), (True, False, 0.), (True, True, 4.)])
def test_step_replay_measures_each_center_and_verifies_pilots_only(threaded, key, shift, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("job replay must not delegate to the reference builder")

    monkeypatch.setattr("cadmcp.pickup_plate._expected", forbidden)
    part = _part(threaded=threaded, key=key, shift=shift)
    raw, proof = pickup_trial.export_trial(PartSpec(**part) if key else part)
    json.dumps(proof, allow_nan=False)
    assert proof["passed"] and proof["roundtrip_same_solid"] and proof["inverse_same_solid"]
    assert not any(proof[k] for k in ("native_verified", "thread_verified", "lifting_verified", "production_release"))
    assert proof["sha256"] == hashlib.sha256(raw).hexdigest() and proof["hole_count"] == 4+int(key)
    assert proof["bounds_mm"] == ((-39., -17., 0.), (39., 17., 8.))
    groups = [("AirPorts" if threaded else "Stems", 4.2 if threaded else 8.5, [(shift-10., 0.), (shift+10., 0.)]),
              ("Mount", 4.5, [(-30., 0.), (30., 0.)])]
    if key:
        groups.append(("KeyPin", 4.6, [(23., 11.5)]))
    volume = 78.*34.*8.
    assert proof["stock_mm3"] == pytest.approx(volume)
    for row, (feature, d, centers) in zip(proof["steps"], groups, strict=True):
        assert row["feature"] == feature and row["before_mm3"] == pytest.approx(volume)
        loss = math.pi*(d/2)**2*8
        assert row["removed_mm3"] == pytest.approx(loss*len(centers))
        assert row["expected_removed_mm3"] == pytest.approx(row["removed_mm3"])
        for actual, expected in zip(row["holes"], centers, strict=True):
            assert actual["center_mm"] == expected and actual["diameter_mm"] == d
            assert actual["removed_mm3"] == pytest.approx(loss)
        volume -= loss*len(centers)
        assert row["after_mm3"] == pytest.approx(volume)
    assert _volume(_read(raw)) == pytest.approx(volume) and proof["volume_mm3"] == pytest.approx(volume)


def test_equal_mass_mirrored_air_pattern_does_not_pass_reopen(monkeypatch):
    raw, proof = pickup_trial.export_trial(_part())
    other, alternate = pickup_trial.export_trial(_part(shift=5.))
    assert proof["volume_mm3"] == pytest.approx(alternate["volume_mm3"])
    assert not _difference(_read(raw), _read(other))["same_solid"]
    monkeypatch.setattr(pickup_trial, "_roundtrip", lambda objects: (objects, other))
    with pytest.raises(ValueError, match="STEP changed"):
        pickup_trial.export_trial(_part())


def test_displaced_cutter_fails_before_the_next_step(monkeypatch):
    replay = pickup_trial._replay
    calls = []

    def moved(body, tools, *, restore):
        ((x, y), d, a, b), = tools
        calls.append(x)
        return replay(body, [((x, y+.1), d, a, b)], restore=restore)

    monkeypatch.setattr(pickup_trial, "_replay", moved)
    with pytest.raises(ValueError, match="material removal: Stems"):
        pickup_trial.export_trial(_part())
    assert calls == [-15.]


@pytest.mark.parametrize("change", ["direction", "mount", "stock", "edge", "overlap", "blind", "round", "partial"])
def test_changed_pattern_and_unsupported_geometry_are_rejected(change):
    part = _part(threaded=change == "partial")
    if change == "direction":
        part["features"][0]["pattern"]["origin"] = ["-ShiftX-Span/2", 0.]
    elif change == "mount":
        part["features"][1]["pattern"]["origin"] = ["-MountPitch/2", .1]
    elif change == "stock":
        part["base"]["profile"]["center"] = [.1, 0.]
    elif change == "edge":
        part["features"][2]["positions"] = [[38., 12.]]
    elif change == "overlap":
        part["parameters"]["Span"] = 8.
    elif change == "blind":
        part["features"][0]["depth"] = 4.
    elif change == "round":
        part["base"]["profile"]["corner_radius"] = 2.
    elif change == "partial":
        part["features"][0]["thread_depth"] = 4.
    with pytest.raises(ValueError):
        pickup_trial.export_trial(part)
