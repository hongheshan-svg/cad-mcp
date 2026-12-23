import math
from itertools import product

import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway import server
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_drill_route import bound, setup, source


def layout(*, error=0., area=7., only=False, other=13):
    row = setup(bound())
    row["bounds"].clear()
    row["contacts"] = dict(pads={}, clamps={})
    for name, x, y in [("A", -16, -10.5), ("B", other, -10.5), ("C", 1, 10), ("L", -5.5, -6.5), ("R", 7, -6.5)]:
        if only and name == "R":
            continue
        pad = name in "ABC"
        row["bounds"][name] = bound(x-2.7, y-2.7, x+2.7, y+2.7, -13.45 if pad else 4)
        row["contacts"]["pads" if pad else "clamps"][name] = dict(
            center_mm=[x, y], diameter_mm=3.4, area_min_mm2=area if pad else 7, error_mm=error,
            mean_limit_mpa=10, capacity_n=75)
    return row
