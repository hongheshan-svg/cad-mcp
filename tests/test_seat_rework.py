"""Numerical seat planning against a measured, registered screw and a drilled plate."""
import asyncio
import json
import math

import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService
from cadmcp.policy import Policy
from cadmcp.screw_rims import reconstruct_faces
from test_screw_rims import patches, profile, rounded_blank


@pytest.fixture
def trial(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.gp import gp_Pnt
    from cadmcp.learn.step_access import _cylinder

    def export(name, shape):
        native = tmp_path / (name+".SLDPRT")
        native.write_text(name, encoding="utf-8")
        step = native.with_suffix(".step")
        writer = STEPControl_Writer()
        writer.Transfer(shape, STEPControl_AsIs)
        writer.Write(str(step))
        return dict(native=str(native), native_sha256=_sha256(native), configuration="A",
                    step=str(step), sha256=_sha256(step))

    def hole(shape, r, start, end):
        return BRepAlgoAPI_Cut(shape, _cylinder((0, 0, 0), (0, 0, 1), r, start, end)).Shape()

    plate = BRepPrimAPI_MakeBox(gp_Pnt(-10, -10, 0), 20., 20., 16.).Shape()
    plate = hole(hole(plate, 2.4, -1., 17.), 3.8, 9.5, 18.)
    receiver = hole(BRepPrimAPI_MakeBox(gp_Pnt(-10, -10, -6), 20., 20., 6.).Shape(), 1.5, -4.25, 1.)
    assembly = tmp_path / "trial.SLDASM"
    assembly.write_text("trial", encoding="utf-8")
    root = dict(path=[], definition=f"{assembly}|A")
    snap = dict(ok=True, configuration="A", suppressed=[], native=[root], locations=[],
                native_sha256={str(assembly): _sha256(assembly)})
    exports = []
    screw = rounded_blank()
    for name, shape in [("Screw", screw), ("Plate", plate), ("Receiver", receiver)]:
        e = export(name, shape)
        exports.append(e)
        snap["native_sha256"][e["native"]] = e["native_sha256"]
        row = dict(path=[name], definition=e["native"]+"|A")
        snap["native"].append(row)
        matrix = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
        if name == "Screw":
            matrix[1][1] = matrix[2][2] = -1
            matrix[2][3] = 13.5
        snap["locations"].append(dict(row, matrix_mm=matrix))
    structure = tmp_path / "readback.json"
    structure.write_text(json.dumps(snap), encoding="utf-8")
    candidate = export("Measured", screw)
    measured = profile(reconstruct_faces(patches())).model_dump(mode="json")
    measured.update(sha256=candidate["native_sha256"], configuration="A")
    request = dict(basis="test", structure=str(structure), structure_sha256=_sha256(structure),
                   assembly_sha256=_sha256(assembly), configuration="A", exports=exports,
                   screws=["Screw"], clamped="Plate", receiver="Receiver", candidate=candidate,
                   candidate_profile=measured)
    source = dict(name="Plate", part_no="P", title="Plate", material="AL6061",
                  base=dict(type="extrude", profile=dict(shape="rect", width=20, height=20), thickness=16),
                  features=[dict(feature="hole", name="Holes", face="top", type="counterbore", size=4.8,
                                 counterbore=dict(diameter=7.6, depth=6.5), depth="through", positions=[[0, 0]])])
    limits = dict(basis="test", group="Holes", trial_name="Revised", revision="T2", max_depth_mm=10.5,
                  step_mm=.15, min_insertion_mm=2.5, min_reserve_mm=.2, min_floor_mm=2, min_side_wall_mm=2,
                  min_contact_mm2=10, min_head_recess_mm=.2, axial_error_mm=.2, grip_error_mm=.05,
                  wall_depth_loss_mm=.05, radial_loss_mm=.05, head_recess_loss_mm=.1)
    api = init(CadService(Policy(tmp_path, tmp_path/"release"), []))

    def run(**change):
        args = dict(request=request, plate=source, limits=dict(limits, **change),
                    drawing=dict(model="Plate", title_block=dict(revision="T1", approver="old", checker="old")))
        return asyncio.run(api.call_tool("cad_plan_screw_seat", args)).structured_content
    return run, source, request


def test_cut_moves_real_screw_and_emits_separate_specs(trial):
    run, source, _ = trial
    result = run()
    assert result["ok"], result.get("error")
    assert not result["production_release"] and not result["thread_fit_verified"]
    plan = result["rework"]
    assert (plan["axial_min_depth_mm"], plan["axial_max_depth_mm"]) == (8.7, 9.8)
    best = plan["proposed"]
    assert best["depth_mm"] == 9.2
    assert best["removed_mm3"] == pytest.approx(math.pi*(3.8**2-2.4**2)*2.7)
    assert best["matrices_mm"]["Screw"][2][3] == pytest.approx(10.8)
    assert best["insertion_min_mm"] == pytest.approx(3.0)
    assert best["reserve_min_mm"] == pytest.approx(.8)
    assert not best["checks"][0]["issues"]
    job = best["trial_job"]
    assert source["features"][0]["counterbore"]["depth"] == 6.5
    assert job["part"]["features"][0]["counterbore"]["depth"] == 9.2
    assert job["drawing"]["model"] == job["part"]["name"] == "Revised"
    assert job["drawing"]["title_block"]["designer"] == "AI"
    assert "approver" not in job["drawing"]["title_block"] and "checker" not in job["drawing"]["title_block"]
    assert job["drawing"]["notes"] == ["仅供几何试验，禁止投产。"]


@pytest.mark.parametrize("overrides,reason", [
    (dict(min_side_wall_mm=7), "stock_or_wall"),
    (dict(min_contact_mm2=30), "contact_or_collision"),
])
def test_geometric_rejection_after_numerical_screen(trial, overrides, reason):
    run, _, _ = trial
    plan = run(**overrides)["rework"]
    assert not plan["proposed"]
    assert [r["status"] for r in plan["trials"] if r["axial_margin_mm"] >= 0] == [reason]*8


def test_mismatched_source_or_unmeasured_trial_is_rejected(trial):
    run, source, req = trial
    source["features"][0]["positions"] = [[.1, 0]]
    assert not run()["ok"]
    source["features"][0]["positions"] = [[0, 0]]
    del req["candidate_profile"]
    assert not run()["ok"]


def test_back_pocket_cannot_hide_behind_nominal_grip():
    pytest.importorskip("OCP")
    from types import SimpleNamespace
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.seat_rework import _cut
    from cadmcp.learn.step_access import _cylinder

    # The extra hole approaches the bearing floor from the back without
    # touching either the central passage or the new counterbore.
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-10, -10, -5), 20., 20., 10.).Shape()
    for r, end in [(1.8, 6.), (3., 0.)]:
        plate = BRepAlgoAPI_Cut(plate, _cylinder((0, 0, 0), (0, 0, 1), r, -6., end)).Shape()
    args = ({"bolt": ((0, 0, 0), (0, 0, 1))}, SimpleNamespace(cbore=(6., 5.), drill=3.6),
            1.9, 2., 2.05)
    assert _cut(plate, *args) is not None
    pocket = _cylinder((2.4, 0, 0), (0, 0, 1), .25, 3., 6.)
    assert _cut(BRepAlgoAPI_Cut(plate, pocket).Shape(), *args) is None
