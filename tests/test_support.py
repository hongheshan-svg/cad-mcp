import math

import pytest
from pydantic import ValidationError

from cadmcp.gateway import server
from cadmcp.support import SupportRequest
from support_study import support_study


@pytest.mark.parametrize("key,value", [
    ("project", "../trial"), ("grid_mm", 0), ("min_edge_mm", math.inf),
    ("target_mm", 24), ("max_width_mm", True), ("fixed_pitch_mm", ["8", 40]),
    ("post_offset_mm", -1), ("basis", "  "), ("options", []),
])
def test_invalid_inputs(key, value):
    with pytest.raises(ValidationError):
        SupportRequest.model_validate({**support_study().model_dump(), key: value})
