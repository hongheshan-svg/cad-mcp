import math

import pytest
from pydantic import ValidationError

from cadmcp.gateway import server
from test_adjuster_relief import invoke
from test_backed_fastening import _pin, request_data
from test_backed_joint import _block, _cut
from test_joint_loads import member


@pytest.fixture
def group(request_data, tmp_path):
    q = request_data
    q["axes_mm"] = [(12, 7), (-12, -7), (12, -7), (-12, 7)]
    plate, support = _block(-20, 12), _block(-8, 8)
    for x, y in q["axes_mm"]:
        plate = _cut(_cut(plate, (x, y, -21), 3.3, 14), (x, y, -21), 5.5, 5)
        support = _cut(support, (x, y, -9), 2.5, 10)
    q["clamped"]["part"] = _pin(tmp_path, "plate", plate)
    q["tapped"]["part"] = _pin(tmp_path, "support", support)
    return dict(joint=q, basis="fixture", screw_code="Sample14",
                bearing_outer_min_mm=9.8, bearing_inner_max_mm=7.,
                parts=[], carried_instances=[],
                states=[dict(case="push", design_factor=1, gravity_m_s2=[0, 0, 0],
                             forces=[dict(at_mm=[0, 0, -8], force_N=[0, 0, 400])])],
                process=dict(name="fixture", basis="simulation", installed_min_N=150, installed_max_N=200,
                             friction_min=.2, loss_max_N=10, gain_max_N=20, required_overlap_mm=4.5,
                             screw_allowable_N=800, thread_allowable_N=750, seat_allowable_N=720,
                             head_pressure_limit_MPa=20, interface_pressure_limit_MPa=10, residual_min_N=30))
