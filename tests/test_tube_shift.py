import asyncio
import hashlib

import pytest

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import identity, translate
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.step_pair import _bounds
from cadmcp.learn.tube_member import replay
from cadmcp.rules import check_part
from cadmcp.tube_shift import TubeShift, search
from test_tube_member import member


def request(**update):
    args = dict(tube=dict(source=dict(file="a.step", sha256="a"*64), name="Trial", part_no="T3",
                          title="Tube", basis="trial", material="Q235", overrun_mm=.5),
                groups=["A", "B"], min_bend_mm=4, min_web_mm=4, min_end_mm=4,
                allowance_mm=0, pitch_mm=.5, max_steps=10)
    return TubeShift.model_validate({**args, **update})


def pair():
    s = member()
    for h in s.features[1:3]:
        h.positions = [(18.5, 75)]
    return resolve_part(s)


def test_route():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    route = plan_workflow([], Library.default(), activities=["tube-shift"])
    assert "frame#矩形管孔组横移" in route["topics"]
    assert route["activities"]["suggested_tools"] == ["cad_rebuild_tube_member", "cad_plan_tube_shift"]


def test_bend_not_outer_edge_and_coaxial_pair():
    p = pair()
    rows = [r for r in check_part(p) if "bend_mm" in r]
    assert len(rows) == 2 and all(r["bend_mm"] == 1.5 and r["rule"] == "R002" for r in rows)
    r = search(p, request())
    assert r["shift_mm"] == -2.5 and r["permitted_step_ranges"] == [[-10, -5]]
    assert search(p, request(allowance_mm=.01))["shift_mm"] == -3
    assert {b["reason"] for b in search(p, request(groups=["B"]))["blockers"]} == {
        "fixed_bend", "split_coaxial_pair"}
    assert search(p, request(max_steps=4))["shift_mm"] is None
    assert search(p, request(min_end_mm=72))["blockers"][0]["reason"] == "end"
    with pytest.raises(ValueError, match="common transverse"):
        search(p, request(groups=["A", "C"]))


def test_linked_edge_can_prevent_otherwise_valid_shift():
    e = dict(name="Flange", basis="trial", gap_mm=6, minimum_mm=3.5, loss_mm=0, increases_with="positive")
    r = search(pair(), request(linked_edges=[e]))
    assert r["permitted_step_ranges"] == [[-5, -5]]
    assert r["linked_edges"][0]["trial_mm"] == 3.5
    e["loss_mm"] = .001
    assert search(pair(), request(linked_edges=[e]))["blockers"][0]["reason"] == "linked_edge_conflict"
    e["increases_with"] = "negative"
    assert search(pair(), request(linked_edges=[e]))["linked_edges"][0]["trial_mm"] == 8.5


def test_disjoint_grid_ranges_with_oblique_neighbor():
    s = member()
    s.features[1].positions = [(0, 95)]
    s.features[2].face = "back"
    s.features[2].positions = [(0, 85)]
    p = resolve_part(s)
    for group in ("A", "B"):
        r = search(p, request(groups=[group], max_steps=32))
        assert r["permitted_step_ranges"] == [[-32, -14], [14, 32]]
        assert r["shift_mm"] == -7
        assert search(p, request(groups=[group], max_steps=13))["blockers"][0]["reason"] == "neighbor_web"
    assert search(p, request())["blockers"][0]["reason"] == "invariant_web"
    assert search(p, request(min_web_mm=2))["shift_mm"] == 0
    assert search(p, request(min_web_mm=2, allowance_mm=.001))["shift_mm"] is None


def test_joint_deficit_is_diagnostic_only():
    edge = dict(name="Guide", basis="measured", gap_mm=4.2634, minimum_mm=3.5, loss_mm=0,
                increases_with="positive")
    r = search(pair(), request(min_bend_mm=3.5, pitch_mm=.1, max_steps=40, linked_edges=[edge]))
    assert r["shift_mm"] is None and not r["permitted_step_ranges"]
    c = r["edge_conflict"]
    assert c["continuous_deficit_mm"] == pytest.approx(1.2366)
    assert c["diagnostic_grid_shift_mm"] == pytest.approx(-1.4)
    assert c["worst_edge_shortfall_mm"] == pytest.approx(.6366)


def test_installed_mcp_detects_equal_volume_shift_and_fixed_pin(svc, monkeypatch):
    pytest.importorskip("OCP")
    from cadmcp.learn.step_access import _cylinder

    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("TubeTrial")

    def write(name, objects):
        _, data = _roundtrip(objects)
        path = svc._session().work/(name+".step")
        path.write_bytes(data)
        return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())

    shape = replay(pair())
    pin = _cylinder((18.5, 20., 75.), (0., -1., 0.), 3.5, -2., 6.)
    objects = dict(beam=shape, pin=pin)
    scene = dict(scene=write("scene", objects), members={
        key: dict(path=key, body=key, configuration="trial", source=key, pose=identity()[:3], bounds_mm=_bounds(s))
        for key, s in objects.items()})
    req = request(groups=["Wall01", "Wall02"]).model_dump(mode="json")
    req["tube"]["source"] = write("tube", dict(beam=shape))
    req["installed"] = dict(assembly=scene, member="beam", world_from_tube=identity()[:3])

    def call():
        return asyncio.run(server.mcp.call_tool("cad_plan_tube_shift", dict(request=req))).structured_content

    r = call()
    assert r["ok"] and r["status"] == "interference"
    assert r["screen"]["shift_mm"] == -2.5
    row, = r["installation"]["overlaps"]
    assert row["before_mm3"] == 0 and row["after_mm3"] > 0 and row["other"] == "pin"
    assert not r["strength_verified"] and not r["assembly_verified"] and not r["production_release"]
    trial = r["trial"]
    assert trial["residual"]["same_solid"] and not trial["difference"]["same_solid"]
    assert abs(trial["difference"]["volume_delta_mm3"]) < 1e-5
    assert len(trial["step_change"]["edits"]) == 4
    assert [h["bend_mm"] for h in trial["clearances"][:2]] == [4, 4]
    req["installed"]["world_from_tube"] = translate(1, 0, 0)[:3]
    assert not call()["ok"]
    req.pop("installed")
    req["max_steps"] = 4
    r = call()
    assert r["status"] == "no_layout" and r["trial"] is None
    req["min_bend_mm"] = 1
    assert call()["status"] == "unchanged"
