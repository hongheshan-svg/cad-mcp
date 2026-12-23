import asyncio
from hashlib import sha256

import pytest
from pydantic import ValidationError



def cut(plate, points):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.locator_walls import _items
    from cadmcp.learn.step_pair import _read
    body = _read(plate)
    for x, y in points:
        bit = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, -1), gp_Dir(0, 0, 1)), 4.25, 17).Shape()
        body, = _items(BRepAlgoAPI_Cut(body, bit).Shape(), TopAbs_SOLID, "Solid")
    return _roundtrip({"Plate": body})[1]
