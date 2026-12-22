"""Disassembly cannot silently replace a drive-only or an in-place requirement."""
import base64
import hashlib
import json

import pytest

pytest.importorskip("OCP")
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.pivot_removal import plan_pivot_removal
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _write_step
from cadmcp.pivot_removal import PivotRemoval
from test_access_revision import example
from test_pivot_bore import cut
from test_pivot_installation import models


def scenario(models):
    joint = example(models).joint.model_dump()
    a = joint["installation"]
    a["base_tools"]["S1"]["access"] = "before_seating"
    axis = gp_Ax2(gp_Pnt(32, -5, -40), gp_Dir(0, 0, 1))
    support = cut(_box(23, 41, -16, 6, -39, -9), BRepPrimAPI_MakeCylinder(axis, 2.1, 35))
    data = _write_step(support)
    a["neighbors"]["rib"] = dict(part=dict(file="rib", sha256=hashlib.sha256(data).hexdigest()),
                                 pose=translate(0, 0, 0))
    return dict(joint=joint, basis="isolated", receivers={"S1": "rib"}, pilot_mm=4.2, shank_mm=5.,
                length_mm=23., head_mm=8., head_height_mm=5., radial_error_mm=.1, axial_error_mm=.2,
                barrel_mm=16., extension_mm=15., drop_mm=12., overhead_xy_mm=[-40, -45, 45, 40],
                projection_mm=10., travel_mm={"+X": 90., "-X": 90.}, grid_mm=1.,
                obstacles_mm={}, include_step=True), dict(models, rib=data)


def solve(models, **changes):
    raw, blobs = scenario(models)
    q = PivotRemoval.model_validate(raw | changes)
    report = plan_pivot_removal(q, lambda ref: blobs[ref.file])
    assert q == PivotRemoval.model_validate(raw | changes)
    json.dumps(report, allow_nan=False)
    return report


def test_replay_extracts_whole_screw_in_world_frame(models):
    r = solve(models)
    assert not r["issues"] and r["trial_side"] == "+X"
    assert r["initial_access"]["S1"]["blocked_by"]["Plate"]["overlap_mm3"] > 0
    assert r["sites"]["S1"]["nominal_thread_overlap_mm3"] > 0
    assert r["sites"]["S1"]["tail_above_base_lower_mm"] > 1.
    assert r["lower_path_mm"] == [(0, 0, 0), (0, 0, -12), (23, 0, -12)]
    for key in ("initial", "extracted"):
        state = r[key]
        assert state["readback"] and state["solid_count"] == 6
        assert hashlib.sha256(base64.b64decode(state["step_base64"])).hexdigest() == state["sha256"]
    final = r["extracted"]
    assert set(final["unchanged"]) == {"Plate", "Screw", "Pivot"}
    assert final["moved"]["Fixed/Base"] == final["moved"]["Fixed/rib"] == [23, 0, -12]
    assert final["bounds_mm"]["Gauge/S1"][0][2] > final["bounds_mm"]["Fixed/Base"][1][2]+1
    assert not any(r[k] for k in ("motion_authorized", "purchase_authorized", "production_release",
                                   "thread_verified", "assembly_release"))


@pytest.mark.parametrize("changes,issue", [
    (dict(travel_mm={"+X": 22}), "no_side_travel"),
    (dict(drop_mm=11.), "insufficient_drop"),
    (dict(length_mm=43.), "S1:pilot_depth_or_entry"),
    (dict(length_mm=8.), "S1:pilot_depth_or_entry"),
    (dict(pilot_mm=4.5), "S1:missing_or_ambiguous_pilot"),
    (dict(extension_mm=7.), "S1:barrel_reach"),
    (dict(head_height_mm=6.), "S1:head_projection"),
    (dict(head_mm=9.9), "S1:radial_clearance"),
    (dict(projection_mm=6.), "projection_understated"),
    (dict(overhead_xy_mm=[-20, -45, 45, 40]), "overhead_bounds:Plate"),
])
def test_refuse_bad_geometry(models, changes, issue):
    r = solve(models, **changes)
    assert issue in r["issues"] and "extracted" not in r


@pytest.mark.parametrize("obstacle,phase", [
    ([[55, -10, 100], [57, 0, 107]], "extraction"),
    ([[55, -10, -15], [57, 0, -10]], "transfer"),
])
def test_keepout_changes_side(models, obstacle, phase):
    r = solve(models, obstacles_mm={"guard": obstacle}, include_step=False)
    assert not r["issues"] and r["trial_side"] == "-X"
    assert r["travel"]["+X"]["obstacles"]["guard"]["phase"] == phase
    assert "step_base64" not in r["extracted"]


def test_do_not_relax_input(models):
    raw, _ = scenario(models)
    raw["joint"]["installation"]["base_tools"]["S1"]["access"] = "in_place"
    with pytest.raises(ValueError, match="in-place"):
        PivotRemoval.model_validate(raw)
