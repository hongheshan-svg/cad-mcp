"""Clearance and nominal contact along the complete projected pin length."""
import math

import pytest

from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _bounds

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


def _box(x, y, z, width, length, thickness):
    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), width, length, thickness).Shape()


def _drill(shape, origin, radius, depth, direction=(0, 0, 1)):
    axis = gp_Ax2(gp_Pnt(*origin), gp_Dir(*direction))
    return _solid(BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCylinder(axis, radius, depth).Shape()).Shape())


@pytest.fixture(scope="module")
def plates():
    return (_box(-20, -15, -15, 40, 30, 15), _box(-40, -35, 0, 80, 70, 12),
            _box(-45, -40, 12, 90, 80, 8))


def _site(side="+X", offset=0, gap=0):
    return dict(side=side, offset_mm=offset, gap_mm=gap)
