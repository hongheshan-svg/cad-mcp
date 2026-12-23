import base64
import hashlib
import json
import math

import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
from OCP.gp import gp_Pnt, gp_Trsf
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.arc_slot import _body, inspect_arc_slots
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _mounted, _volume, _write_step
from test_arc_slot import tool, cut


def ref(key):
    return dict(file=key, sha256="a"*64)


def kit(**changes):
    return dict(basis="test only", thread="M6", length_mm=18., shank_min_mm=5.9,
                head_diameter_mm=10., head_height_mm=6., washer_outer_mm=16., washer_inner_mm=6.5,
                washer_thickness_mm=1., tool_diameter_mm=17., radial_shift_mm=0.) | changes


@pytest.fixture(scope="module")
def source():
    stock = _box(-50., 54., -53., 51., 0., 9.)
    tr = gp_Trsf()
    tr.SetScale(gp_Pnt(2., -1., 0.), 3.)
    for angle in (0., 180.):
        stock = cut(stock, BRepBuilderAPI_Transform(tool(angle-25., angle+25.), tr, True).Shape())
    return _write_step(stock)
