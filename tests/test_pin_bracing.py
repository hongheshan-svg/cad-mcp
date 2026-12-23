import base64
import hashlib
import math

import pytest
from pydantic import ValidationError

from cadmcp.gateway import server
from test_adjuster_relief import invoke
from test_backed_fastening import _pin, request_data  # noqa: F401
from test_backed_joint import _cut
from test_backed_loads import group  # noqa: F401
from test_backed_pins import _box


def inputs(group, tmp):
    q = group["joint"]
    plate = _box(-45, -30, -8, 90, 60, 8)
    for x, y in q["axes_mm"]:
        plate = _cut(plate, (x, y, -9), 2.5, 10)
    q["tapped"]["part"] = _pin(tmp, "wide", plate)
    q["backing"]["part"] = _pin(tmp, "wide_back", _box(-45, -30, 0, 90, 60, 7))
    group["states"] = [dict(case="eccentric", design_factor=2, gravity_m_s2=[0, 0, 0],
                            forces=[dict(force_N=[40, 0, 0], at_mm=[0, 20, -8])])]
    return dict(template=group, basis="synthetic", diameter_mm=4., insertion_mm=6., projection_mm=4.,
                web_min_mm=1., side_margin_mm=2., gap_mm=0., stiffness_ratios=[10., 20.],
                ratings=dict(basis="simulation", transverse_limit_N=200, root_moment_limit_Nmm=800,
                             minimum_insertion_mm=6.),
                layouts=[dict(code="XY", x_arm_mm=7., y_arm_mm=12.)], export_code="XY",
                pin_part_no="P01", pin_material="45#")
