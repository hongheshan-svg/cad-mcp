import asyncio
from hashlib import sha256
import math

import pytest
from pydantic import ValidationError



def sample(length=20, ledge=0.):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.key_export import _extrude, _hex, _one

    def at(z):
        return gp_Ax2(gp_Pnt(0, 0, z), gp_Dir(0, 0, 1))
    cap = BRepPrimAPI_MakeCone(at(0), 7.6, 8, .4).Shape()
    for add in (BRepPrimAPI_MakeCylinder(at(.4), 8, 9.6),
                BRepPrimAPI_MakeCylinder(at(10), 5, length-.5),
                BRepPrimAPI_MakeCone(at(10+length-.5), 5, 4.5, .5)):
        cap = BRepAlgoAPI_Fuse(cap, add.Shape()).Shape()
    direction = (0, 0, 1)
    radius = 4.56
    tool = _extrude(_hex((0, 0, -1), direction, (1, 0, 0), radius), direction, 6)
    mouth = BRepPrimAPI_MakeCone(at(-1), radius+math.sqrt(3), 0, 1+radius/math.sqrt(3)).Shape()
    bottom = BRepPrimAPI_MakeCone(at(5), radius+ledge, 0, (radius+ledge)/math.sqrt(3)).Shape()
    for cut in (tool, mouth, bottom):
        cap = BRepAlgoAPI_Cut(cap, cut).Shape()
    return _roundtrip({"Bolt": _one(cap)})[1]


def limits(**changes):
    return dict(dict(minimum_diameter_mm=20, maximum_exposed_mm=40, diameter_step_mm=.5,
                     exposure_step_mm=1, extra_gap_mm=.2), **changes)
