"""An exact reaction or time boundary must not depend on floating-point cancellation."""
from types import SimpleNamespace

import pytest

from cadmcp.pickup_load import PickupPayload, screen
from test_pickup_load import capacity, duty


@pytest.mark.parametrize("z,dz,accel", [(-20., 0., 1962.), (-1.9, 1.7, 10900.)])
def test_plate_selection_uses_same_strict_reaction_boundary(z, dz, accel):
    payload = PickupPayload(sha256="1"*64, basis="test", mass_upper_kg=.02,
                            center_mm=(0., 0., z), center_error_mm=(0., 0., dz))
    plate = SimpleNamespace(center_xy_mm=(0., 0.), position_error_mm=0.,
                            duty=duty(payloads={"work": payload}, accel_abs_mm_s2=[accel, 0., 0.]))
    option = SimpleNamespace(capacity=capacity())
    result = screen(plate, option, [-4., 4.], 0., [SimpleNamespace(name="work")], [(None, None, 0.)])
    assert result["issues"] == ["payload_outside_limits"]
    assert "maximum_use" not in result
