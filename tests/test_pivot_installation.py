"""Real geometry for plate seating, intermediate obstacles, sequence and recovery."""
import base64
import hashlib

import pytest

pytest.importorskip("OCP")
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.pivot_joint import design_pivot_joint
from cadmcp.learn.pivot_trial import make_trial
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _write_step
from test_pivot_bore import blank, cut
from test_pivot_joint import request


@pytest.fixture(scope="module")
def models():
    base = blank()
    for r, z in ((3., -10), (5., 3)):
        axis = gp_Ax2(gp_Pnt(32, -5, z), gp_Dir(0, 0, 1))
        base = cut(base, BRepPrimAPI_MakeCylinder(axis, r, 10-z))
    _, parts = make_trial(base, (3, -5), 9, dict(
        diameter=39.96, length=12, bore=8.4, counterbore=14, depth=8.5, chamfer=1,
        socket_diameter=40, socket_depth=5, socket_chamfer=1, socket_outer=72,
        socket_thickness=20, pilot=6.8, head_diameter=13, head_height=8.1, shank=8))
    return {k: _write_step(s) for k, s in dict(
        base=base, plate=parts["Seat"], rod=_box(-8, 12, -90, 40, -70, -50),
        upper=_box(15, 25, -15, 10, 90, 96), post=_box(73, 80, -7, -3, 12, 25)).items()}


def run(models, obstacles=(), *, lift=10, **changes):
    def ref(name):
        return dict(file=name, sha256=hashlib.sha256(models[name]).hexdigest())

    def fixed(name):
        return dict(part=ref(name), pose=translate(0, 0, 0))

    def tool(dia, length):
        return dict(tip_mm=dia, extension_mm=length, barrel_mm=50, barrel_length_mm=50)

    install = dict(basis="test", plate=fixed("plate"), neighbors={k: fixed(k) for k in obstacles},
                   sides=["+X", "-Y"], clearance_mm=1., head_min_mm=7.8, min_support_mm2=500,
                   drivers=dict(short=tool(10, 8), long=tool(10, 18), fat=tool(14, 18)),
                   search=dict(step_mm=.5, steps=44)) | changes
    q = request(source=ref("base"), installation=install, side_lift_mm=lift)
    return design_pivot_joint(q, lambda item: models[item.file])[0]


def test_bottom_entry_and_tool_minimum(models):
    result = run(models, include_step=True)
    ins = result["installation"]
    assert len(ins["geometric_routes"]) == 6 and not ins["motion_authorized"]
    assert ins["seating"]["coupon_difference"]["same_solid"]
    assert ins["routes"]["preassembled:+X"]["base_gap_mm"] == pytest.approx(2.9)
    service = ins["bottom_service"]
    assert service["pin_clear"] and service["clear_drivers"] == ["long"]
    drivers = service["drivers"]
    assert drivers["fat"]["issues"] == ["tip_in_recess"] and "search" not in drivers["fat"]
    assert drivers["short"]["issues"] == ["barrel_path"]
    search = drivers["short"]["search"]
    assert search["min_extension_mm"] == 13 and search["last_rejected_mm"] == 12.5
    assert search["verified"]["clear"] and not search["adopted"]
    step = result["trial"]["installed"]
    assert step["readback"] and step["solid_count"] == 4
    assert hashlib.sha256(base64.b64decode(step["step_base64"])).hexdigest() == step["sha256"]


def test_midstroke_rod_and_overhead_conditions(models):
    ins = run(models, ["rod", "upper", "post"])["installation"]
    assert ins["geometric_routes"] == ["preassembled:-Y"]
    service = ins["bottom_service"]
    assert not service["pin_clear"] and not service["clear_drivers"]
    assert service["external_pin"]["readings"]["rod"]["overlap_mm3"] > 0
    for side, obstacle in (("top", "upper"), ("+X", "post")):
        check = ins["routes"]["preassembled:"+side]["neighbor_travel"]
        assert check["waypoints_clear"] and check["witness"]["obstacle"] == obstacle
        assert check["witness"]["overlap_mm3"] > 0
    path = ins["routes"]["preassembled:-Y"]
    assert path["reverse_offsets_mm"] == path["offsets_mm"][::-1]


def test_short_lift_is_not_a_global_veto(models):
    low = run(models, ["upper"], lift=4)
    assert low["installation"]["geometric_routes"] == ["plate_first:+X", "plate_first:-Y"]
    assert low["candidates"]["new"]["excluded_route"] == "preassembled_side"
    blocked = run(models, ["upper", "rod"], lift=4, include_step=True)
    assert blocked["reason"] == "installation_withheld" and "trial" not in blocked
    assert not blocked["installation"]["geometric_routes"]


@pytest.mark.parametrize("access", ["before_seating", "in_place"])
def test_counterbore_hidden_by_seated_plate(models, access):
    result = run(models, base_tools={"B": dict(center_mm=[32, -5], diameter_mm=8, access=access)})
    ins = result["installation"]
    assert ins["before_plate"] == ["B"]
    item = ins["base_tools"]["B"]
    assert item["clear_before"] and not item["clear_after"]
    assert item["blocked_by"]["Plate"]["overlap_mm3"] > 990
    assert ("trial" in result) == (access == "before_seating")


def test_oversized_driver_cannot_be_fixed_by_sequencing(models):
    result = run(models, base_tools={"B": dict(center_mm=[32, -5], diameter_mm=11, access="before_seating")})
    assert result["installation"]["base_tools"]["B"]["issues"] == ["tool_does_not_fit"]
    assert "trial" not in result


def test_wrong_plate_and_insufficient_land(models):
    with pytest.raises(ValueError, match="socket coupon"):
        run(models, plate=dict(part=dict(file="plate", sha256="a"*64), pose=translate(.1, 0, 0)))
    with pytest.raises(ValueError, match="overlap"):
        run(models, ["upper"], neighbors={k: dict(part=dict(file="upper", sha256="a"*64), pose=translate(0, 0, 0))
                                         for k in ("same1", "same2")})
    assert "trial" not in run(models, min_support_mm2=9000)
