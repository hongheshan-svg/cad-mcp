"""Real OCCT geometry only, including reversed cone and cylinder directions."""

import pytest

from cadmcp.learn.channel_export import _solid
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _cut_shape

pytest.importorskip("OCP")
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


def axis(z, sign=1):
    return gp_Ax2(gp_Pnt(3., -5., z), gp_Dir(0, 0, sign))


def cut(part, tool):
    return _solid(_cut_shape(part, tool.Shape()))


def blank(depth=20):
    box = _box(-30, 50, -40, 30, -9, 9)
    return cut(box, BRepPrimAPI_MakeCylinder(axis(10, -1), 20., depth))
