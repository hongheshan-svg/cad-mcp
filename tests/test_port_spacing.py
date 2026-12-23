"""Access order, registration and layout coupon tests."""
import asyncio
import math

import pytest

from cadmcp.ir.assembly_resolve import identity, rotate_xyz, translate
from test_module_board import _write
from test_port_seat import pair

pytest.importorskip("OCP")


@pytest.mark.parametrize("axis, angles", [("+X", (0, 90, 0)), ("-X", (0, -90, 0)),
                                          ("+Y", (-90, 0, 0)), ("-Y", (90, 0, 0)),
                                          ("+Z", (0, 0, 0)), ("-Z", (180, 0, 0))])
def test_registration_across_axis_directions(tmp_path, monkeypatch, svc, axis, angles):
    _, check = pair(tmp_path, monkeypatch, svc)
    pose = rotate_xyz(*angles)
    center = [-1., 23., -44.]
    for i, value in enumerate(center):
        pose[i][3] = value
    r = check(center_mm=center, outward=axis, host_pose=pose, fitting_pose=pose)
    assert r["ok"] and not r["conical_entry"]
    assert r["shoulder_mm2"] == pytest.approx(math.pi*(16-6.25))
    assert r["tip_depth_mm"] == pytest.approx(5.)


def template():
    return dict(pitch_mm=14., part_no="TEST-ROW", material="AL6061", revision="T1",
                end_margin_mm=12., width_mm=24., thickness_mm=5., treatment="去毛刺", marking_diameter_mm=4.)
