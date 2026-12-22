import asyncio
import base64
import gzip
from hashlib import sha256
import math

import pytest
from pydantic import ValidationError

from cadmcp.socket_drive import HexProbe, SocketStudy, drive_window
from cadmcp.learn.flange_fastening import read_sample, socket_check
from test_flange_fastening import sample


def probe(angle=0., **changes):
    values = dict(flats_mm=7.8, insertion_mm=4, minimum_straight_mm=3,
                  radial_loss_mm=.02, max_side_gap_mm=.1,
                  tolerance=dict(tool_flats_pm_mm=.01, socket_flats_pm_mm=.01, clock_error_deg=angle))
    return HexProbe(**dict(values, **changes))


def test_window_extremes_and_rotation():
    m = dict(socket_flats_mm=7.9, trim_error_mm=0.)
    w = drive_window(probe(), m)
    assert w["lower_mm"] == pytest.approx(7.76)
    assert w["upper_exclusive_mm"] == pytest.approx(7.84)
    assert w["side_gap_max_mm"] == pytest.approx(.08)
    assert w["radial_margin_mm"] == pytest.approx(.02)
    assert 0 < w["contact_angle_deg"] < w["model_contact_angle_deg"] < 2
    assert drive_window(probe(flats_mm=8), m)["contact_angle_deg"] == 0
    assert drive_window(probe(flats_mm=4), m)["contact_angle_deg"] is None
    v = drive_window(probe(30), m)
    assert not v["nonempty"]
    assert v["upper_exclusive_mm"] == pytest.approx(3.925*math.sqrt(3)-.01)
    with pytest.raises(ValidationError):
        probe(30.01)
    with pytest.raises(ValidationError):
        probe(flats_mm=.01)
    with pytest.raises(ValueError, match="socket tolerance"):
        drive_window(probe(), dict(m, socket_flats_mm=.009))


def test_rotation_hits_on_a_nominally_clear_screw():
    body, m = read_sample(sample())
    aligned = socket_check(probe(), body, m)
    assert not aligned["issues"] and not aligned["shifted_overlap_mm3"]
    rotated = socket_check(probe(2), body, m)
    assert not rotated["overlap_mm3"] and rotated["shifted_overlap_mm3"] > 0
    assert "shifted_key_interference" in rotated["issues"]
    assert "key_flats" in rotated["issues"]
    assert not rotated["window"]["nonempty"]
    theta = aligned["window"]["model_contact_angle_deg"]
    assert not socket_check(probe(theta-.1), body, m)["shifted_overlap_mm3"]
    assert socket_check(probe(theta+.1), body, m)["shifted_overlap_mm3"] > 0


def test_gateway_readback_and_unreadable_source(tmp_path, svc):
    from cadmcp.gateway.server import init
    from cadmcp.learn.step_leaf import _measure

    api = init(svc)
    ws = tmp_path/"ws"
    ws.mkdir(exist_ok=True)
    def source(code, data):
        path = ws/(code+".step")
        path.write_bytes(data)
        return dict(code=code, source=dict(file=str(path), sha256=sha256(data).hexdigest()))

    a, b = source("A", sample()), source("B", sample(25))
    study = SocketStudy(basis="synthetic", samples=[a, b], key=probe(2), inspect_code="A")
    with pytest.raises(ValidationError, match="duplicate socket source"):
        SocketStudy(basis="synthetic", samples=[a, dict(a, code="C")], key=probe())
    with pytest.raises(ValidationError, match="explicit drive"):
        SocketStudy(basis="synthetic", samples=[b], key=probe(tolerance=None))

    async def run():
        tool = "cad_check_socket_drive"
        plan = (await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["socket-drive"]))).structured_content
        assert tool in plan["activities"]["suggested_tools"]
        assert tool in str((await api.call_tool("cad_get_workflow", dict(topics=plan["topics"]))).structured_content)
        args = dict(request=study.model_dump(mode="json"))
        out = (await api.call_tool(tool, args)).structured_content
        assert out["issues"] == ["probe_rejected", "no_common_width"]
        assert not out["purchase_authorized"] and not out["production_release"]
        d = out["diagnostic"]
        step = gzip.decompress(base64.b64decode(d["step_gzip_base64"]))
        assert sha256(step).hexdigest() == d["sha256"]
        assert d["readback_overlap_mm3"] == pytest.approx(out["results"][0]["shifted_overlap_mm3"], abs=1e-6)
        _measure(2, step)
        args["request"]["samples"][1] = source("B", b"not a step")
        invalid = (await api.call_tool(tool, args)).structured_content
        assert "error" in invalid or (not invalid["common_width"] and "unverified_shape" in invalid["issues"])
        (ws/"A.step").write_bytes(b"changed")
        assert "error" in (await api.call_tool(tool, args)).structured_content

    asyncio.run(run())
