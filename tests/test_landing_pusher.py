import asyncio
import hashlib

import pytest

from cadmcp.indexed_landing import IndexedLanding
from cadmcp.ir.assembly_resolve import identity
from cadmcp.learn.landing_pusher import _approach
from test_guide_travel import box
from test_indexed_landing import _request


def _probe(tmp_path, monkeypatch, *, blocker=False):
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.policy import Policy

    route, spec = _request(tmp_path)
    route["start_options"] = ["+X"]
    monkeypatch.setattr(server, "_svc", CadService(Policy(tmp_path/"ws", tmp_path/"out", read_allow=[tmp_path]), []))

    def part(name, shape):
        step = tmp_path/(name+".step")
        native = tmp_path/(name+".SLDPRT")
        native.write_bytes(name.encode())
        step.write_bytes(_roundtrip({name: shape})[1])
        return dict(source=dict(native=str(native), native_sha256=hashlib.sha256(native.read_bytes()).hexdigest(),
                                configuration="test", step=str(step), sha256=hashlib.sha256(step.read_bytes()).hexdigest()),
                    pose_mm=identity())

    spec["pusher"] = dict(basis="test", stroke_mm=9, probe_mm=.002, component="Bottle", pad="tip", parts=dict(
        tip=part("tip", box(7, -1, 1, 1, 2, 1)), sleeve=part("sleeve", box(9, -1, .5, 1, 5, 2))))
    if blocker:
        spec["finish"]["fixed"]["pin"] = part("pin", box(5, 3, 1, 1, .5, 1))

    def run():
        args = dict(request=route, landing=spec)
        return asyncio.run(server.mcp.call_tool("cad_plan_indexed_transfer", args)).structured_content
    return spec, run


def test_follow_then_overtravel_detects_housing(tmp_path, monkeypatch):
    spec, run = _probe(tmp_path, monkeypatch)
    result = run()
    assert result["ok"], result
    t = result["landing"]["trials"][0]
    r = t["pusher"]
    assert r["pad_approach"]["travel_mm"] == pytest.approx(4)
    assert r["stop_stroke_mm"] == pytest.approx(6)
    assert r["follow_mm"] == pytest.approx(2)
    hit, = [p for p in r["paths"] if p["check"]["status"] == "near"]
    assert hit["member"] == "sleeve" and hit["at_stroke_mm"] == pytest.approx(8)
    assert hit["from_stop_mm"] == pytest.approx(2)
    assert "other_contact_after_stop" in t["issues"] and "other_overlap_at_limit" in r["issues"]
    assert max(s["overlap_mm3"] for s in r["at_stop"]) == 0
    assert t["diagnostic"]["pusher"]["local_pairs_rechecked"]
    bracket, = t["diagnostic"]["pusher"]["brackets"]
    assert bracket["status"] == "gap_then_overlap"
    before, after = bracket["samples"]
    assert before["gap_mm"] == pytest.approx(.002001)
    assert after["overlap_mm3"] > 0
    assert not r["seal_verified"] and not r["production_release"] and not r["motion_authorized"]
    spec["pusher"]["parts"]["sleeve"]["source"]["sha256"] = "f"*64
    assert not run()["ok"]


def test_stationary_obstruction_cannot_follow_product(tmp_path, monkeypatch):
    spec, run = _probe(tmp_path, monkeypatch, blocker=True)
    t = run()["landing"]["trials"][0]
    pin, = [p for p in t["pusher"]["paths"] if p["obstacle"] == "finish/pin" and p["member"] == "sleeve"]
    assert pin["at_stroke_mm"] == pytest.approx(3)
    check, = [b for b in t["diagnostic"]["pusher"]["brackets"] if b["obstacle"] == "finish/pin"]
    assert check["status"] == "gap_then_overlap"
    assert "other_contact_before_or_at_stop" in t["issues"]
    assert not t["motion_authorized"]


@pytest.mark.parametrize("limit,issue", [(3, "pad_approach_unresolved"), (5, "stroke_short_of_stop")])
def test_no_export_when_pusher_cannot_seat(tmp_path, monkeypatch, limit, issue):
    spec, run = _probe(tmp_path, monkeypatch)
    spec["pusher"]["stroke_mm"] = limit
    t = run()["landing"]["trials"][0]
    assert issue in t["issues"] and "diagnostic" not in t


def test_require_stop_and_unique_keys(tmp_path, monkeypatch):
    spec, _ = _probe(tmp_path, monkeypatch)
    spec["export_step"] = False
    with pytest.raises(ValueError, match="STEP readback"):
        IndexedLanding(**spec)
    spec["export_step"] = True
    stop = spec.pop("slide")
    with pytest.raises(ValueError, match="seating stop"):
        IndexedLanding(**spec)
    spec["slide"] = stop
    spec["pusher"]["parts"]["plate"] = spec["pusher"]["parts"].pop("sleeve")
    with pytest.raises(ValueError, match="distinct"):
        IndexedLanding(**spec)


def test_conservative_search_does_not_skip_thin_crossing():
    pytest.importorskip("OCP")
    a, b = box(-3, 0, 0, .01, 1, 1), box(0, .3, 0, .01, 1, 1)
    axis = (1., 0., 0.)
    assert _approach(a, b, axis, 6, 1)["status"] == "unresolved"
    sample = _approach(a, b, axis, 6, 50)
    assert sample["status"] == "near" and sample["travel_mm"] == pytest.approx(2.99)


def test_readback_must_preserve_limit_interference(tmp_path, monkeypatch):
    from cadmcp.learn import indexed_landing

    _, run = _probe(tmp_path, monkeypatch)
    scene = indexed_landing._scene

    def changed(*args):
        shapes, report = scene(*args)
        shapes["sleeve"] = indexed_landing._move(shapes["sleeve"], (.2, 0, 0))
        return shapes, report

    monkeypatch.setattr(indexed_landing, "_scene", changed)
    result = run()
    assert not result["ok"] and "pusher clearance" in str(result)


def test_unresolved_grazing_path_is_not_clear(tmp_path, monkeypatch):
    spec, run = _probe(tmp_path, monkeypatch, blocker=True)
    spec["curve_budget"] = 2
    # Tilt the pin so only its bounding box intersects the swept sleeve.
    from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
    spec["finish"]["fixed"]["pin"]["pose_mm"] = matmul(
        translate(0, 4.4, 2.5), matmul(rotate_xyz(45, 0, 0), translate(0, -3.25, -1.5)))
    t = run()["landing"]["trials"][0]
    assert "other_path_unresolved" in t["issues"]
    assert not t["motion_authorized"]


def test_probe_cannot_count_follow_motion_as_penetration(tmp_path, monkeypatch):
    spec, run = _probe(tmp_path, monkeypatch)
    # Both faces approach together. The second sample lies inside the follow interval.
    spec["pusher"]["parts"]["sleeve"]["pose_mm"][0][3] = -2
    trial = run()["landing"]["trials"][0]
    check, = trial["diagnostic"]["pusher"]["brackets"]
    assert check["status"] == "not_confirmed"
    assert check["samples"][1]["overlap_mm3"] == 0
    assert "other_contact_before_or_at_stop" in trial["issues"]


def test_probe_never_exceeds_trial_stroke(tmp_path, monkeypatch):
    spec, run = _probe(tmp_path, monkeypatch)
    spec["pusher"]["stroke_mm"] = 8.001
    trial = run()["landing"]["trials"][0]
    check, = trial["diagnostic"]["pusher"]["brackets"]
    assert check["status"] == "outside_stroke" and "samples" not in check
