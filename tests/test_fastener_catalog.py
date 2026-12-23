from hashlib import sha256
from pathlib import Path

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.detailing import plan_shaft_drawing
from cadmcp.catalogs.fastener import CatalogRequest, CatalogSource, plan_catalog, read_catalog, read_record
from cadmcp.gateway.server import init
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_through_fastening import setup_stack


def source(path, code, text, qty, price):
    path.write_text("Product Code\n"+code+"\n"+text, encoding="utf-8")
    return dict(file=str(path), sha256=sha256(path.read_bytes()).hexdigest(), code=code, supplier="Test",
                source="test sheet", pack=dict(quantity=qty, price_minor=price, basis="same currency"))


def example(tmp_path):
    q, _ = setup_stack(tmp_path)
    base = "Thread Size\nM5 (5 mm)\nThread Pitch\n0.8 mm\nMaterial\nTest steel\nManufacturing Standard\n"
    bolt = base+"ISO 4762\nLength (L)\n25 mm\nFull Thread\nYes\nDrive Size (J)\n4 mm\n" \
        "Head Diameter (D)\n10 mm Tolerance: +0/-0.22 mm\nHead Height (H)\n6 mm Tolerance: +0/-0.3 mm"
    nut = base+"DIN 934\nSocket Size (J)\n10 mm Tolerance: +0/-0.22 mm\nNut Thickness (H)\n5 mm Tolerance: +0/-0.3 mm"
    docs = dict(b=source(tmp_path/"b.txt", "X", bolt, 3, 120),
                n=source(tmp_path/"n.txt", "Y", nut, 10, 80),
                fine=source(tmp_path/"f.txt", "Z", nut.replace("0.8 mm", "0.5 mm"), 4, 1))
    seat = dict(bearing_min_mm=9.6, relief_max_mm=6, tool_diameter_mm=16, extra_axial_mm=12)
    kit = dict(bolt="b", nut="n", head=seat, nut_seat=dict(seat), head_side="either", basis="trial",
               residual_risk=1, safety="pass", manufacturing_difficulty=1, installation_difficulty=1,
               extra_cost_minor=20, corner_extra_mm=.15, shank_min_mm=4.7, root_extra_mm=.1, gauge_bore_mm=5.5,
               length_error_mm=.2, first_full_max_mm=2, tip_loss_max_mm=1, socket_depth_min_mm=5)
    q.update(nominal_trial=True, documents=docs, currency="CNY",
             options=dict(normal=kit, wrong=dict(kit, nut="fine"), high=dict(kit, extra_cost_minor=30)))
    plate = q["pair"]["options"]["match"]
    q["pair"]["options"] = {str(t): dict(plate, thickness_mm=t, total_cost_minor=c)
                            for t, c in [(8, 250), (9, 300), (10, 360)]}
    return q


def run(q):
    req = CatalogRequest(**q)
    records = read_catalog(req, lambda ref: Path(ref.file).read_bytes())
    return plan_catalog(req, records, Path(req.pair.source.file).read_bytes())


def test_joint_search_does_not_lock_the_cheapest_plate(tmp_path):
    q = example(tmp_path)
    result = run(q)
    assert result["pair"]["selected"] == "9" and result["selected"] == "normal"
    assert not result["thread_verified"] and not result["production_release"]
    assert not result["load_verified"] and not result["purchase_authorized"]
    assert "long" in result["search"]["combinations"]["C1"]["issues"]
    assert result["candidates"]["wrong"]["issues"] == ["catalog_pitch_mm"]
    row = result["candidates"]["normal"]
    assert not row["profile_verified"] and row["combined"]["total_cost"] == 640
    assert row["projection_mm"] == pytest.approx([2.3, 3.7])
    supply = result["catalog"]["offers"]["normal"]
    assert supply["packs"]["bolt"] == dict(packs=2, surplus=2, subtotal_minor=240)
    assert supply["packs"]["nut"] == dict(packs=1, surplus=6, subtotal_minor=80)
    assert supply["total_cost_minor"] == 340
    jobs = result["trial"]["jobs"]
    assert jobs[1]["part"]["parameters"]["Thickness"] == 9
    assert jobs[2]["part"]["parameters"] == dict(OD=10, Head=6, Rod=5.1, Length=25)
    assert jobs[3]["part"]["parameters"]["OD"] == 11.7
    assert "承载未确认" in str(result["trial"]["assembly_drawing"]["notes"])
    q["pair"]["options"]["9"]["safety"] = "unknown"
    assert run(q)["pair"]["selected"] == "10"
    q["documents"]["n"]["pack"] = None
    incomplete = run(q)
    assert incomplete["issues"] == ["incomplete_comparison"] and "trial" not in incomplete


