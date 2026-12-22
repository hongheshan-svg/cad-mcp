import math

import pytest

from cadmcp.learn.revision_trials import _relieve, _trials

pytest.importorskip("OCP")

from cadmcp.learn.port_body import _cut, _turned


def cylinder(a, b, radius):
    return _turned((0, 0, 0), (1, 0, 0), [(a, radius), (b, radius)])


@pytest.mark.parametrize("sign", [1, -1])
def test_fixed_zone_not_extended_with_part(sign):
    def stock(a, b, radius):
        return cylinder(*sorted([sign*a, sign*b]), radius)

    rod = _cut(stock(-4, 3, 8), stock(-5, 4, 4))
    rod = _cut(rod, stock(-0.5, 4, 5.25))
    rod = _cut(rod, stock(-0.5, 0, 6.1))
    nut = _cut(stock(0, 9, 6), stock(-1, 10, 3.5))
    insert = stock(-1, 0, 4)
    path = dict(zone_x_mm=sorted([0, sign*3]), pilot_diameter_mm=10.5, axial_overlap_mm=3)
    relieved, removed = _relieve(rod, path, 12)
    assert removed == pytest.approx(math.pi*(36-5.25**2)*3)
    side = "from_high_x" if sign > 0 else "from_low_x"
    trials = _trials(nut, rod, relieved, insert, path, side, [.3, .5, .6])
    assert trials["raw_seated_mm3"] == pytest.approx(removed)
    nominal, loaded, limit, clash = trials["samples"]
    assert not nominal["fixed_insert_od_risk"] and not nominal["outside_zone_risk"]
    assert loaded["fixed_insert_od_risk"] and not loaded["outside_zone_risk"]
    assert loaded["fixed_insert_od_overlap_mm3"] == pytest.approx(math.pi*(16-3.5**2)*.3)
    assert not limit["outside_zone_risk"]
    assert clash["outside_zone_risk"]
    assert clash["outside_zone_mm3"] == pytest.approx(math.pi*(36-16)*.1)
    assert clash["depth_mm"] == 3.6 and clash["shift_x_mm"] == -sign*.6
    with pytest.raises(ValueError, match="entry_face"):
        _trials(stock(1, 8, 6), rod, relieved, insert, path, side, [.3])


@pytest.mark.parametrize("pilot", [0, 10, 11, 12, 13])
def test_no_mask_for_wrong_pilot(pilot):
    rod = _cut(cylinder(-1, 3, 8), cylinder(-2, 4, 5.25))
    with pytest.raises(ValueError, match="invalid_pilot|full_annulus"):
        _relieve(rod, dict(zone_x_mm=[0, 3], pilot_diameter_mm=pilot), 12)
