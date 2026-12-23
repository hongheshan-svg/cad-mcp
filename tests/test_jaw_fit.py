from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.executor import SwExecutor


def test_polygon_segment_pick_bypasses_graphics_radius_and_rejects_ambiguous_hits():
    selected = []

    def edge(y):
        return SimpleNamespace(ConstructionGeometry=False, GetType=lambda: 0,
                               GetStartPoint2=lambda: SimpleNamespace(X=-.004, Y=y),
                               GetEndPoint2=lambda: SimpleNamespace(X=.004, Y=y),
                               Select4=lambda append, _: selected.append((y, append)) or True)
    segments = [edge(.0001), edge(.0002)]
    sk = SimpleNamespace(GetSketchSegments=lambda: segments)
    executor = SwExecutor.__new__(SwExecutor)
    executor.model = SimpleNamespace(Extension=None, SketchManager=SimpleNamespace(ActiveSketch=sk))
    executor.sketch_ctx = {"plane": "Front Plane", "polygon": True}
    executor._qi = lambda raw, _: raw
    executor._k = lambda name, default: default
    assert executor._sketch_pick([0, .2, "seg"], False)
    assert not executor._sketch_pick([0, .15, "seg"], False)
    segments.append(edge(.0002))
    assert not executor._sketch_pick([0, .2, "seg"], True)
    assert selected == [(.0002, False)]


@pytest.fixture
def drive():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    def slider(y):
        shape = BRepPrimAPI_MakeBox(gp_Pnt(-30, y, -4), 21, 4, 8).Shape()
        for x in (-25, -15):
            axis = gp_Ax2(gp_Pnt(x, y-1, 0), gp_Dir(0, 1, 0))
            shape = BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCylinder(axis, 1.5, 6).Shape()).Shape()
        return shape
    return [slider(6), BRepPrimAPI_MakeBox(gp_Pnt(-8, -16, -8), 40, 32, 16).Shape(), slider(-10)]
