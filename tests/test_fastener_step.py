from hashlib import sha256
import math
from pathlib import Path

import anyio
import pytest

from cadmcp.catalogs.fastener import CatalogRequest, plan_catalog, read_catalog
from cadmcp.gateway.server import init
from cadmcp.learn.fastener_step import measure_fastener
from test_flange_redesign import redesign
import retired_entries as retired


def hex_step(folder, name, *, bolt=False, land=12.2, drive=10, rod=5, bore=4.1, height=None,
             outer=14.2, length=25, sides=6, reverse=False, lip=1.1, pocket=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Vec
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from cadmcp.learn.step_pair import _mounted

    def axis(z):
        return gp_Ax2(gp_Pnt(0, 0, z), gp_Dir(0, 0, 1))

    def join(piece):
        return BRepAlgoAPI_Fuse(body, piece.Shape()).Shape()

    height = height or (6.6 if bolt else 6)
    poly = BRepBuilderAPI_MakePolygon()
    radius = drive/(2*math.cos(math.pi/sides))
    for i in range(sides):
        a = math.tau*i/sides
        poly.Add(gp_Pnt(radius*math.cos(a), radius*math.sin(a), lip))
    poly.Close()
    body = BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(poly.Wire()).Face(), gp_Vec(0, 0, height-lip-.2)).Shape()
    body = join(BRepPrimAPI_MakeCylinder(axis(height-.2), drive*.46, .2))
    body = join(BRepPrimAPI_MakeCylinder(axis(.3), outer/2, lip-.3))
    body = join(BRepPrimAPI_MakeCone(axis(0), land/2, outer/2, .3))
    if bolt:
        body = join(BRepPrimAPI_MakeCylinder(axis(-length), rod/2, length))
    else:
        body = BRepAlgoAPI_Cut(body, BRepPrimAPI_MakeCylinder(axis(-1), bore/2, height+2).Shape()).Shape()
    if pocket:
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeTorus
        # Annular recess through the middle of each flat. All six vertical corners remain.
        tool = BRepPrimAPI_MakeTorus(axis(3.45), drive/2-.6, .75)
        body = BRepAlgoAPI_Cut(body, tool.Shape()).Shape()
    solid = TopExp_Explorer(body, TopAbs_SOLID).Current()
    if reverse:
        solid = _mounted(solid, [[0, 0, -1, 13], [.6, .8, 0, 9], [.8, -.6, 0, -8]])
    path = folder/(name+".step")
    writer = STEPControl_Writer()
    writer.Transfer(solid, STEPControl_AsIs)
    writer.Write(str(path))
    return dict(file=str(path), sha256=sha256(path.read_bytes()).hexdigest())


def source(*args, **kw):
    ref = hex_step(*args, **kw)
    if not kw.get("bolt"):
        ref.update(bore_range_mm=[4, 4.2])
    return dict(ref, basis="synthetic catalog test")


def evaluate(q):
    req = CatalogRequest(**q)

    def load(ref):
        return Path(ref.file).read_bytes()

    return plan_catalog(req, read_catalog(req, load, load_step=load), load(req.pair.source))


def test_tightens_real_land_without_changing_catalog_or_manufacturing_limits(tmp_path):
    q = redesign(tmp_path)
    q["step_models"] = dict(b2=source(tmp_path, "head", bolt=True, reverse=True),
                            n2=source(tmp_path, "nut", land=13))
    report = evaluate(q)
    assert report["selected"] == "F3"
    assert not report["load_verified"] and not report["thread_verified"]
    assert report["catalog"]["records"]["b2"]["step"]["length_mm"] == pytest.approx(25)
    assert report["catalog"]["records"]["n2"]["step"]["bore_mm"] == pytest.approx(4.1)
    applied = report["catalog"]["offers"]["F3"]["step_seats"]
    assert applied["bolt"]["applied"]["bearing_min_mm"] == pytest.approx(12.2)
    assert applied["nut"]["applied"]["bearing_min_mm"] == 12.5
    assert report["candidates"]["F3"]["head"]["bearing_min_mm"] == pytest.approx(12.2)
    fit = report["sample_fit"]
    assert fit["plates"] == "planned" and fit["pairs_checked"] == 44 and not fit["interferences"]
    assert len(fit["placements"]) == 8 and not fit["missing"] and not fit["thread_verified"]
    assert len(fit["unresolved_thread_overlaps"]) == 4
    for overlap in fit["unresolved_thread_overlaps"]:
        assert overlap["volume_mm3"] == pytest.approx(math.pi/4*(5**2-4.1**2)*6)
    q["step_models"]["b2"] = source(tmp_path, "small", bolt=True, land=10.1)
    bad = evaluate(q)
    assert "trial" not in bad
    assert "plate_bearing" in bad["search"]["combinations"]["C6"]["issues"]


def test_no_hex_from_name_and_no_borrowing_wrong_dimensions(tmp_path):
    wrong = hex_step(tmp_path, "hex_nut", sides=4)
    with pytest.raises(ValueError, match="six external"):
        measure_fastener(Path(wrong["file"]).read_bytes())
    q = redesign(tmp_path)
    q["step_models"] = dict(b2=source(tmp_path, "bolt", bolt=True, length=24, rod=4.6),
                            n2=source(tmp_path, "nut", drive=8, height=4.7, bore=4.5))
    bad = evaluate(q)
    assert "trial" not in bad
    assert set(bad["catalog"]["offers"]["F3"]["issues"]) == {
        "step_bolt_length", "step_bolt_shank", "step_nut_bore", "step_nut_drive_mm", "step_nut_height_mm"}
    q["step_models"] = dict(n2=source(tmp_path, "thin_lip", lip=.8))
    assert "step_nut_flange_thickness" in evaluate(q)["catalog"]["offers"]["F3"]["issues"]
    q["step_models"]["n2"]["bore_range_mm"] = [4, 6]
    with pytest.raises(ValueError, match="bore limits"):
        evaluate(q)
    q["step_models"] = dict(b2=source(tmp_path, "as_bolt"))
    q["step_models"]["b2"].pop("bore_range_mm")
    assert evaluate(q)["catalog"]["offers"]["F3"]["issues"] == ["step_bolt_role"]


