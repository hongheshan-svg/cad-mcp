import hashlib
import math

import pytest
from pydantic import ValidationError

from cadmcp.arc_adjustment import ArcAdjustment, screen_adjustment
import retired_entries as retired


def pin(angle, name="p", radius=50.):
    t = math.radians(angle)
    return dict(name=name, center_mm=[radius*math.cos(t), radius*math.sin(t)], max_diameter_mm=8.)


def pattern(*items, **changes):
    return ArcAdjustment(**(dict(basis="trial", pivot_mm=[0, 0], pins=list(items),
                                 allowance_mm=.2, required_deg=(-10., 10.)) | changes))


def slot(angle=0., **changes):
    return dict(center_mm=[0., 0.], radius_mm=50., width_mm=10., through=True,
                start_deg=angle-10, end_deg=angle+10) | changes


def test_signed_shared_interval_and_wrap():
    q = pattern(pin(-179., "a"), pin(89., "b"))
    r = screen_adjustment(q, [slot(180.), slot(90.)])
    delta = math.degrees(2*math.asin(.79999/100))
    assert r["common_deg"] == pytest.approx([-9-delta, 9+delta])
    assert r["issues"] == [dict(reason="insufficient_common_travel")]
    assert r["lower_limit_pin"] == "b" and r["upper_limit_pin"] == "a"
    r = screen_adjustment(pattern(pin(-180.), pin(90., "q")), [slot(180.), slot(90.)])
    assert r["required_interval_covered"] and not r["motion_authorized"]


def test_eccentricity_and_radial_mismatch_spend_same_budget():
    s = slot(center_mm=[.15, .2])
    q = pattern(pin(0., radius=50.5))
    row = screen_adjustment(q, [s])["rows"][0]["candidates"][0]
    assert row["radial_margin_mm"] == pytest.approx(.04999)
    assert math.dist([50., 0.], pin(row["cap_extension_deg"], radius=50.5)["center_mm"]) == pytest.approx(.54999)
    assert not screen_adjustment(pattern(pin(0., radius=50.55)), [s])["required_interval_covered"]


@pytest.mark.parametrize("pins,slots,reason", [
    ([pin(0.)], [slot(), slot()], "ambiguous"),
    ([pin(0.), pin(1., "q")], [slot()], "shared_slot"),
    ([pin(90.)], [slot()], "zero_pose_unproven"),
    ([pin(0.)], [slot(through=False)], "zero_pose_unproven"),
    ([pin(0.)], [slot(width_mm=8.4)], "zero_pose_unproven")])
def test_unknown_binding_or_no_budget(pins, slots, reason):
    r = screen_adjustment(pattern(*pins), slots)
    assert not r["required_interval_covered"] and r["common_deg"] is None
    assert r["issues"][0]["reason"] == reason


@pytest.mark.parametrize("args", [dict(pins=[pin(0.), pin(30.)]), dict(pins=[pin(0., radius=0.)]),
                                  dict(required_deg=[1., 2.]), dict(allowance_mm=0.)])
def test_bad_inputs(args):
    with pytest.raises(ValidationError):
        pattern(pin(0.), **args)


def test_gateway_binds_bytes_and_angle(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from test_arc_slot import plate, cut, tool
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.learn.step_pair import _write_step
    from cadmcp.policy import Policy

    model = tmp_path/"plate.step"
    data = _write_step(cut(plate(), tool()))
    model.write_bytes(data)
    monkeypatch.setattr(server, "_svc", CadService(Policy(tmp_path, tmp_path/"hold"), []))
    assert not retired.cad_inspect_arc_slots(str(model), "a"*64)["ok"]
    result = retired.cad_inspect_arc_slots(str(model), hashlib.sha256(data).hexdigest(), "Z")
    assert result["ok"] and len(result["slots"]) == 1
    assert result["slots"][0]["sweep_deg"] == pytest.approx(50.)
