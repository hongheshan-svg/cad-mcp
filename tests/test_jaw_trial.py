"""Rebuild JawFit jobs without using the fitted assembly as input."""
from hashlib import sha256
import math
from types import SimpleNamespace

import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前

from cadmcp.jaw_fit import _expected_finger, _job
from cadmcp.learn import jaw_trial
from cadmcp.learn.jaw_trial import export_jaw
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _read


def _trial(land, seat, *, step=-3., first=30.):
    request = SimpleNamespace(part_no="TEST-JA", material="Q235", treatment=None,
                              drive=SimpleNamespace(native="Drive.SLDPRT"), opening_mm=15,
                              pickup=SimpleNamespace(land=True) if land else None, assembly_no="TEST-A1")
    p = dict(Length=60., WidthZ=16., Toe=20., StepIn=step, First=first, Pitch=20.,
             BaseT=10., Bore=4., Recess=7., SeatDepth=seat)
    if land:
        p.update(LandL=9., LandW=6., LandH=6.)
    return _job(request, p, [[0., 0., 0.], [0., 15., 0.]], [[[0., 0., 0.], [60., 45., 16.]]]), p


@pytest.mark.parametrize("land,step", [(False, 3.), (False, -3.), (True, -3.)])
@pytest.mark.parametrize("depth", [0., 2.])
def test_step_and_land_with_plain_or_recessed_bores(land, step, depth):
    trial, p = _trial(land, depth, step=step)
    raw, proof = export_jaw(trial)
    assert proof["passed"] and not proof["production_release"] and not proof["native_verified"]
    assert proof["sha256"] == sha256(raw).hexdigest()
    assert proof["roundtrip_same_solid"] and proof["inverse_same_solid"]
    assert _difference(_read(raw), _expected_finger(p))["same_solid"]
    stock = (60*10+20*step)*16 + (9*6*6 if land else 0)
    chips = 2*math.pi/4*((10-depth)*4**2+depth*7**2)
    assert proof["stock_mm3"] == pytest.approx(stock)
    assert proof["volume_mm3"] == pytest.approx(stock-chips)
    assert proof["removed_mm3"] == pytest.approx(chips)
    assert proof["hole_count"] == 2
    for x, hole in zip((0., 20.), proof["holes"], strict=True):
        assert hole["entry_mm"] == ((x, 0., 0.) if land else (x, -5., 8.))
        assert hole["face"] == ("bottom" if land else "front")
        assert hole["diameter_mm"] == 4 and hole["through_mm"] == 10
        assert hole["counterbore_mm"] == ((7., 2.) if depth else None)


def test_moved_hole_shifted_pad_or_wrong_shoulder_cannot_pass():
    trial, _ = _trial(False, 0.)
    trial["part"]["features"][0]["positions"][1][0] = 19.
    with pytest.raises(ValueError, match="position"):
        export_jaw(trial)
    trial, _ = _trial(True, 2.)
    trial["part"]["features"][1]["profile"]["center"][1] = .2
    with pytest.raises(ValueError, match="profile"):
        export_jaw(trial)
    trial, _ = _trial(True, 2.)
    trial["part"]["features"][-1]["counterbore"]["depth"] = 3.
    with pytest.raises(ValueError, match="mounting bore"):
        export_jaw(trial)


def test_equal_volume_substitution_at_readback_is_rejected(monkeypatch):
    original, _ = _trial(False, 2.)
    shifted, _ = _trial(False, 2., first=30.1)
    wrong, _ = export_jaw(shifted)
    monkeypatch.setattr(jaw_trial, "_roundtrip", lambda shapes: (None, wrong))
    with pytest.raises(ValueError, match="readback"):
        export_jaw(original)