def test_mount_rejects_blocked_bolt_holes_even_with_matching_catalog(tmp_path, monkeypatch):
    q = redesign(tmp_path)
    q["step_models"] = dict(b2=source(tmp_path, "bolt", bolt=True), n2=source(tmp_path, "nut"))
    from cadmcp import through_fastening
    from cadmcp.mate_plate import _cylinder

    original = through_fastening.plate_solids

    def blocked(req, pair):
        plates = original(req, pair)
        plates["ring"] = _cylinder(0, 0, 44, pair["source_depth_mm"])
        return plates

    monkeypatch.setattr(through_fastening, "plate_solids", blocked)
    bad = evaluate(q)
    assert "trial" not in bad and bad["issues"] == ["step_interference"]
    assert len(bad["sample_fit"]["interferences"]) == 4
    assert all(pair["first"] == "Source" for pair in bad["sample_fit"]["interferences"])


def test_recess_splits_flat_band_even_when_all_six_corners_are_intact(tmp_path):
    from cadmcp.hex_trial import review_hex_import
    from cadmcp.learn.step_pair import _read

    for reverse in (True, False):
        ref = hex_step(tmp_path, "marked", reverse=reverse, pocket=True)
        data = Path(ref["file"]).read_bytes()
        result = measure_fastener(data)
        assert result["wrench_span_upper_mm"] == pytest.approx(4.7)
        bands = result["flat_bands"]
        assert not bands["tool_fit_verified"] and len(bands["bands_mm"]) == 2
        assert bands["longest_mm"] == pytest.approx(1.9, abs=3e-5)
        assert bands["width_mm"] == pytest.approx(10/math.sqrt(3), abs=3e-5)
        need = dict(minimum_mm=2, basis="synthetic test")
        check = review_hex_import(_read(data), _read(data), need)
        assert not check["matched"] and check["flat_short"]


def test_tool_requirement_follows_all_replacements_and_missing_samples_cannot_win(tmp_path):
    q = redesign(tmp_path)
    q["flat_requirements"] = dict(bolt=dict(minimum_mm=5, basis="fixture A"),
                                  nut=dict(minimum_mm=3, basis="fixture B"))
    q["step_models"] = dict(b2=source(tmp_path, "head", bolt=True, reverse=True),
                            n2=source(tmp_path, "nut", land=13, pocket=True))
    result = evaluate(q)
    assert "trial" not in result
    rows = result["search"]["combinations"].values()
    assert any("flat_nut_missing" in r["issues"] for r in rows)
    assert any("flat_bolt_missing" in r["issues"] for r in rows)
    assert all("flat_nut_short" in r["issues"] and r["flat_screen"]["nut"]["margin_mm"] < 0
               for r in rows if r["fastener"] == "F3")
    q["step_models"]["n2"] = source(tmp_path, "intact", land=13)
    winner = evaluate(q)
    assert winner["selected"] == "F3" and "trial" in winner
    assert winner["candidates"]["F3"]["flat_screen"]["nut"]["margin_mm"] == pytest.approx(1.7, abs=3e-5)
    assert not winner["production_release"]


def test_mcp_step_independent_measurement_and_bound_catalog(tmp_path, svc):
    folder = tmp_path/"ws"
    folder.mkdir(exist_ok=True)
    q = redesign(folder)
    ref = hex_step(folder, "nut", reverse=True)
    q["step_models"] = dict(n2=dict(ref, basis="test", bore_range_mm=[4, 4.2]))
    api = retired.init(svc)

    async def check():
        route = await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["through-fastening"]))
        assert "cad_inspect_fastener_step" in route.structured_content["activities"]["suggested_tools"]
        out = await api.call_tool("cad_inspect_fastener_step", dict(source=ref))
        assert out.structured_content["role"] == "nut"
        assert out.structured_content["sha256"] == ref["sha256"]
        assert not out.structured_content["purchase_authorized"]
        other = hex_step(folder, "other", reverse=True, pocket=True)
        check = await api.call_tool("cad_inspect_fastener_step", dict(source=ref, reopened=other))
        result = check.structured_content["comparison"]
        assert result["reopened_sha256"] == other["sha256"] and not result["matched"]
        assert result["reopened_flat_bands"]["longest_mm"] < 2
        assert result["trim_samples"]["reopened"]["peak_sample"]["gap_mm"] >= 0
        other["sha256"] = "0"*64
        err = await api.call_tool("cad_inspect_fastener_step", dict(source=ref, reopened=other))
        assert "error" in err.structured_content
        report = await api.call_tool("cad_plan_catalog_fastening", dict(request=q))
        fit = report.structured_content["sample_fit"]
        assert fit["missing"] == ["bolt"] and fit["pairs_checked"] == 14
        Path(ref["file"]).write_bytes(b"changed")
        for method, args in (("cad_inspect_fastener_step", dict(source=ref)),
                             ("cad_plan_catalog_fastening", dict(request=q))):
            err = await api.call_tool(method, args)
            assert "error" in err.structured_content and "trial" not in err.structured_content

    anyio.run(check)
