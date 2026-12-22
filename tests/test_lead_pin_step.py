"""Reopened solid evidence for a two-groove pin with straight end tapers."""
from hashlib import sha256
import json
import math

import pytest

pytest.importorskip("OCP")

from cadmcp.learn import lead_pin
from cadmcp.learn.pin_retention import _pin
from cadmcp.learn.step_pair import _mounted, _read, _volume, _write_step


DIMS = dict(length_mm=53, diameter_mm=12, shoulder_span_mm=42, groove_mm=1.1,
            root_diameter_mm=11.5, lead_mm=2.1, tip_diameter_mm=10.4)


def test_two_mirrored_leads_and_registered_grooves_after_roundtrip():
    raw, proof = lead_pin.export_lead_pin(**DIMS)
    json.dumps(proof, allow_nan=False)
    assert proof["passed"] and proof["readback"] and proof["same_solid"]
    assert proof["sha256"] == sha256(raw).hexdigest()
    assert not proof["native_verified"] and not proof["production_release"]
    assert proof["bounds_mm"] == ((-6., -6., 0.), (6., 6., 53.))
    assert proof["centroid_mm"] == pytest.approx((0., 0., 26.5))
    assert proof["solid_count"] == 1
    for key in ("removed", "added"):
        assert proof["difference"][key]["volume_mm3"] == 0.
    volume = math.pi*(46.6*6**2+2.2*5.75**2+4.2/3*(6**2+6*5.2+5.2**2))
    assert proof["volume_mm3"] == pytest.approx(volume, abs=1e-7)
    assert [b["z_mm"] for b in proof["bands"]] == [
        [2.1, 4.4], [4.4, 5.5], [5.5, 47.5], [47.5, 48.6], [48.6, 50.9]]
    assert [b["diameter_mm"] for b in proof["bands"]] == [12, 11.5, 12, 11.5, 12]
    for row, expected in zip(proof["leads"], [(0, 2.1, 10.4, 12), (50.9, 53, 12, 10.4)], strict=True):
        assert (*row["z_mm"], *row["diameters_mm"]) == pytest.approx(expected)


@pytest.mark.parametrize("revision", [
    {}, dict(length_mm=58, shoulder_span_mm=44.5, diameter_mm=14, groove_mm=1.6,
             root_diameter_mm=13, tip_diameter_mm=13.1, lead_mm=3.1),
    dict(lead_mm=.7, tip_diameter_mm=10.9), dict(lead_mm=3.6, tip_diameter_mm=11.3),
])
def test_measured_after_turn_to_x_for_retention_check(revision):
    p = DIMS | revision
    raw, _ = lead_pin.export_lead_pin(**p)
    half = p["length_mm"]/2
    mounted = _mounted(_read(raw), [[0, 0, 1, -half], [0, 1, 0, 20], [-1, 0, 0, -31]])
    d, left, right, tips = _pin(mounted, (20, -31), p["shoulder_span_mm"],
                               p["groove_mm"], p["root_diameter_mm"])
    assert d == p["diameter_mm"]
    assert tips == pytest.approx([-half, half])
    assert left[4] == pytest.approx(-p["shoulder_span_mm"]/2)
    assert right[3] == pytest.approx(p["shoulder_span_mm"]/2)


@pytest.mark.parametrize("change,reason", [
    (dict(shoulder_span_mm=41), "groove registration"),
    (dict(tip_diameter_mm=10.6), "lead or end diameter"),
    (dict(lead_mm=1.4), "lands"),
])
def test_readback_compared_with_requested_dimensions_even_if_original_is_wrong(monkeypatch, change, reason):
    wrong = lead_pin.make_lead_pin(**(DIMS | change))
    if "shoulder_span_mm" in change:
        assert _volume(wrong) == pytest.approx(_volume(lead_pin.make_lead_pin(**DIMS)))
    monkeypatch.setattr(lead_pin, "make_lead_pin", lambda **kwargs: wrong)
    with pytest.raises(ValueError, match=reason):
        lead_pin.export_lead_pin(**DIMS)


def test_displaced_step_is_rejected(monkeypatch):
    pin = lead_pin.make_lead_pin(**DIMS)
    raw = _write_step(_mounted(pin, [[1, 0, 0, .01], [0, 1, 0, 0], [0, 0, 1, 0]]))
    monkeypatch.setattr(lead_pin, "_write_step", lambda shape: raw)
    with pytest.raises(ValueError, match="registration"):
        lead_pin.export_lead_pin(**DIMS)


@pytest.mark.parametrize("invalid", [
    dict(lead_mm=4.4), dict(lead_mm=4.6), dict(groove_mm=3.4), dict(lead_mm=0),
    dict(shoulder_span_mm=0), dict(length_mm=44), dict(root_diameter_mm=12),
    dict(root_diameter_mm=0), dict(tip_diameter_mm=12.1), dict(tip_diameter_mm=0),
    dict(diameter_mm=True), dict(groove_mm=-1), dict(lead_mm=float("nan")),
    dict(tip_diameter_mm=float("inf")),
])
def test_closed_profile_needs_distinct_lands_and_flats(invalid):
    with pytest.raises(ValueError):
        lead_pin.make_lead_pin(**(DIMS | invalid))
