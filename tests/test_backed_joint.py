"""Registered solids only. The upper counterbored block is synthetic."""

import pytest

from cadmcp.learn.channel_export import _solid

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

AXES = [(12, 2), (-12, -2)]


def _block(z, thickness):
    return BRepPrimAPI_MakeBox(gp_Pnt(-30, -15, z), 60, 30, thickness).Shape()


def _cut(body, start, r, length, direction=(0, 0, 1)):
    tool = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(*start), gp_Dir(*direction)), r, length).Shape()
    return _solid(BRepAlgoAPI_Cut(body, tool).Shape())


def _parts(reverse=False, pilot=5, clearance=6.6):
    upper, tapped, backing = _block(-20, 12), _block(-8, 8), _block(0, 7)
    for x, y in AXES:
        upper = _cut(upper, (x, y, -21), clearance/2, 14)
        upper = _cut(upper, (x, y, -12 if reverse else -21), 5.5, 5)
        tapped = _cut(tapped, (x, y, -9), pilot/2, 10)
    return upper, tapped, backing
