"""Numerical seat planning against a measured, registered screw and a drilled plate."""
import asyncio
import json
import math

import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService
from cadmcp.policy import Policy
from cadmcp.screw_rims import reconstruct_faces
from test_screw_rims import patches, profile, rounded_blank


def test_back_pocket_cannot_hide_behind_nominal_grip():
    pytest.importorskip("OCP")
    from types import SimpleNamespace
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.seat_rework import _cut
    from cadmcp.learn.step_access import _cylinder

    # The extra hole approaches the bearing floor from the back without
    # touching either the central passage or the new counterbore.
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-10, -10, -5), 20., 20., 10.).Shape()
    for r, end in [(1.8, 6.), (3., 0.)]:
        plate = BRepAlgoAPI_Cut(plate, _cylinder((0, 0, 0), (0, 0, 1), r, -6., end)).Shape()
    args = ({"bolt": ((0, 0, 0), (0, 0, 1))}, SimpleNamespace(cbore=(6., 5.), drill=3.6),
            1.9, 2., 2.05)
    assert _cut(plate, *args) is not None
    pocket = _cylinder((2.4, 0, 0), (0, 0, 1), .25, 3., 6.)
    assert _cut(BRepAlgoAPI_Cut(plate, pocket).Shape(), *args) is None
