import hashlib
import math

import anyio
import pytest

from cadmcp.gateway.server import init
from cadmcp.learn.port_envelope import review_shaft_envelope
from cadmcp.port_shaft import FittingShaft, ShaftStep


@pytest.fixture
def source(tmp_path):
    pytest.importorskip("OCP")
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cadmcp.learn.port_body import _turned

    path = tmp_path/"rod.step"
    writer = STEPControl_Writer()
    writer.Transfer(_turned([0, 0, 0], [0, 0, 1], [(0, 1), (2, 1), (2, 2), (4, 2)]), STEPControl_AsIs)
    writer.Write(str(path))
    data = path.read_bytes()
    step = ShaftStep(file=str(path), expected_sha256=hashlib.sha256(data).hexdigest(),
                     basis="fixture", origin="reconstruction", offset_mm=(-2, 0, 0), rotate_deg=(0, 90, 0))
    return step, data


def profile(first=1, last=2):
    return FittingShaft.model_validate(dict(
        obstacle="rod", basis="bench", x_start_mm=-2, axis_y_mm=0, axis_z_mm=0,
        segments=[dict(length_mm=2, start_radius_mm=r, end_radius_mm=r) for r in (first, last)]))


def test_same_volume_same_box_swapped_steps_are_not_contained(source):
    step, data = source
    ok = review_shaft_envelope(profile(), step, data)
    assert ok["contained"] and ok["outside"] == [] and not ok["production_release"]
    swapped = review_shaft_envelope(profile(2, 1), step, data)
    assert swapped["issues"] == ["shaft_outside_profile"]
    part, = swapped["outside"]
    assert part["volume_mm3"] == pytest.approx(math.pi*6)
    assert part["bounds_mm"][0][0] == pytest.approx(0)
    assert part["bounds_mm"][1][0] == pytest.approx(2)


def test_location_box_and_digest_are_independent_checks(source):
    step, data = source
    r = review_shaft_envelope(profile(3, 3), step, data, [-2, 2, -1, 2, -2, 2])
    assert r["contained"] and r["issues"] == ["shaft_outside_neighbour_box"]
    other = step.model_copy(update=dict(offset_mm=(-1, 0, 0)))
    assert not review_shaft_envelope(profile(), other, data)["contained"]
    with pytest.raises(ValueError, match="digest"):
        review_shaft_envelope(profile(), step, data+b"changed")


def test_review_envelope_read_only_mcp(svc, source, tmp_path):
    step, _ = source
    server = init(svc)
    svc.policy.read_allow.append(tmp_path.resolve())

    async def run():
        tool = next(t for t in await server.list_tools() if t.name == "cad_review_shaft_envelope")
        assert tool.annotations.read_only_hint
        args = dict(shaft=profile().model_dump(mode="json"), source=step.model_dump(mode="json"))
        result = (await server.call_tool(tool.name, args)).structured_content
        assert result["ok"] and result["contained"] and result["origin"] == "reconstruction"
        args["source"]["expected_sha256"] = "f"*64
        result = (await server.call_tool(tool.name, args)).structured_content
        assert not result["ok"]

    anyio.run(run)


def test_step_protrusion_withholds_both_outputs(svc, source, tmp_path):
    import json
    from pathlib import Path

    step, _ = source
    server = init(svc)
    svc.policy.read_allow.append(tmp_path.resolve())
    request = json.loads((Path(__file__).parents[1]/"examples/port_body_trial.json").read_text("utf8"))["request"]
    install = dict(basis="test", travel_x_mm=[0, 1], clearance_mm=0,
                   stationary_mm={"base": [50, 60, 0, 1, 0, 1]},
                   fitting_box_mm=[0, 2, -1, 1, 6, 9],
                   fitting_neighbours_mm={"rod": [-2, 2, -2, 2, -2, 2]},
                   fitting_shaft=profile(2, 1).model_dump(mode="json"))
    flat = dict(basis="test", port="Branch", radii_mm=[7], error_mm=0,
                seat_diameter_mm=4, installation=install)

    async def run():
        args = dict(request=request, flat=flat, shaft_step=step.model_dump(mode="json"),
                    solidworks_plan=True, drawing=dict(title="test", part_no="A"))
        report = (await server.call_tool("cad_plan_port_body", args)).structured_content
        assert report["issues"] == ["shaft_outside_profile"]
        assert report["candidate"] is None and report["flat_search"] is None
        assert report["drawing"]["pages"] == [] and report["solidworks"]["operations"] == []

    anyio.run(run)