def test_catalog_exclusions_and_unresolved_tie(tmp_path):
    q = example(tmp_path)
    opt = q["options"]
    opt["land"] = dict(opt["normal"], nut_seat=dict(opt["normal"]["nut_seat"], bearing_min_mm=9.9))
    opt["drive"] = dict(opt["normal"], head=dict(opt["normal"]["head"], tool_diameter_mm=3))
    opt["socket"] = dict(opt["normal"], nut_seat=dict(opt["normal"]["nut_seat"], tool_diameter_mm=11))
    opt["reverse"] = dict(opt["normal"], bolt="n", nut="b")
    opt["bore"] = dict(opt["normal"], gauge_bore_mm=5)
    result = run(q)
    for name, reason in dict(land="nut_land", drive="driver_envelope", socket="socket_envelope",
                             reverse="role", bore="envelope").items():
        assert "catalog_"+reason in result["candidates"][name]["issues"]
    opt["high"]["extra_cost_minor"] = 20
    tie = run(q)
    assert "trial" not in tie and tie["issues"] == ["tied"]


def test_record_requires_complete_unambiguous_limits(tmp_path):
    q = example(tmp_path)
    ref = CatalogSource(**q["documents"]["b"])
    raw = Path(ref.file).read_text(encoding="utf-8")
    assert read_record(ref, raw.encode())["head_mm"]["minimum"] == 9.78
    for bad in [raw.replace("25 mm", "25 in"), raw.replace("M5", "M6"), raw.replace("0.8 mm", "0 mm"),
                raw.replace("Yes", "No"), raw.replace(" Tolerance: +0/-0.22 mm", ""),
                raw.replace("X", "Other"), raw+"\nSocket Size (J)\n4 mm", raw+"\nUnknown\n4"]:
        with pytest.raises(ValueError):
            read_record(ref, bad.encode())
    ref = ref.model_copy(update=dict(supplier="Accu", code="SSC-M5-22-A2"))
    with pytest.raises(ValueError, match="contradicts"):
        read_record(ref, raw.replace("X", ref.code).encode())
    for value in (False, 1, "true"):
        with pytest.raises(ValidationError):
            CatalogRequest(**dict(q, nominal_trial=value))


def test_catalog_mcp_binding(svc, tmp_path):
    folder = tmp_path/"ws"
    folder.mkdir(exist_ok=True)
    q = example(folder)
    api = init(svc)

    async def call(name, **kwargs):
        return (await api.call_tool("cad_"+name, kwargs)).structured_content

    async def check():
        route = await call("plan_workflow", specs=[], activities=["through-fastening"])
        assert "cad_plan_catalog_fastening" in route["activities"]["suggested_tools"]
        assert "corner_extra_mm" in str((await call("get_workflow", topics=route["topics"]))["references"])
        result = await call("plan_catalog_fastening", request=q)
        assert result["pair"]["selected"] == "9"
        Path(q["documents"]["b"]["file"]).write_bytes(b"changed")
        changed = await call("plan_catalog_fastening", request=q)
        assert "error" in changed and "trial" not in changed

    anyio.run(check)


def test_short_shoulder_enlarges_without_changing_explicit_scale():
    p = resolve_part(PartSpec(name="Trial", title="Trial", part_no="T1", material="AL6061",
                              base=dict(type="shaft", steps=[
        dict(length=6, diameter=10), dict(length=25, diameter=6.1)])))
    spec = DrawingSpec(model="Trial", sheet="A3")
    assert plan_shaft_drawing(spec, p).scale == 5
    assert plan_shaft_drawing(spec.model_copy(update={"scale": 1.0}), p).scale == 1
