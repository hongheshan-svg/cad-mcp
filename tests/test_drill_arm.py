import math
from itertools import product

import pytest

from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_drill_fixture import layout
from test_drill_route import bound


def option(**changes):
    row = layout()
    cylinder = dict(reference="candidate", bore_mm=10, rod_mm=4, command_mpa=[.1, .6],
                    increment_mpa=.005, pressure_error_mpa=.003, back_mpa=[.002, .004],
                    friction_abs_n=.2, moving_weight_n=[1, 1.2], return_min_mpa=.35,
                    return_back_max_mpa=.02, return_reserve_n=4, usable_stroke_mm=9,
                    guide_moment_limit_nmm=1400, extra_moment_abs_nmm=15)
    cylinder.update(changes.pop("drive", {}))
    row["arm"] = dict(basis="example", cylinder=cylinder, width_mm=8, thickness_mm=4, material="AL6061",
                      root_gap_mm=2.5, mount_length_mm=21, hole_pitch_mm=10, hole_diameter_mm=3.2,
                      nose_mm=4.5, tip_height_mm=3.5, loss_mm=.1, min_web_mm=1.5,
                      elastic_modulus_mpa=69000, bending_allow_mpa=65, shear_allow_mpa=25,
                      deflection_allow_mm=.08, lift_required_mm=8) | changes
    for k, x in (("L", -5.5), ("R", 7)):
        row["contacts"]["clamps"][k]["center_mm"][1] = -8.5
        row["bounds"][k] = bound(x-5, -42.5, x+5, -3.5, 8)
        row["bounds"]["Drive_"+k] = bound(x-5, -44, x+5, -18.2, 45)
    return row
