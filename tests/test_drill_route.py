import math
import random
from itertools import combinations, pairwise

import pytest

from cadmcp.gateway import server
from cadmcp.ir import AssemblySpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_drill_backing import source


def bound(x=-1, y=-10, u=1, v=1, z=10):
    return dict(low_mm=[x, y], high_mm=[u, v], top_mm=z)


def setup(block, risk=1, cost=20, manufacture=1, installation=1):
    return dict(bounds={"clamp": block}, residual_risk=risk, total_cost_minor=cost,
                manufacturing_difficulty=manufacture, installation_difficulty=installation)
