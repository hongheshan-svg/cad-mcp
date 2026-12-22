import asyncio
import json
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway import server
from cadmcp.ir import AssemblySpec, DrawingSpec
from cadmcp.ir.assembly_resolve import translate
from cadmcp.translation_cycle import plan_translation_cycle


def example(tmp_path, origins, end, gap=.25):
    root = tmp_path/"assembly.SLDASM"
    root.write_bytes(b"assembly")
    files = {str(root): _sha256(root)}
    nodes = [dict(path=[], definition=str(root)+"|run")]
    locations, boxes = [], {}
    for name, xyz in origins.items():
        f = tmp_path/(name+".SLDPRT")
        f.write_bytes(name.encode())
        files[str(f)] = _sha256(f)
        nodes.append(dict(path=[name], definition=str(f)+"|part"))
        locations.append(dict(nodes[-1], matrix_mm=translate(*xyz)))
        boxes[name] = [[*xyz, *(x+1 for x in xyz)]]
    snap = dict(ok=True, file=str(root), configuration="run", suppressed=[], native=nodes,
                locations=locations, native_sha256=files, part_bounds_mm=boxes)
    capture = tmp_path/"structure.json"
    capture.write_text(json.dumps(snap), encoding="utf-8")
    req = dict(basis="nominal", configuration="run", structure=str(capture), structure_sha256=_sha256(capture),
               assembly_sha256=files[str(root)], groups={k: [k] for k in origins},
               stages=[dict(name="move", end_mm=end)], clearance_mm=gap)
    return req, snap


def stage(req, snap):
    return plan_translation_cycle(req, snap)["stages"]["move"]


def test_diagonal_hidden_collision_and_complete_axis_route(tmp_path):
    q, s = example(tmp_path, dict(Load=[0, 0, 0], Stop=[3, 0, 1], Block=[0, 0, 3]),
                   dict(Load=[10, 0, 4], Stop=[0]*3, Block=[0]*3))
    r = stage(q, s)
    hit, = r["issues"]
    assert not hit["start_below"] and not hit["end_below"]
    assert hit["synchronized_overlap_interval"] == [.2, .4]
    assert hit["witness_progress"] == [.3, .3]
    # Block wasn't hit on the diagonal, but must still prevent the Z-first detour.
    assert r["axis_routes"] == [] and r["proposed_batches"] is None
    s["part_bounds_mm"]["Block"] = [[-4, 0, 3, -3, 1, 4]]
    assert [a["axes"] for a in stage(q, s)["axis_routes"]] == ["ZX"]


def test_crossing_at_different_progress_and_precedence(tmp_path):
    q, s = example(tmp_path, dict(A=[0, 0, 0], B=[2, -8, 0]), dict(A=[10, 0, 0], B=[0, 10, 0]))
    r = stage(q, s)
    assert r["synchronized_clear"] and not r["independent_clear"]
    pair, = r["issues"]
    assert dict(zip(pair["groups"], pair["witness_progress"])) == {"A": .2, "B": .8}
    assert pair["first_then_second"] and pair["second_then_first"]
    assert r["proposed_batches"] == [["A"], ["B"]]
    # A ends on B's through path, so B must move first.
    q["stages"][0]["end_mm"]["A"][0] = 2
    assert stage(q, s)["proposed_batches"] == [["B"], ["A"]]


def test_reversing_order_cycle_and_clearance_equality(tmp_path):
    q, s = example(tmp_path, dict(A=[0, 0, 0], B=[2, 0, 0], C=[2, 2, 0]),
                   dict(A=[2, 0, 0], B=[0, 2, 0], C=[-2, -2, 0]))
    assert stage(q, s)["proposed_batches"] is None
    q, s = example(tmp_path, dict(A=[0, 0, 0], B=[2, 1.25, 0]), dict(A=[4, 0, 0], B=[0]*3))
    assert stage(q, s)["independent_clear"]
    q["clearance_mm"] = .25000000000000006
    hit, = stage(q, s)["issues"]
    assert not hit["positive_box_overlap"] and hit["synchronized_interval"]


def test_absolute_offsets_multibody_and_endpoint_contact(tmp_path):
    q, s = example(tmp_path, dict(A=[0, 0, 0], B=[10, 0, 0]), dict(A=[1, 0, 0], B=[0]*3))
    s["part_bounds_mm"]["B"].append([3, 0, 0, 4, 1, 1])
    q["stages"].append(dict(name="next", end_mm=dict(A=[2, 0, 0], B=[0]*3)))
    r = plan_translation_cycle(q, s)
    assert r["bodies"] == 3 and r["stages"]["move"]["independent_clear"]
    hit, = r["stages"]["next"]["issues"]
    assert dict(zip(hit["paths"], hit["body_indices"]))["B"] == 1
    assert hit["end_below"] and hit["synchronized_interval"] == [.75, 1.]
    assert not hit["positive_box_overlap"] and not r["motion_authorized"]


@pytest.mark.parametrize("fault", ["missing", "duplicate", "suppressed", "partial", "reversed", "still", "stage"])
def test_refuses_incomplete_motion_scope(tmp_path, fault):
    q, s = example(tmp_path, dict(A=[0, 0, 0], B=[5, 0, 0]), dict(A=[4, 0, 0], B=[0]*3))
    if fault == "missing":
        del s["part_bounds_mm"]["B"]
    elif fault == "duplicate":
        q["groups"]["A"].append("B")
    elif fault == "suppressed":
        s["suppressed"] = [["other"]]
    elif fault == "partial":
        del q["stages"][0]["end_mm"]["B"]
    elif fault == "reversed":
        s["part_bounds_mm"]["B"][0][3] = 1
    elif fault == "still":
        q["stages"][0]["end_mm"]["A"][0] = 0
    else:
        q["stages"].append(q["stages"][0])
    with pytest.raises(ValueError):
        plan_translation_cycle(q, s)


def test_mcp_trial_is_bound_to_files_and_replays_midpoint(tmp_path, monkeypatch):
    q, s = example(tmp_path, dict(A=[0, 0, 0], B=[3, 0, 1]), dict(A=[10, 0, 4], B=[0]*3))
    q["trial"] = dict(stage="move", prefix="Review", revision="R1", route_axes="ZX")
    monkeypatch.setattr(server, "_svc", SimpleNamespace(policy=SimpleNamespace(check_read=lambda path: None)))

    def run():
        reply = asyncio.run(server.mcp.call_tool("cad_plan_translation_cycle", {"request": q}))
        return reply.structured_content

    r = run()
    assert r["ok"] and r["native_files_checked"] == 3
    for key, xyz in [("Probe", (3, 0, 1.2)), ("ZXBend1", (0, 0, 4))]:
        item = r["trial"]["poses"][key]
        spec = AssemblySpec(**item["assembly"])
        assert spec.components[0].place.offset == xyz
        sheet = DrawingSpec(**item["drawing"])
        assert sheet.model == spec.name and sheet.title_block["designer"] == "AI"
    q["trial"]["route_axes"] = "XZ"
    assert not run()["ok"]
    q.pop("trial")
    (tmp_path/"B.SLDPRT").write_bytes(b"modified")
    assert not run()["ok"]