def test_extract_mounted_profile_and_reuse_as_trial(svc, source, tmp_path):
    step, data = source
    server = init(svc)
    svc.policy.read_allow.append(tmp_path.resolve())

    async def run():
        result = await server.call_tool("cad_extract_shaft_envelope", {
            "source": step.model_dump(mode="json"), "obstacle": "rod"})
        r = result.structured_content
        assert r["ok"] and r["verification"]["contained"] and not r["issues"]
        shaft = FittingShaft.model_validate(r["shaft"])
        assert shaft.coverage == "trial" and shaft.x_start_mm == -2
        assert shaft.segments == profile().segments
        assert review_shaft_envelope(shaft, step, data)["contained"]

    anyio.run(run)


def test_misaligned_axis_returns_no_profile(source):
    from cadmcp.learn.port_envelope import extract_shaft_envelope

    step, data = source
    r = extract_shaft_envelope("rod", step.model_copy(update=dict(rotate_deg=(0, 0, 0))), data)
    assert r["shaft"] is None and r["issues"] == ["no_full_axial_profile"]


def test_protruding_lug_vetoes_analytic_profile(source, tmp_path):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.gp import gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from cadmcp.learn.port_envelope import extract_shaft_envelope
    from cadmcp.learn.step_pair import _read

    step, data = source
    lug = BRepPrimAPI_MakeBox(gp_Pnt(.5, -.1, .5), gp_Pnt(1.5, .1, 1)).Shape()
    part = BRepAlgoAPI_Fuse(_read(data), lug).Shape()
    writer = STEPControl_Writer()
    writer.Transfer(TopExp_Explorer(part, TopAbs_SOLID).Current(), STEPControl_AsIs)
    path = tmp_path/"lug.step"
    writer.Write(str(path))
    data = path.read_bytes()
    step = step.model_copy(update=dict(expected_sha256=hashlib.sha256(data).hexdigest()))
    r = extract_shaft_envelope("rod", step, data)
    assert r["shaft"] is None and r["issues"] == ["shaft_outside_profile"]
    assert r["verification"]["outside"][0]["volume_mm3"] > 0


def test_unrecognised_pocket_blocks_model_but_preserves_envelope(source, tmp_path):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.gp import gp_Pnt
    from cadmcp.learn.port_body import _cut
    from cadmcp.learn.port_envelope import extract_shaft_envelope
    from cadmcp.learn.step_pair import _read
    from cadmcp.adapters.solidworks.turned_step import replay_turned_step

    step, data = source
    pocket = BRepPrimAPI_MakeBox(gp_Pnt(.1, .1, 3), gp_Pnt(.5, .5, 5)).Shape()
    path = tmp_path/"end-pocket.step"
    writer = STEPControl_Writer()
    writer.Transfer(_cut(_read(data), pocket), STEPControl_AsIs)
    writer.Write(str(path))
    data = path.read_bytes()
    step = step.model_copy(update=dict(expected_sha256=hashlib.sha256(data).hexdigest()))
    r = extract_shaft_envelope("rod", step, data)
    assert r["shaft"] is not None
    plan = replay_turned_step(r["shaft"], step, data)
    assert plan["status"] == "withheld" and not plan["operations"]
    assert plan["extra_solid"] and plan["reasons"] == ["step_geometry_mismatch"]


def test_auto_sheet_has_two_verified_sections_and_no_unsolicited_plan(source, svc, tmp_path):
    from xml.etree import ElementTree as ET
    step, _ = source
    server = init(svc)
    svc.policy.read_allow.append(tmp_path.resolve())

    async def run():
        args = dict(obstacle="trial", source=step.model_dump(mode="json"),
                    drawing={"title": "阶梯轴", "part_no": "TEST-17"})
        result = (await server.call_tool("cad_extract_shaft_envelope", args)).structured_content
        assert "solidworks" not in result
        sheet = result["drawing"]
        assert sheet["status"] == "review_only" and sheet["designer"] == "AI"
        assert sheet["section_x_mm"] == 1
        assert sheet["area_mm2"] == pytest.approx(4*math.pi)
        assert sheet["rows"] == [["外圆", "X", 0, -2, 0, 2, 2], ["外圆", "X", 0, 0, 2, 4, 4]]
        page, = sheet["pages"]
        assert ET.fromstring(page).attrib["viewBox"] == "0 0 420 297"
        assert "禁止投产" in page and "重建 STEP" in page and "A–A" in page
        args["solidworks_plan"] = True
        combined = (await server.call_tool("cad_extract_shaft_envelope", args)).structured_content
        drawing = combined["solidworks"]["drawing"]
        assert drawing["status"] == "offline_planned" and not drawing["executed"]
        assert drawing["model"] == combined["solidworks"]["operations"][-1]["args"]["name"]+".SLDPRT"
        args["source"]["rotate_deg"] = [0, 0, 0]
        bad = (await server.call_tool("cad_extract_shaft_envelope", args)).structured_content
        assert bad["drawing"]["pages"] == [] and bad["drawing"]["status"] == "withheld"
        assert bad["solidworks"]["drawing"]["operations"] == []

    anyio.run(run)


