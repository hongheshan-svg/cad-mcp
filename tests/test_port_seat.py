import asyncio
import math

import pytest

from cadmcp.ir.assembly_resolve import identity, rotate_xyz, translate
from cadmcp.port_seat import PortSeat
from test_guide_travel import box
from test_module_board import _write

pytest.importorskip("OCP")


def pair(tmp_path, monkeypatch, svc, *, clip=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from cadmcp.gateway import server
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.step_access import _cylinder

    def cyl(r, z0, z1, x=0.):
        return _cylinder((x, 0., 0.), (0., 0., 1.), r, z0, z1)

    host = BRepAlgoAPI_Cut(box(-8, -8, -8, 16, 16, 8), cyl(2., -10, 1)).Shape()
    host = BRepAlgoAPI_Cut(host, cyl(.75, -9, 1, 4.)).Shape()
    shoulder = cyl(4., 0, 3)
    if clip:
        shoulder = BRepAlgoAPI_Cut(shoulder, box(-5, 3., -1, 10, 3, 5)).Shape()
    fitting = BRepAlgoAPI_Fuse(shoulder, cyl(2.5, -5., .1)).Shape()
    q = dict(host=_write(tmp_path/"base.step", _solid(host)), host_pose=identity(),
             fitting=_write(tmp_path/"elbow.step", _solid(fitting)), fitting_pose=identity(),
             center_mm=[0., 0., 0.], outward="+Z", nominal_diameter_mm=5., basis="nominal registration")
    svc.policy.read_allow.append(tmp_path)
    monkeypatch.setattr(server, "_svc", svc)

    def check(**args):
        return asyncio.run(server.mcp.call_tool("cad_check_port_seat",
                                                 {"request": dict(q, **args)})).structured_content
    return q, check


def test_clipped_shoulder_and_missing_port_support(tmp_path, monkeypatch, svc):
    q, run = pair(tmp_path, monkeypatch, svc, clip=True)
    result = run()
    assert result["ok"], result
    assert result["shoulder_mm2"] < math.pi*(4**2-2.5**2)
    assert 0 < result["unsupported_mm2"] < 2
    assert "partial_support" in result["issues"] and not result["production_release"]
    assert result["outside_nominal_mm3"] == 0 and result["overlap_mm3"] > 0
    raised = run(fitting_pose=translate(0, 0, 1.25))
    assert raised["projected_mm2"] == pytest.approx(result["actual_contact_mm2"])
    assert raised["shoulder_gap_mm"] == pytest.approx(1.25)
    assert raised["tip_depth_mm"] == pytest.approx(3.75)
    assert raised["actual_contact_mm2"] == 0 and "shoulder_gap" in raised["issues"]
    below = run(fitting_pose=translate(0, 0, -.1))
    assert "shoulder_below_plane" in below["issues"] and below["outside_nominal_mm3"] > 0
    assert not run(nominal_diameter_mm=6.)["ok"]
    assert not run(fitting_pose=translate(.01, 0, 0))["ok"]
    assert not run(host=dict(q["host"], sha256="0"*64))["ok"]
    with pytest.raises(ValueError):
        PortSeat(**dict(q, host_pose=[[1, 0, 0, 1]]*4))


def test_port_selection_in_rotated_station(tmp_path, monkeypatch, svc):
    _, run = pair(tmp_path, monkeypatch, svc)
    pose = rotate_xyz(90., 0., 0.)
    pose[1][3] = -60.
    result = run(host_pose=pose, fitting_pose=pose, center_mm=[0., -60., 0.], outward="-Y")
    assert result["ok"] and result["tip_depth_mm"] == pytest.approx(5.)
    assert result["shoulder_mm2"] == pytest.approx(math.pi*(4**2-2.5**2))


def test_continuous_obstruction_must_cover_whole_insertion(tmp_path, monkeypatch, svc):
    _, run = pair(tmp_path, monkeypatch, svc)
    neighbor = _write(tmp_path/"neighbor.step", box(-1., -1., .5, 2., 2., 1.))
    def at(z, loss=0.):
        return dict(part=neighbor, pose=translate(0., 0., z), angle_deg=90., error_mm=loss)
    out = run(neighbors={"solid": at(0), "partial": at(5.), "uncertain": at(0., 1.1)})
    checks = out["neighbors"]
    assert "blocked_orientation" in out["issues"]
    assert checks["solid"]["status"] == "blocked"
    assert checks["solid"]["tested_depth_mm"] == pytest.approx([0, 5])
    assert checks["partial"]["status"] == checks["uncertain"]["status"] == "inconclusive"
    assert not out["motion_authorized"]
