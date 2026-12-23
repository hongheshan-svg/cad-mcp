from hashlib import sha256
import base64
import math

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import apply
from test_jaw_fit import drive  # noqa: F401
from test_jaw_pickup import box


def pair():
    return dict(project="Trial", revision="01", part_no="PLATE", material="AL6061",
                basis="test", center_xy_mm=[0, 0], length_mm=72, width_mm=18,
                thickness_mm=6, mount_pitch_mm=56, mount_bore_mm=4.5, mount_radius_mm=4,
                min_web_mm=1.5, min_radial_fit_mm=.04, position_error_mm=.3,
                edge_reserve_mm=.2, backing_depth_mm=.5, projection_mm=18,
                angles_deg=[0, -30], patterns=[dict(pitch_mm=v, shift_x_mm=0) for v in [12, 20]],
                options=[dict(name="small", basis="test", max_lip_mm=7, stem_min_mm=3.95, stem_max_mm=4,
                              bore_mm=4.2, bore_deviation_mm=.02, tool_radius_mm=4.5)],
                vacuum=dict(small=dict(basis="trial", minimum_kpa=[40, 40],
                                       loss=dict(basis="trial", evidence="trial", detection_ms=50,
                                                 braking_ms=150, securing_ms=900,
                                                 intervals=[dict(end_ms=200, minimum_kpa=[20, 20]),
                                                            dict(end_ms=1100, minimum_kpa=[0, 0])]))))
