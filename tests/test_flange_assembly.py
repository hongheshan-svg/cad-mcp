import asyncio
from copy import deepcopy
from hashlib import sha256
from threading import Lock
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.flange_assembly import FlangeAssembly, verify_bom
from cadmcp.gateway.flange_assembly import prepare
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.policy import Policy
from test_captive_joint import bodies
from test_flange_fastening import driver, sample, study


def request(folder, bodies):
    plate, insert = bodies[:2]
    raw = sample()
    f = study(plate, insert, dict(A=raw), key=driver(flats_mm=8))
    folder.mkdir(exist_ok=True)
    for ref, data in zip([f.design.joint.plate, f.design.joint.insert, f.candidates[0].source],
                         [plate, insert, raw], strict=True):
        path = folder/ref.file
        path.write_bytes(data)
        ref.file = str(path)
    return FlangeAssembly(fastening=f, name="Trial", plate_material="SUS304", insert_material="SUS304",
                          screw_material="SUS304", material_basis="synthetic fixture")


def test_bom_reordering_and_wrong_balloon():
    rows = [dict(item=i, part_no=k, source="file:"+k, title=k, material="A", qty=1, instances=[k])
            for i, k in enumerate(("P", "S"), 1)]
    reordered = [dict(row, item=3-row["item"]) for row in rows]
    balloons = [dict(item=i, instance=k, part_no=k) for i, k in enumerate(("S", "P"), 1)]
    verify_bom(rows, reordered, balloons)
    with pytest.raises(ValueError, match="BOM"):
        verify_bom(rows, [dict(reordered[0], qty=2), reordered[1]], balloons)
    with pytest.raises(ValueError, match="balloons"):
        verify_bom(rows, reordered, [dict(balloons[0], instance="P"), balloons[1]])


def test_gateway_assembly_and_held_interference(svc, tmp_path, bodies):
    from cadmcp.gateway.server import init
    api = init(svc)
    q = request(tmp_path/"ws", bodies)
    args = q.model_dump(mode="json")
    with pytest.raises(ValidationError):
        FlangeAssembly(**dict(args, name="../outside"))
    bad = deepcopy(args)
    bad["fastening"]["inspect_code"] = None
    with pytest.raises(ValidationError):
        FlangeAssembly(**bad)

    async def run():
        tool = "cad_plan_flange_assembly"
        activities = (await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["flange-assembly"]))).structured_content
        assert tool in activities["activities"]["suggested_tools"]
        assert tool in str((await api.call_tool("cad_get_workflow", dict(topics=activities["topics"]))).structured_content)
        report = (await api.call_tool(tool, dict(request=args))).structured_content
        assert report.get("ok"), str(report)[:350]
        assert not report["purchase_authorized"] and not report["production_release"]
        assert not report["sw_executed"] and "key_solid_interference" in report["issues"]
        asm = AssemblySpec(**report["assembly"])
        assert len(asm.components) == 7 and len(asm.mounting_sites) == 4
        assert {c.source for c in asm.components if c.id.startswith("Screw")} == {"file:Trial_Screw.SLDPRT"}
        assert len({site.entry_mm for site in asm.mounting_sites}) == 4
        assert PartSpec(**report["part"]).name == "FlangeDesign"
        assert DrawingSpec(**report["drawing"]).title_block["designer"] == "AI"
        assert sorted(r["qty"] for r in report["bom"]) == [1, 1, 1, 4]
        assert len(report["layout"]["balloons"]) == 4
        assert report["drawing"]["balloon_view"] == "bottom"
        hits = report["layout"]["bottom_first_hits_mm"]
        assert set(hits) == set(report["drawing"]["balloon_targets_mm"])
        assert len(hits) == 4 and hits["Insert"][2] < 0 and hits["Plate"][2] > 0
        assert all(hits[b["instance"]][2] == pytest.approx(1.0)
                   for b in report["layout"]["balloons"] if b["instance"].startswith("Screw"))
        assert len(report["readback"]) == 7 and all(v["matched"] for v in report["readback"].values())
        assert not list((tmp_path/"ws").glob("*.SLDPRT"))
        args["fastening"]["candidates"][0]["source"]["sha256"] = "0"*64
        assert "error" in (await api.call_tool(tool, dict(request=args))).structured_content

    asyncio.run(run())


def test_prepare_all_or_none(tmp_path, bodies):
    q = request(tmp_path/"input", bodies)
    work = tmp_path/"work"
    work.mkdir()
    names, checks = {}, []
    wrong_body = True

    def create(src, dest, props):
        assert props["Designer"] == "AI" and props["CADMCP_REVIEW"] == "hold"
        dest.write_bytes(src.read_bytes())
        names[dest] = SimpleNamespace(native_configuration="Default", kind=props["CADMCP_BOM_KIND"],
                                      title=props["Description"], material=props["Material"], part_no=props["PartNo"])

    def export(dest, config, back):
        assert config == "Default"
        if wrong_body and dest.stem.endswith("Screw"):
            dest = dest.with_name("Trial_Insert.SLDPRT")
        back.write_bytes(dest.read_bytes())

    adapter = SimpleNamespace(import_step_part=create, read_component_source=lambda dest, _: names[dest],
                              export_contact_step=export)
    session = SimpleNamespace(target_id="sw", work=work, root=tmp_path, log=lambda *args: None)
    target = SimpleNamespace(adapter=adapter, lock=Lock())
    service = SimpleNamespace(_session=lambda: session, _target=lambda tid: target,
                              policy=Policy(tmp_path/"ws", tmp_path/"released", read_allow=[tmp_path]),
                              drawing_pool=SimpleNamespace(require_document_headroom=lambda *a, **kw: checks.append(kw)))
    with pytest.raises(CadError, match="changed imported solid|cannot compare"):
        prepare(service, q)
    assert not list(work.iterdir())
    wrong_body = False
    checks.clear()
    out = prepare(service, q)
    assert len(checks) == 9 and len(list(work.iterdir())) == 3
    for row in out["sources"].values():
        assert row["native_sha256"] == sha256((work/row["file"]).read_bytes()).hexdigest()
    assert not out["assembly_built"] and not out["production_release"]
    with pytest.raises(CadError, match="already in use"):
        prepare(service, q)
    assert len(checks) == 9
