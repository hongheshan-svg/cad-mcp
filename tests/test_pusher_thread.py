import hashlib

import pytest

from test_guide_travel import box


def sleeve(*, through=False, drill=False, pilot=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from cadmcp.learn.bench_export import _roundtrip

    def axis(x):
        return gp_Ax2(gp_Pnt(x, .5, 1.5), gp_Dir(-1, 0, 0))

    shape = box(10.5, -1, .5, 8, 3, 2)
    cutter = BRepPrimAPI_MakeCylinder(axis(19.5), .5, 10 if through else 7).Shape()
    shape = BRepAlgoAPI_Cut(shape, cutter).Shape()
    if drill:
        shape = BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCone(axis(12.5), .5, 0., .32).Shape()).Shape()
    if pilot:
        shape = BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCylinder(axis(13.), .1, 3.).Shape()).Shape()
    return _roundtrip({"sleeve": shape})[1]
