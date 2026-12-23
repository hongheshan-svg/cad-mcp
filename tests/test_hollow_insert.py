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
