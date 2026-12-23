"""A free rigid path alone must not admit a transfer on the archived actuators."""
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import apply, identity, matmul, rotate_xyz, translate
from cadmcp.jaw_motion import RouteMechanism
from cadmcp.top_station import FeedStation, changed_target, proxy_scene, extraction
from test_jaw_motion import stages
from test_jaw_pickup import box
from test_top_transfer import setup


def station(**kw):
    return dict(basis="test", turn_limits_deg=[0, 0]) | kw


def change(**kw):
    return dict(basis="orient upstream", align_to_seat=True, shift_mm=[0, 0, 0]) | kw


def proxy():
    return dict(basis="local trial", file="plate.step", sha256="a"*64, drive_from_proxy_mm=identity())


def test_noncentral_datum_survives_reorientation():
    target = matmul(translate(.5, 5, 7), rotate_xyz(180, 0, 0))
    dest = SimpleNamespace(drive_from_product_mm=target, datum_mm=(1, 2, 3))
    initial = rotate_xyz(0, 90, 0)
    cfg = FeedStation(**station(change=change(shift_mm=[.1, .2, .3])))
    new = changed_target(cfg.change, dest, initial)
    assert apply(new, dest.datum_mm) == pytest.approx([1.6, 3.2, 4.3])
    assert new[0][:3] == initial[0][:3]


def test_intermediate_contact_of_fixture_cannot_pass_with_clear_endpoints():
    cfg = FeedStation(**station(proxies={"x": proxy()}))
    r = extraction(box(0, 0, 0, 1, 1, 1), {"proxy:x": box(2, 0, 0, 1, 1, 1)}, cfg, 5)
    assert r["cases"]["x"]["at"] == "sweep" and r["status"] == "overlap"
    with pytest.raises(ValueError, match="distinct"):
        proxy_scene(cfg, {"proxy:x": None}, lambda _: None)
    with pytest.raises(ValueError, match="loader"):
        proxy_scene(cfg, {}, None)


@pytest.mark.parametrize("options", [station(turn_limits_deg=[1, 180]), station(turn_limits_deg=[-180, -1]),
                                     station(change=change(proxy_shifts_mm={"base": [0, 0, 1]})),
                                     station(proxies={"a": dict(proxy(), sha256="bad")})])
def test_invalid_station_rejected(options):
    with pytest.raises(ValidationError):
        FeedStation(**options)
