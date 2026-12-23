import asyncio
import base64
import hashlib

import pytest

from cadmcp.ir.assembly_resolve import identity, translate
from test_guide_travel import box
from test_module_board import _write

pytest.importorskip("OCP")


def fixture(tmp_path, svc, monkeypatch, *, through=False, lip=6):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from cadmcp.gateway import server
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.step_access import _cylinder

    def drill(name, shape, radius, start, end):
        hole = _cylinder((0., 0., 0.), (0., 1., 0.), radius, start, end)
        cut = _solid(BRepAlgoAPI_Cut(shape, hole).Shape())
        return dict(part=_write(tmp_path/(name+".step"), cut), pose=identity())

    tab = BRepAlgoAPI_Fuse(box(-6, 0, -6, 11.5, 1.2, 12), box(-6, -lip, -6, 2, lip, 12)).Shape()
    ear = drill("tab", tab, 2.75, -1, 3)
    host = drill("receiver", box(-9, 3.2, -10, 18, 20, 20), 2.1, 2, 25 if through else 15.8)
    svc.policy.read_allow.append(tmp_path)
    monkeypatch.setattr(server, "_svc", svc)
    return dict(basis="isolated test", ear=ear, receiver=host, center_mm=[0., 0., 0.], outward="-Y",
                clearance_diameter_mm=5.5, pilot_diameter_mm=4.2, shank_mm=5., head_diameter_mm=8.5,
                head_height_mm=5., driver_diameter_mm=5., lengths_mm=[16., 6., 12.], approach_mm=40.,
                minimum_projection_mm=6., axial_loss_mm=.2, radial_loss_mm=.1, pilot_web_mm=2.,
                offsets_mm=dict(near=[.3, 0., 0.], full=[.7, 0., 0.], far=[2., 0., 0.]))