def test_scheduled_features_match_replay_and_paginate(tmp_path):
    pytest.importorskip("OCP")
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cadmcp.learn.port_body import _turned
    from cadmcp.learn.port_envelope import extract_shaft_envelope
    from cadmcp.adapters.solidworks.turned_step import replay_turned_step
    from cadmcp.port_sheet import PortSheet
    from cadmcp.turned_sheet import turned_sheet

    path = tmp_path/"many.step"
    points = [(i+j, 2+i%2) for i in range(20) for j in (0, 1)]
    writer = STEPControl_Writer()
    writer.Transfer(_turned([0, 0, 0], [1, 0, 0], points), STEPControl_AsIs)
    writer.Write(str(path))
    data = path.read_bytes()
    step = ShaftStep(file=str(path), basis="test", origin="reconstruction",
                     expected_sha256=hashlib.sha256(data).hexdigest(),
                     rotate_deg=(0, 0, 0), offset_mm=(0, 0, 0))
    shaft = extract_shaft_envelope("rod", step, data)["shaft"]
    plan = replay_turned_step(shaft, step, data)
    info = PortSheet(part_no="S", title="trial")
    drawing = turned_sheet(info, step, plan)
    assert len(drawing["rows"]) == 20
    first, second = drawing["pages"]
    assert "1 / 2" in first and "2 / 2" in second
    plan["profiles"]["outer"][0] = (0, 5)
    assert turned_sheet(info, step, plan)["reasons"] == ["sheet_source_mismatch"]


def test_rounded_bore_and_outer_edge_must_replay_before_drawing(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cadmcp.adapters.solidworks import turned_step
    from cadmcp.adapters.solidworks.port_body import _round_rim
    from cadmcp.learn.port_body import _cut, _turned
    from cadmcp.learn.port_envelope import extract_shaft_envelope
    from cadmcp.port_sheet import PortSheet
    from cadmcp.turned_sheet import turned_sheet

    stock = _turned([0, 0, 0], [1, 0, 0], [(0, 8), (17, 8)])
    bore = _turned([0, 0, 0], [1, 0, 0], [(0, 4.53), (6, 4.53), (6, 5.15), (17, 5.15)])
    target = _cut(stock, bore)
    for x, radius in [(6, 4.53), (17, 5.15), (17, 8)]:
        target = _round_rim(target, [x, 0, radius], .3)
    path = tmp_path/"rounded.step"
    writer = STEPControl_Writer()
    writer.Transfer(target, STEPControl_AsIs)
    writer.Write(str(path))
    data = path.read_bytes()
    step = ShaftStep(file=str(path), basis="test", origin="reconstruction",
                     expected_sha256=hashlib.sha256(data).hexdigest(),
                     rotate_deg=(0, 0, 180), offset_mm=(0, 0, 0))
    shaft = extract_shaft_envelope("sleeve", step, data)["shaft"]
    plan = turned_step.replay_turned_step(shaft, step, data)
    assert plan["status"] == "offline_replayed"
    rims = plan["profiles"]["rims"]
    assert len(rims) == 3 and all(row[2] == .3 for row in rims)
    actions = [op for op in plan["operations"] if op["op"] in ("select_edges_at", "fillet")]
    assert len(actions) == 6 and all(op["args"]["required"] for op in actions)
    info = PortSheet(part_no="A1", title="test")
    sheet = turned_sheet(info, step, plan)
    assert sheet["pages"][0].count("R0.3") == 3
    assert sheet["pages"][0].count("内圆角") == 2

    original = turned_step._operations

    def omit_last(profiles, source):
        ops, name = original(profiles, source)
        return ops[:-2], name

    monkeypatch.setattr(turned_step, "_operations", omit_last)
    bad = turned_step.replay_turned_step(shaft, step, data)
    assert bad["status"] == "withheld" and bad["extra_solid"]
    assert not bad["operations"] and not turned_sheet(info, step, bad)["pages"]
