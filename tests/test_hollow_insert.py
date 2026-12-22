import math

import pytest

from cadmcp.hollow_insert import hollow_solid, insert_profiles
from cadmcp.mating_land import MatingLand


def land(stations=None, volume=None):
    return MatingLand(part="Sleeve", basis="assembly datum", bore="B1", start_mm=0, end_mm=6,
                      diameter_mm=8, insertion_profile=[
                          dict(start_mm=-1, end_mm=0, diameter_mm=10),
                          dict(start_mm=0, end_mm=6, diameter_mm=8)],
                      hollow_insert=dict(bore_x_diameter_mm=stations or [(-1, 4), (5, 4), (6, 6)],
                                         reference_volume_mm3=volume or math.pi*(25+96-24-19/3),
                                         basis="free-state volume"))


@pytest.mark.parametrize("stations,reason", [
    ([(0, 4), (6, 4)], "span"),
    ([(-1, 4), (0, 4), (0, 5), (6, 6)], "order"),
    ([(-1, 4), (5, 4), (6, 8)], "breakthrough"),
    ([(-1, 9), (6, 5)], "breakthrough"),
])
def test_invalid_wall(stations, reason):
    with pytest.raises(ValueError, match=reason):
        land(stations)


def test_reference_volume_is_independent():
    with pytest.raises(ValueError, match="volume_mismatch"):
        land(volume=500)


def test_replay_and_hollow_contact():
    pytest.importorskip("OCP")
    from cadmcp.adapters.solidworks.hollow_insert import compile_insert
    from cadmcp.learn.insertion_neighbor import _swept_od
    from cadmcp.learn.port_body import _turned
    from cadmcp.learn.revision_trials import _trials

    item = land()
    profiles = insert_profiles(item)
    shape = hollow_solid(profiles)
    result = compile_insert(item, profiles, shape)
    assert result["status"] == "offline_replayed" and not result["executed"]
    assert not result["production_release"]
    assert [op["args"]["cut"] for op in result["operations"] if op["op"] == "revolve"] == [False, True]
    assert result["operations"][-1]["args"]["ext"] == ".SLDPRT"
    rod = _turned((0, 0, 0), (1, 0, 0), [(-5, 1), (-4, 1)])
    for radius, risk in ((1.9, False), (2.1, True)):
        pin = _turned((0, 0, 0), (1, 0, 0), [(0, radius), (4, radius)])
        result = _trials(pin, rod, rod, _swept_od(item.insertion_profile, 0),
                         dict(zone_x_mm=[0, 1], axial_overlap_mm=1), "from_high_x", [], shape)
        trial, = result["samples"]
        assert trial["fixed_insert_od_risk"]
        assert trial["fixed_hollow_risk"] is risk
        assert trial["fixed_hollow_overlap_mm3"] == pytest.approx(4*math.pi*max(0, radius**2-4))
