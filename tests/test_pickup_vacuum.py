import math

import pytest

from test_guide_travel import box
from test_pickup_surface import request


def loss(**kw):
    return dict(basis="bench", evidence="measured", detection_ms=10, braking_ms=60, securing_ms=30,
                intervals=[dict(end_ms=50, minimum_kpa=[60, 60]), dict(end_ms=100, minimum_kpa=[45, 45])]) | kw


def spec():
    data = request(0)
    mass = dict(basis="uniform", sha256="2"*64, density_upper_kg_m3=1000, allowance_percent=5,
                center_error_mm=[0, 0, 0])
    data["vacuum"] = dict(basis="test", payloads=dict(cap=mass), up_world=[0, 1, 0],
                          motions=dict(run=[5000, 0, 5000]), factor=2, position_error_mm=.1,
                          options=dict(test=dict(basis="test", effective_diameter_mm=2,
                                                 minimum_kpa=[60, 60], loss=loss())))
    return data
