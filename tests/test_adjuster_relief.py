import asyncio
import base64
import hashlib
import math

import pytest

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from test_adjuster_travel import inputs


def invoke(tool, **kw):
    return asyncio.run(server.mcp.call_tool(tool, kw)).structured_content


def test_adjuster_screening_is_available_from_mcp(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    r = invoke("cad_plan_adjuster_travel", request=inputs())
    assert r["ok"] and r["matching_codes"] == ["A"]
    assert not r["production_release"] and not r["purchase_authorized"] and not svc.sessions


@pytest.fixture
def site(tmp_path, monkeypatch, svc):
    pytest.importorskip("OCP")
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.socket_head import socket_head
    from test_module_board import _write

    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)
    cap = socket_head(10, 55, 16, 10, tip_chamfer=.5, head_chamfer=.5,
                      key_width=8, key_depth=5, key_point=2.5)
    screw = _write(tmp_path/"cap.step", cap)
    board = _write(tmp_path/"stock.step", _box(-20, 20, -80, 0, 0, 15))
    return dict(basis="synthetic assembly", board=board, float_mm=.3,
                screw=dict(part=screw, pose=matmul(translate(1., -12.15, -6.7), rotate_xyz(-90, 0, 0))),
                min_gap_mm=.2, allowance_mm=0., cutters_mm=[8., 12.], increment_mm=.5,
                min_floor_mm=10., min_web_mm=1.5, export_cutter_mm=12.)
