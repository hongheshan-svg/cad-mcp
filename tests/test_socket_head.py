import math

import pytest

from cadmcp.learn.socket_head import socket_head
from cadmcp.learn.step_pair import _bounds, _volume


def _example(**changes):
    params = dict(diameter=6, length=16, head_diameter=10, head_height=6,
                  head_chamfer=.25, tip_chamfer=.3, key_width=5, key_depth=3,
                  key_point=5 / 3)
    return socket_head(**(params | changes))


@pytest.mark.parametrize("head_chamfer,tip_chamfer,width,depth,point", [
    (.25, .3, 5, 3, 5 / 3),
    (0, 0, 4, 2.5, 1.25),
])
def test_socket_volume_and_frame(head_chamfer, tip_chamfer, width, depth, point):
    pytest.importorskip("OCP")
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopoDS import TopoDS_Solid

    solid = _example(head_chamfer=head_chamfer, tip_chamfer=tip_chamfer,
                     key_width=width, key_depth=depth, key_point=point)
    assert isinstance(solid, TopoDS_Solid)
    assert BRepCheck_Analyzer(solid).IsValid()
    assert sum(_bounds(solid), ()) == pytest.approx((-5, -5, -16, 5, 5, 6))

    def turned(radius, length, chamfer):
        loss = radius * chamfer**2 - chamfer**3 / 3
        return math.pi * (radius**2 * length - loss)

    # Inside the hexagon the conical surface is translated down by depth.
    # The removed volume thus equals a full cone plus a regular hex prism.
    blank = turned(5, 6, head_chamfer) + turned(3, 16, tip_chamfer)
    socket = math.pi * width**2 * point / 9 + math.sqrt(3) * width**2 * depth / 2
    assert _volume(solid) == pytest.approx(blank - socket, abs=1e-5)


def test_socket_flats_entry_point_and_chamfers():
    pytest.importorskip("OCP")
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.TopAbs import TopAbs_IN, TopAbs_OUT
    from OCP.gp import gp_Pnt

    classifier = BRepClass3d_SolidClassifier(_example())

    def state(x, y, z):
        classifier.Perform(gp_Pnt(x, y, z), 1e-7)
        return classifier.State()

    assert state(2.6, 0, 4) == TopAbs_OUT
    assert state(0, 2.6, 4) == TopAbs_IN
    assert state(0, 2.6, 5.9) == TopAbs_OUT
    assert state(0, 0, 1.3) == TopAbs_IN
    assert state(0, 0, 1.4) == TopAbs_OUT
    assert state(2.8, 0, 2.9) == TopAbs_IN
    assert state(2.4, 0, 2.9) == TopAbs_OUT
    assert state(4.9, 0, 5.9) == TopAbs_OUT
    assert state(2.9, 0, -15.9) == TopAbs_OUT
    assert state(4, 0, .1) == TopAbs_IN
    assert state(4, 0, -.1) == TopAbs_OUT


@pytest.mark.parametrize("changes", [
    {"diameter": True}, {"diameter": 0}, {"length": float("nan")},
    {"head_height": float("inf")}, {"key_width": "5"}, {"key_depth": -1},
    {"key_point": 0}, {"head_diameter": 6}, {"key_width": 8.5},
    {"tip_chamfer": 3}, {"tip_chamfer": -.1}, {"length": .3},
    {"head_chamfer": 2.2}, {"key_point": 3}, {"key_depth": 5},
])
def test_reject_invalid_dimensions(changes):
    with pytest.raises(ValueError):
        _example(**changes)
