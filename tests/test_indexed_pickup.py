import asyncio
import hashlib

import pytest

from cadmcp.indexed_landing import IndexedLanding
from cadmcp.indexed_pickup import IndexedPickup, bind_pickup, oriented_surface
from cadmcp.indexed_transfer import plan_indexed_transfer
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.indexed_landing import _frames
from test_guide_travel import box
from test_indexed_landing import _request
from test_pickup_reselection import request


def sample(tmp_path):
    route, land = _request(tmp_path)
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.step_access import _cylinder
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    def ref(name, solid):
        native = tmp_path/(name+".SLDPRT")
        native.write_bytes(name.encode())
        step = tmp_path/(name+".step")
        step.write_bytes(_roundtrip({name: solid})[1])
        return dict(native=str(native), native_sha256=hashlib.sha256(native.read_bytes()).hexdigest(),
                    step=str(step), sha256=hashlib.sha256(step.read_bytes()).hexdigest(), configuration="a")

    product = ref("cap", box(-10, -4, -4, 20, 4, 8))
    support = ref("base", box(-16, -10, 4, 32, 20, 5))
    stop = ref("side", box(-14, -6, -1, 2, 12, 5))
    seat = box(-18, 20, -8, 36, 6, 16)
    for x in (-6, 6):
        seat = BRepAlgoAPI_Cut(seat, _cylinder((x, 0., 0.), (0., 1., 0.), 1., 19., 27.)).Shape()
    surface = request()
    surface["travel_world_mm"] = [60, 0, 0]
    surface["vacuum"]["up_world"] = [0, 0, -1]
    surface["vacuum"]["payloads"]["cap"]["sha256"] = product["sha256"]
    surface["seat_trial"]["seat"] = ref("tool", seat)
    surface["products"]["cap"] = land["products"]["Bottle"] = product
    land["finish"]["fixed"]["stop"]["source"] = stop
    down = rotate_xyz(-90, 0, 0)
    for name, site, x in (("source", "start", 0), ("destination", "finish", 60)):
        head = surface[name]
        saved = matmul(land[site]["saved_mm"]["Bottle"], down)
        land[site]["saved_mm"]["Bottle"] = saved
        land[site]["fixed"]["plate"]["source"] = support
        held = matmul(translate(x, 0, -8), down)
        head["contact"].update(sha256=product["native_sha256"], held_world_mm=held,
                               target_world_mm=matmul(translate(x, 0, 0), saved))
        for c in head["cups"]:
            c["cup_world_mm"] = matmul(held, c["cup_world_mm"])
            c["sampled_gaps_mm"] = [.2]
        surface["seat_trial"][name+"_world_mm"] = held
    return route, land, dict(basis="trial", surface=surface, product_names=dict(Bottle="cap"))


def test_realignment_does_not_move_tools_or_reuse_saved_lip_samples(tmp_path):
    route, data, arg = sample(tmp_path)
    land, pickup = IndexedLanding(**data), IndexedPickup(**arg)
    offsets = bind_pickup(pickup, land)
    opt = plan_indexed_transfer(route)["candidates"][0]
    revised = oriented_surface(pickup, land, _frames(land, opt)[0], offsets)
    assert revised.destination.contact.target_world_mm != pickup.surface.destination.contact.target_world_mm
    assert revised.destination.cups[0].cup_world_mm == pickup.surface.destination.cups[0].cup_world_mm
    assert revised.destination.cups[0].sampled_gaps_mm == []
    assert pickup.surface.destination.cups[0].sampled_gaps_mm == [.2]


@pytest.mark.parametrize("bad, reason", [
    ("sha", "fingerprints"), ("lift", "lift differs"), ("target", "saved landing"),
    ("travel", "travel differ"), ("laterally", "common traverse"), ("mapping", "corresponding landing"),
])
def test_cross_station_mismatch(tmp_path, bad, reason):
    _, data, arg = sample(tmp_path)
    land, pickup = IndexedLanding(**data), IndexedPickup(**arg)
    if bad == "sha":
        land.products["Bottle"].sha256 = "7"*64
    if bad == "lift":
        land.lift_mm += .5
    if bad == "target":
        land.finish.saved_mm["Bottle"] = matmul(translate(.5, 0, 0), land.finish.saved_mm["Bottle"])
    if bad == "travel":
        pickup.surface.travel_world_mm = (59, 0, 0)
    if bad == "laterally":
        for cup in pickup.surface.destination.cups:
            cup.cup_world_mm = matmul(translate(0, 1, 0), cup.cup_world_mm)
    if bad == "mapping":
        pickup.product_names = dict(Other="cap")
    with pytest.raises(ValueError, match=reason):
        bind_pickup(pickup, land)


def test_mcp_recomputes_support_and_arm_at_second_pickup(tmp_path, monkeypatch):
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.policy import Policy

    route, land, pickup = sample(tmp_path)
    monkeypatch.setattr(server, "_svc", CadService(Policy(tmp_path/"ws", tmp_path/"out", read_allow=[tmp_path]), []))
    response = asyncio.run(server.mcp.call_tool("cad_plan_indexed_transfer",
        dict(request=route, landing=land, pickup=pickup))).structured_content
    assert response["ok"], response.get("error")
    result = response["pickup"]
    assert result["saved_rotation_deg"] == pytest.approx(180)
    assert result["feed_preserving_translation_trials"] == ["+X"]
    assert "recorded_lip_gap" in result["saved_issues"]
    assert result["rotation_axis_required"] is None and not result["production_release"]
    for item in result["trials"]:
        assert item["translation_rotation_deg"] < 1e-6
        assert "recorded_lip_gap" not in item["pickup_issues"]
        assert item["regrip"]["slide_world_mm"] == pytest.approx([-2., 0., 0.])
        assert item["regrip"]["mass"]["center_mm"][0] == pytest.approx(-2.)
        option = item["options"]["small"]
        assert "regrip_excluded" in option["checks"][0]["issues"]
        assert option["seat_trial"]["pitch_mm"] < 12
        assert len(option["checks"][option["local_trial_index"]]["regrip_ring"]) == 2


def test_offset_rebuild_keeps_first_plate_and_rechecks_residual(tmp_path, monkeypatch):
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.policy import Policy

    route, land, pickup = sample(tmp_path)
    pickup.update(offset_increment_mm=.3)
    pickup["surface"]["pitch_trials_mm"] = []
    monkeypatch.setattr(server, "_svc", CadService(Policy(tmp_path/"ws", tmp_path/"out", read_allow=[tmp_path]), []))
    response = asyncio.run(server.mcp.call_tool("cad_plan_indexed_transfer",
        dict(request=route, landing=land, pickup=pickup))).structured_content
    assert response["ok"], response.get("error")
    for item in response["pickup"]["trials"]:
        assert "no_common_pickup_seat" in item["issues"]
        assert not item["options"]["small"]["seat_trial"]
        offset = item["offset_trial"]
        assert offset["second_hole_shift_x_mm"] == pytest.approx(-2.1)
        assert offset["residual_world_mm"] == pytest.approx([.1, 0, 0])
        assert offset["second_center_mass"]["center_mm"][0] == pytest.approx(.1)
        trial = offset["options"]["small"]
        for first, other in zip(trial["seat_trial"]["new_holes_mm"],
                                trial["second_seat_trial"]["new_holes_mm"], strict=True):
            assert first[0]-other[0] == pytest.approx(2.1)
            assert first[1:] == pytest.approx(other[1:])
        assert not offset["downstream_position_verified"] and not offset["motion_authorized"]
