import asyncio
import base64
import gzip
import hashlib

import pytest

from cadmcp.indexed_landing import IndexedLanding
from cadmcp.indexed_transfer import plan_indexed_transfer
from cadmcp.ir.assembly_resolve import identity, rotate_xyz
from cadmcp.learn.contact_sweep import contact_sweep
from cadmcp.learn.indexed_landing import check_landing
from test_guide_travel import box


def _request(tmp_path):
    pytest.importorskip("OCP")
    from cadmcp.learn.bench_export import _roundtrip

    def source(name, solid):
        native = tmp_path/(name+".SLDPRT")
        native.write_bytes(name.encode())
        step = tmp_path/(name+".step")
        step.write_bytes(_roundtrip({name: solid})[1])
        return dict(native=str(native), native_sha256=hashlib.sha256(native.read_bytes()).hexdigest(),
                    step=str(step), sha256=hashlib.sha256(step.read_bytes()).hexdigest(), configuration="test")

    route = dict(project="test", revision="1", configuration="active", basis="trial", start_options=["+X", "-X"],
                 steps=[dict(station="A", index_deg=0, saved="+X", checks=["lift"], basis="a",
                             feeds=[dict(component="Bottle", marker="+X", incoming="+X", basis="test")]),
                        dict(station="B", index_deg=0, saved="-X", checks=["load"], basis="b")])
    seat = dict(source=source("seat", box(-12, -8, 3, 24, 16, 4)), pose_mm=identity())
    end = dict(source=source("end", box(-7, -4, -1, 2, 8, 4)), pose_mm=identity())
    spec = dict(basis="test", lift_mm=8, down="+Z", supported="Bottle", export_step=True,
                products=dict(Bottle=source("body", box(-3, -2, 0, 6, 4, 3))),
                start=dict(station="A", origin_world_mm=[0, 0, 0], saved_mm=dict(Bottle=identity()),
                           fixed=dict(plate=seat), support="plate"),
                finish=dict(station="B", origin_world_mm=[60, 0, 0], saved_mm=dict(Bottle=rotate_xyz(0, 0, 180)),
                            fixed=dict(plate=seat, stop=end), support="plate"),
                slide=dict(component="Bottle", fixture="stop", toward="-X", limit_mm=4))
    return route, spec


def test_mcp_compares_both_feed_choices_and_checks_fingerprints(tmp_path, monkeypatch):
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.policy import Policy

    route, spec = _request(tmp_path)
    spec["section"] = dict(component="Bottle", axis="X", stations_mm=[-2, 0, 2])
    monkeypatch.setattr(server, "_svc", CadService(Policy(tmp_path/"ws", tmp_path/"out", read_allow=[tmp_path]), []))

    def run():
        args = dict(request=route, landing=spec)
        return asyncio.run(server.mcp.call_tool("cad_plan_indexed_transfer", args)).structured_content

    reply = run()
    assert reply["ok"], reply.get("error")
    keep, turn = reply["landing"]["trials"]
    assert keep["preserves_feeds"] and not turn["preserves_feeds"]
    for trial in (keep, turn):
        assert trial["slide_mm"] == pytest.approx([-2., 0., 0.])
        assert trial["patches"]["finish"]["area_mm2"] == pytest.approx(24)
        assert trial["patches"]["end_stop"]["area_mm2"] == pytest.approx(12)
        assert trial["patches"]["after_slide"]["center_mm"] == pytest.approx([-2, 0, 3])
        assert not trial["issues"] and not trial["seal_verified"] and not trial["motion_authorized"]
        assert not trial["production_release"] and reply["status"] == "hold"
        export = trial["diagnostic"]
        assert len(export["sections"]) == 3
        for section in trial["sections"]+export["sections"]:
            assert section["spans_mm"] == pytest.approx({"Y": 4, "Z": 3})
        data = gzip.decompress(base64.b64decode(export["step_gzip_base64"]))
        assert hashlib.sha256(data).hexdigest() == export["sha256"]
    spec["products"]["Bottle"]["sha256"] = "1"*64
    assert not run()["ok"]


def test_section_off_part_is_not_zero_width(tmp_path):
    from cadmcp.indexed_landing import LandingSection
    from cadmcp.learn.indexed_landing import _sections

    pytest.importorskip("OCP")
    with pytest.raises(ValueError, match="increasing"):
        LandingSection(component="work", axis="X", stations_mm=[1, 1])
    cut = LandingSection(component="work", axis="Y", stations_mm=[10])
    with pytest.raises(ValueError, match="missing"):
        _sections(cut, {"work": box(0, 0, 0, 1, 1, 1)}, (0., 0., 0.))


@pytest.mark.parametrize("bad", ["order", "missing", "heading", "relative", "turn", "blocked"])
def test_incompatible_evidence_rejected_before_step_import(tmp_path, bad):
    route, spec = _request(tmp_path)
    if bad == "order":
        spec["start"]["station"] = "unknown"
    if bad == "missing":
        del route["steps"][1]["saved"]
    if bad == "heading":
        spec["finish"]["saved_mm"]["Bottle"] = identity()
    if bad == "relative":
        spec["finish"]["saved_mm"]["Bottle"][1][3] = .1
    if bad == "turn":
        route["steps"][1]["index_deg"] = 90
    if bad == "blocked":
        route["steps"][1].update(required="+Y", requirement_basis="test")
    with pytest.raises(ValueError):
        check_landing(IndexedLanding(**spec), plan_indexed_transfer(route), lambda _: pytest.fail("unexpected read"))


def test_mid_traverse_obstacle_blocks_even_when_both_seats_fit(tmp_path):
    from pathlib import Path
    from cadmcp.learn.step_pair import _read

    route, spec = _request(tmp_path)
    route["start_options"] = ["+X"]
    obstacle = dict(spec["finish"]["fixed"]["stop"], pose_mm=identity())
    obstacle["pose_mm"][0][3] = -24
    obstacle["pose_mm"][2][3] = -8
    spec["finish"]["fixed"]["bridge"] = obstacle
    spec.update(export_step=False)
    trial, = check_landing(IndexedLanding(**spec), plan_indexed_transfer(route),
                           lambda s: _read(Path(s.step).read_bytes()))["trials"]
    assert trial["issues"] == ["traverse_path"]
    assert trial["legs"]["traverse"]["witness"]["obstacle"] == "finish/bridge"
    assert "diagnostic" not in trial


def test_curved_box_can_be_disproved_only_with_interval_coverage():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeSphere

    ball = BRepPrimAPI_MakeSphere(5).Shape()
    corner = box(4, 4, 9, 1, 1, 1)
    path = (0., 0., 20.)
    assert contact_sweep(ball, corner, path)["status"] == "unresolved"
    assert contact_sweep(ball, corner, path, curve_budget=1)["status"] == "unresolved"
    clear = contact_sweep(ball, corner, path, curve_budget=128)
    assert clear["status"] == "no_nominal_overlap" and clear["separated_curves"]
    assert not clear["clearance_verified"]
    conflict = contact_sweep(ball, box(2, 2, 9, 1, 1, 1), path, curve_budget=128)
    assert conflict["status"] != "no_nominal_overlap"
