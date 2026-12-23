import pytest
from pydantic import ValidationError

from cadmcp.gateway import server
from test_adjuster_relief import invoke
from test_backed_fastening import _pin, request_data  # noqa: F401
from test_backed_loads import group  # noqa: F401
from test_backed_pins import _box
from test_pin_bracing import inputs


def sample(group, tmp_path):
    d = dict(basis="ideal", shaft_minus_mm=0, bore_plus_mm=0, side_location_mm=0, eccentricity_mm=0,
             head_diameter_pm_mm=0, seat_diameter_pm_mm=0, head_thickness_pm_mm=0, seat_depth_pm_mm=0,
             plate_thickness_pm_mm=0, length_pm_mm=0)
    return dict(inputs(group, tmp_path), service="loose_bench", deviations=d, flange_diameter_mm=6.,
                flange_thickness_mm=1., seat_diameter_mm=6.4, seat_depth_mm=1.2)
