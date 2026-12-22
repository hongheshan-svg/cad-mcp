import asyncio
from copy import deepcopy
from hashlib import sha256

import pytest
from pydantic import ValidationError

from cadmcp.assembly_step import AssemblyStep, check_export, schedule
from cadmcp.ir.assembly_resolve import invert_rigid, matmul, rotate_xyz, translate
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.step_pair import _mounted


def blank(hole_x=2):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from cadmcp.learn.key_export import _one
    box = BRepPrimAPI_MakeBox(10, 6, 3).Shape()
    hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hole_x, 3, -1), gp_Dir(0, 0, 1)), 1, 5).Shape()
    return _one(BRepAlgoAPI_Cut(box, hole).Shape())


def placed(part, x):
    return _mounted(part, translate(x, 0, 0)[:3])


def fixture(folder, actual, *, count=2, **kw):
    def file(name, parts):
        data = _roundtrip(dict(enumerate(parts)))[1]
        path = folder/name
        path.write_bytes(data)
        return dict(file=str(path), sha256=sha256(data).hexdigest())
    src = file("source.step", [blank()])
    asm = dict(name="Bank", title="支架", part_no="X", parameters={"N": count},
               components=[dict(id="Foot", source="part:Plate", array=dict(count="N", step=[20, 0, 0]),
                                place=dict(align="CS_Bore", offset=[2, 3, 0]))])
    return AssemblyStep(assembly=asm, basis="synthetic known references", exported=file("installed.step", actual),
                        sources={"part:Plate": dict(src, datums={"CS_Bore": dict(origin_mm=[2, 3, 0])})}, **kw)


def check(q):
    from pathlib import Path
    return check_export(q, lambda f: Path(f.file).read_bytes())


def test_registration_and_reordered_instances(tmp_path):
    part = blank()
    m = matmul(translate(5, -12, 3), rotate_xyz(0, 90, 90))
    parts = [_mounted(placed(part, x), m[:3]) for x in (20, 0)]
    q = fixture(tmp_path, parts)
    assert not check(q)["matched"]
    r = check(q.model_copy(update={"export_to_assembly": invert_rigid(m)[:3]}))
    assert r["matched"] and len(r["bound"]) == 2 and not r["production_release"]
    assert r["expected_quantities"] == {"part:Plate": 2}
    assert not r["identity_verified"]


def test_identical_bounds_and_volume_are_not_proof(tmp_path):
    r = check(fixture(tmp_path, [blank(), placed(blank(8), 20)]))
    assert r["unmatched"] == ["Foot#2"] and len(r["unassigned"]) == 1
    d, = r["rejected_box_matches"]
    assert d["comparison"]["volume_match"] and not d["comparison"]["matched"]
    assert d["comparison"]["source_only_mm3"] and d["comparison"]["rebuilt_only_mm3"]
    assert not r["matched"] and not r["translation_candidates"]
    turns = r["half_turns"]["candidates"]
    assert {t["axis"] for t in turns} == {"Y", "Z"}
    assert all(t["instance"] == "Foot#2" and t["comparison"]["matched"] for t in turns)
    assert not r["half_turns"]["unresolved"]


def test_missing_copy_and_extra(tmp_path):
    part = blank()
    r = check(fixture(tmp_path, [part]))
    assert r["unmatched"] == ["Foot#2"] and not r["unassigned"] and "body_count" in r["issues"]
    r = check(fixture(tmp_path, [part, placed(part, 20), placed(part, 40)]))
    assert not r["unmatched"] and len(r["unassigned"]) == 1 and not r["matched"]
    q = fixture(tmp_path, [part, placed(part, 20)])
    q.assembly.components[0].array.step = (0, 0, 0)
    r = check(q)
    assert len(r["ambiguous"]) == 2 and not r["matched"]


def test_offset_is_diagnostic_only(tmp_path):
    part = blank()
    r = check(fixture(tmp_path, [part, placed(part, 20.25)]))
    assert not r["matched"] and not r["common_translation_mm"]
    assert r["translation_candidates"]["Foot#2"][0]["delta_mm"] == pytest.approx([.25, 0, 0])
    r = check(fixture(tmp_path, [placed(part, 1), placed(part, 21)]))
    assert r["common_translation_mm"] == pytest.approx([1, 0, 0])
    assert not r["matched"] and len(r["translation_candidates"]["Foot#1"]) == 2


def test_inputs_and_array_limits(tmp_path):
    q = fixture(tmp_path, [blank()])
    data = q.model_dump(mode="json")
    for scale in (-1, 2):
        with pytest.raises(ValidationError, match="right-handed"):
            AssemblyStep(**dict(data, export_to_assembly=[[scale,0,0,0],[0,1,0,0],[0,0,1,0]]))
    with pytest.raises(ValidationError, match="cover precisely"):
        AssemblyStep(**dict(data, sources={"part:Other": data["sources"]["part:Plate"]}))
    for count in (0, 1.4, 129):
        bad = deepcopy(q)
        bad.assembly.parameters["N"] = count
        with pytest.raises(ValueError, match="quantities"):
            schedule(bad)


def test_gateway_step_and_policy(svc, tmp_path):
    from cadmcp.gateway.server import init
    api = init(svc)
    ws = tmp_path/"ws"
    ws.mkdir(exist_ok=True)
    part = blank()
    q = fixture(ws, [placed(part, 20), part])
    async def run():
        tool = "cad_verify_assembly_step"
        plan = (await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["assembly-step"]))).structured_content
        assert tool in plan["activities"]["suggested_tools"]
        assert tool in str((await api.call_tool("cad_get_workflow", dict(topics=plan["topics"]))).structured_content)
        args = dict(request=q.model_dump(mode="json"))
        r = (await api.call_tool(tool, args)).structured_content
        assert r["matched"] and len(r["bound"]) == 2
        (ws/"source.step").write_bytes(b"modified")
        assert "error" in (await api.call_tool(tool, args)).structured_content
    asyncio.run(run())
