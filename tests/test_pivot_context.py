import asyncio
import hashlib

import pytest

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.step_pair import _bounds, _mounted
from test_guide_travel import box


def test_context_route():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    route = plan_workflow([], Library.default(), activities=["pivot-context"])
    assert "motion#局部改型与外围固定件" in route["topics"]
    assert route["activities"]["suggested_tools"] == ["cad_check_pivot_sweep", "cad_check_pivot_context"]


@pytest.fixture
def context(svc, monkeypatch):
    pytest.importorskip("OCP")
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Context")

    def write(name, parts):
        _, data = _roundtrip(parts)
        path = svc._session().work/(name+".step")
        path.write_bytes(data)
        return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())

    def make(obstacle, *, same_bounds=False):
        moving = box(9, -1, 0, 2, 2, 2)
        base = box(-4, 0, 0, 2, 2, 2)
        original = dict(base=base, arm=moving)
        revised = dict(arm=moving, base=box(-4, 0, 0, 2, 2, 3))
        if same_bounds:
            from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
            from cadmcp.learn.channel_export import _solid

            base = _solid(BRepAlgoAPI_Cut(base, box(-4.5, .5, -1, 1, 1, 4)).Shape())
        host = {k: _mounted(s, translate(-25, 0, 0)[:3]) for k, s in
                dict(arm=moving, outside=obstacle, base=base).items()}
        return dict(host=write("Host", host), world_from_host=translate(25, 0, 0)[:3], host_count=3,
                    original=write("Original", original), original_bounds_mm={k: _bounds(v) for k, v in original.items()},
                    motion=dict(scene=write("Revised", revised), basis="trial", axis="Z",
                                bounds_mm={k: _bounds(v) for k, v in revised.items()},
                                groups=[dict(name="door", members=["arm"], turn_deg=90, pivot_mm=[0, 0, 0])],
                                clearance_mm=.2, loss_mm=.1))
    return make


def call(request):
    result = asyncio.run(server.mcp.call_tool("cad_check_pivot_context", dict(request=request)))
    return result.structured_content


def test_swings_past_a_hidden_external_obstacle(context):
    result = call(context(box(6, 6, 0, 2, 2, 2)))
    assert result["ok"] and result["status"] == "hold"
    assert result["solids"]["static"] == {"box_clear": 2}
    assert result["matched_originals"] == 2 and result["solids"]["swing"] == {"box_clear": 0, "collision": 1}
    hit, = result["detailed_neighbors"]
    row, = hit["moving"]
    assert row["member"] == "arm" and row["witness"]["overlap_mm3"] > 0
    assert row["witness"]["degrees"]["door"] == 45
    assert not result["production_release"] and not result["motion_authorized"]


def test_stationary_change_can_hit_a_host_neighbor(context):
    result = call(context(box(-4, 0, 2.5, 2, 2, 1)))
    hit, = result["detailed_neighbors"]
    row, = hit["static"]
    assert row["member"] == "base" and row["before"]["gap_mm"] == pytest.approx(.5)
    assert row["after"]["overlap_mm3"] == pytest.approx(2)
    assert result["solids"]["swing_pairs"] == 1 and result["solids"]["static_pairs"] == 2


def test_uncertain_envelope_is_not_a_confirmed_solid_collision(context):
    req = context(box(60, 60, 0, 1, 1, 1))
    clear = call(req)
    assert clear["status"] == "external_clear" and clear["internal_verified"] is False
    req["keepouts"] = {"Box": dict(basis="display only", bounds_mm=[[6, 6, 0], [8, 8, 2]])}
    result = call(req)
    assert result["status"] == "hold" and result["solids"] == clear["solids"]
    assert result["keepouts"]["swing"]["envelope_hit"] == 1
    hit, = result["detailed_neighbors"]
    assert hit["kind"] == "envelope" and hit["label"] == "Box"


def test_binding_rejects_wrong_shape_in_same_box_and_changed_digest(context):
    req = context(box(50, 50, 0, 2, 2, 2), same_bounds=True)
    assert "matching original" in call(req)["error"]["message"]
    req["original"]["sha256"] = "0"*64
    assert not call(req)["ok"]
