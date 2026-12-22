"""A free rigid path alone must not admit a transfer on the archived actuators."""
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import apply, identity, matmul, rotate_xyz, translate
from cadmcp.jaw_motion import RouteMechanism
from cadmcp.top_station import FeedStation, changed_target, proxy_scene, extraction
from cadmcp.top_transfer import FeedTurn, plan_feed
from test_jaw_motion import stages
from test_jaw_pickup import box
from test_top_transfer import setup


def station(**kw):
    return dict(basis="test", turn_limits_deg=[0, 0]) | kw


def change(**kw):
    return dict(basis="orient upstream", align_to_seat=True, shift_mm=[0, 0, 0]) | kw


def proxy():
    return dict(basis="local trial", file="plate.step", sha256="a"*64, drive_from_proxy_mm=identity())


def path(reg, motion=None, fixed=None, angle=180):
    moving = {"Product": box(0, -1, -1, 1, 2, 2), "Plate": box(3, -2, -.3, .5, 4, .6)}
    q = FeedTurn(**setup(station=reg))
    target = matmul(translate(0, 0, -40), rotate_xyz(angle, 0, 0))
    route = SimpleNamespace(destination=SimpleNamespace(drive_from_product_mm=target, datum_mm=(0, 0, 0)),
                            mechanism=RouteMechanism(**(motion or stages())), clearance_mm=.5,
                            error_mm=.3, checks_per_path=256)
    return plan_feed(q, route, identity(), translate(3, 0, 0), moving,
                     {"base": box(-3, -3, -3, 3.5, 6, 6), **(fixed or {})})


def test_absent_turn_axis_blocks_original_and_does_not_rewrite_it():
    r = path(station(change=change()))
    assert r["status"] == "blocked" and r["first_clear_level_mm"] == 3
    assert all(t["axis_review"]["issues"] == ["turn_out_of_range"] for t in r["trials"])
    alt = r["proposed_feed"]
    assert alt["status"] == "preseat_geometry_only" and not alt["motion_authorized"]
    assert r["nominal_turn_deg"] == 180 and alt["nominal_turn_deg"] == 0
    assert alt["first_within_limits_mm"] == 3
    assert alt["trials"][0]["axis_review"]["linear"]["axes"]["Z"]["offsets_mm"] == [40, 40, 0, 0]


def test_choose_reachable_half_turn_and_do_not_stop_at_unreachable_level():
    m = stages()
    m["axes"]["X"].update(control="indexed", holds_mm=[0, 2, 6])
    r = path(station(turn_limits_deg=[-180, 0]), motion=m)
    assert r["first_clear_level_mm"] == 3 and r["first_within_limits_mm"] == 6
    a, b = r["trials"]
    assert a["axis_review"]["issues"] == ["X:unsupported_hold"]
    assert b["turn_deg"] == -180 and b["station_status"] == "within_declared_limits"


def test_missing_evidence_and_out_of_range_are_different():
    r = path(station(turn_limits_deg=None))
    assert r["status"] == "unresolved" and r["trials"][0]["axis_review"]["missing"] == ["turn_limits"]
    assert path(station(turn_limits_deg=[0, 90]), angle=90)["status"] == "blocked"


def test_noncentral_datum_survives_reorientation():
    target = matmul(translate(.5, 5, 7), rotate_xyz(180, 0, 0))
    dest = SimpleNamespace(drive_from_product_mm=target, datum_mm=(1, 2, 3))
    initial = rotate_xyz(0, 90, 0)
    cfg = FeedStation(**station(change=change(shift_mm=[.1, .2, .3])))
    new = changed_target(cfg.change, dest, initial)
    assert apply(new, dest.datum_mm) == pytest.approx([1.6, 3.2, 4.3])
    assert new[0][:3] == initial[0][:3]


def test_source_overlap_and_sliding_contact_do_not_disappear_from_lift():
    reg = station(proxies={"nose": proxy()}, change=change(proxy_shifts_mm={"nose": [-.2, 0, 0]}))
    block = box(-1, -1, -41, 1.2, 2, 2)
    fixed = proxy_scene(FeedStation(**reg), {}, lambda _: block)
    r = path(reg, fixed=fixed)
    assert r["source_extraction"]["cases"]["nose"]["overlap_mm3"] == pytest.approx(.8)
    alt = r["proposed_feed"]
    assert alt["source_extraction"]["status"] == "no_nominal_overlap"
    assert not alt["source_extraction"]["clearance_verified"]
    assert alt["status"] == "blocked" and alt["first_clear_after_lift_mm"] == 3
    assert "first_clear_level_mm" not in alt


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
