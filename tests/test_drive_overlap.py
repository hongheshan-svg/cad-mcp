"""World-axis interference review of plain nominal solids, not thread engagement."""
import json
import math

import pytest

from cadmcp.learn import overlap_regions
from cadmcp.learn.drive_overlap import inspect_drive_overlap
from cadmcp.learn.port_body import _cut
from cadmcp.learn.step_pair import _overlap

pytest.importorskip("OCP")
from cadmcp.learn.step_access import _cylinder


def cylinder(r, a=-6., b=6., offset=0.):
    return _cylinder((0., 3.+offset, -8.), (1., 0., 0.), r, a, b)


def receiver(*, offset=0., radius=3.):
    return _cut(cylinder(7., -5., 5.), cylinder(radius, offset=offset))


def inspect(body, **params):
    args = dict(axis_mm=[3., -8.], outer_mm=8., pilot_mm=6., span_mm=[-5., 5.])
    return inspect_drive_overlap(cylinder(4.), body, **(args | params))


def test_true_annulus_and_reverse_interference_without_permission():
    result = inspect(receiver())
    json.dumps(result, allow_nan=False)
    assert result["within_zone"] and result["outside_mm3"] == 0.
    assert result["volume_mm3"] == pytest.approx(70*math.pi)
    assert result["reverse_volume_mm3"] == pytest.approx(result["volume_mm3"])
    assert result["unoccupied_mm3"] == 0 and len(result["regions"]) == 1
    assert result["bounds_mm"][0] == pytest.approx([-5., -1., -12.])
    assert not any(result[k] for k in ("thread_verified", "motion_authorized", "production_release"))


def test_same_volume_same_extents_but_displaced_pilot_leaves_intrusion():
    nominal = inspect(receiver())
    shifted = inspect(receiver(offset=.2))
    assert shifted["volume_mm3"] == pytest.approx(nominal["volume_mm3"])
    assert shifted["bounds_mm"] == nominal["bounds_mm"]
    assert not shifted["within_zone"] and shifted["outside_mm3"] > 0
    assert shifted["outside_mm3"] == pytest.approx(shifted["unoccupied_mm3"])
    assert shifted["reason"] == "outside_zone"


def test_two_disconnected_bands_and_out_of_span_secondary_interference():
    split = _cut(receiver(), cylinder(4.5, -1., 1.))
    both = inspect(split)
    assert both["within_zone"] and len(both["regions"]) == 2
    assert both["unoccupied_mm3"] == pytest.approx(14*math.pi)
    assert sum(v["volume_mm3"] for v in both["regions"]) == pytest.approx(56*math.pi)
    left_only = inspect(split, span_mm=[-5., 0.])
    assert not left_only["within_zone"]
    assert left_only["outside_mm3"] == pytest.approx(28*math.pi)
    assert left_only["outside_regions"][0]["bounds_mm"][0][0] == pytest.approx(1.)


@pytest.mark.parametrize("changes", [dict(outer_mm=7.9), dict(pilot_mm=6.01),
                                     dict(span_mm=[-4.999, 5.001]), dict(axis_mm=[3., -8.1])])
def test_any_real_penetration_outside_registered_zone_is_blocked(changes):
    result = inspect(receiver(), **changes)
    assert not result["within_zone"] and result["outside_mm3"] > 0.


def test_unrelated_empty_intersection_is_not_a_nominal_thread():
    result = inspect(receiver(radius=4.1))
    assert not result["within_zone"] and result["reason"] == "no_overlap"
    assert not result["regions"] and not result["volume_mm3"] and result["bounds_mm"] is None


def test_inconsistent_reverse_geometry_raises_even_at_equal_mass(monkeypatch):
    other = _overlap(cylinder(4.), receiver(offset=.2))
    monkeypatch.setattr(overlap_regions, "_overlap", lambda *_: other)
    with pytest.raises(ValueError, match="inconsistent drive intersections"):
        inspect(receiver())


@pytest.mark.parametrize("changes", [dict(span_mm=[1., 1.]), dict(span_mm=[1., -1.]), dict(outer_mm=6.),
                                     dict(pilot_mm=0.), dict(pilot_mm=math.nan), dict(axis_mm=[1., 2., 3.]),
                                     dict(axis_mm=[0., False])])
def test_bad_registration(changes):
    with pytest.raises(ValueError):
        inspect(receiver(), **changes)
