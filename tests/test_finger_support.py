import base64
import hashlib
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_drawing, compile_part
from cadmcp.detailing import plan_part_drawing
from cadmcp.finger_support import AxialCase, TransferRest, common_pitch, receiver, screen_axial
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.step_pair import _read, _volume


def contacts(k):
    axis = [0, 0, -1]
    rows = []
    for sign in (1, -1):
        n = [0, -k/math.hypot(k, 1), sign/math.hypot(k, 1)]
        patch = dict(role="grip", product_normal=n, center_mm=[0, 0, sign*13], area_mm2=24)
        rows.append(dict(contact=dict(patches=[patch])))
    thrust = dict(direction="away_from_stop" if k < 0 else "toward_stop", stop_direction=[0, 1, 0])
    return rows, axis, thrust


def duty(phase="clamped", low=5, high=7, mu=.1):
    return AxialCase(phase=phase, low_N=low, high_N=high, friction_min=mu, away_N=1, basis="trial")


def test_wedge_against_angular_solution_and_air_loss():
    alpha = math.radians(1.5)
    cases = dict(dry=duty(), loss=duty("holding", 0, 0, 0), oily=duty(mu=0))
    report = screen_axial(*contacts(-math.tan(alpha)), cases)
    assert report["neutral_friction"] == pytest.approx(math.tan(alpha))
    assert report["untested_phases"] == ["stopping"] and not report["retention_verified"]
    rows = report["cases"]
    assert rows["dry"]["minimum_per_jaw_N"] == pytest.approx(.5/math.tan(math.atan(.1)-alpha))
    assert rows["dry"]["axial_deficit_N"] == pytest.approx(1-10*math.tan(math.atan(.1)-alpha))
    assert rows["loss"]["axial_deficit_N"] == 1
    assert rows["oily"]["minimum_per_jaw_N"] is None
    assert rows["oily"]["axial_deficit_N"] == pytest.approx(1+14*math.tan(alpha))
    assert screen_axial(*contacts(.02), cases)["cases"]["dry"]["status"] == "axial_margin"
    with pytest.raises(ValueError, match="reversed"):
        duty(low=8)


def test_decline_skew_normals_or_unknown_stop():
    rows, axis, stop = contacts(.02)
    rows[0]["contact"]["patches"][0]["product_normal"][0] = .1
    assert screen_axial(rows, axis, stop, {})["status"] == "unresolved"
    assert screen_axial([], axis, dict(direction="undetermined"), {})["status"] == "unresolved"


def config(**kw):
    return TransferRest(**(dict(basis="trial", part_no="REST-1", revision="T1", material="AL6061",
                                surface_treatment="trial", pitches_mm=[28, 22, 44], pad_diameter_mm=8,
                                pad_height_mm=9, thickness_mm=8, mount_pitch_mm=52, bore_mm=5.5,
                                mount_radius_mm=5, web_mm=3, radial_error_mm=.7, backing_mm=1.1, clearance_mm=.8) | kw))


def rest(*, obstacle=None, **kw):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    product = BRepPrimAPI_MakeBox(gp_Pnt(-23, -7, -13), 46, 14, 26).Shape()
    stages = dict(out=dict(part=(0, -.8, 0), fixture=(75, 0, 0)))
    other = obstacle or [-4, 38, 0, 4, 41, 3]
    obs = [("carrier", 0, other, "fixture", [0.]*3)]
    return receiver(config(**kw), *contacts(-.02), product, stages, "part", obs, True)


def test_two_pads_and_mounting_holes_after_reopen_with_fixed_counterexample():
    r = rest()
    assert not r["issues"] and r["selected_pitch_mm"] == 28
    assert r["layouts"][-1]["issues"] == ["tool_or_web"]
    assert r["layouts"][0]["edge_reserve_mm"] == pytest.approx([4.3, 4.3])
    assert r["fixed_rest_interference"]
    assert r["fixed_rest_overlap_mm3"]["out"] == pytest.approx(.8*math.pi*32)
    data = base64.b64decode(r["step_base64"], validate=True)
    assert hashlib.sha256(data).hexdigest() == r["step_sha256"]
    assert _volume(_read(data)) == pytest.approx(68*16*8+16*math.pi*(18-2.75**2))
    assert r["job"]["drawing"]["title_block"]["designer"] == "AI"
    spec = PartSpec(**r["job"]["part"])
    model = resolve_part(spec)
    ops = compile_part(spec, model)
    assert [op.args["center"][0] for op in ops if op.op == "sketch_circle"] == [-14., 14.]
    drawing = plan_part_drawing(DrawingSpec(**r["job"]["drawing"]), model)
    assert not drawing.missing_views
    ops = compile_drawing(drawing, spec.name+".SLDPRT")
    assert any(op.op == "through_hole_diameter" and op.args["diameter"] == 5.5 for op in ops)
    assert any(op.op == "leader_note" and "Φ8" in op.args["text"] for op in ops)
    assert not r["motion_authorized"] and not r["retention_verified"]


def test_backing_and_mid_motion_obstructions_withhold_outputs():
    blocked = rest(obstacle=[-40, -17, 0, -37, -14, 2])
    thin = rest(backing_mm=16)
    for result, issue in [(blocked, "surrounding_clearance_not_proven"), (thin, "insufficient_backing")]:
        assert result["issues"] == ["no_verified_layout"] and issue in result["layouts"][0]["issues"]
        assert "job" not in result and "step_base64" not in result


def test_common_rest_uses_weakest_case_and_incomplete_case_cannot_vote():
    def trial(margins):
        layouts = [dict(pitch_mm=p, issues=[], pad_contacts=[{}, {}], edge_reserve_mm=[g, g],
                        base_clearance_mm=6., sweep=dict(open=dict(lower_mm=4.))) for p, g in margins.items()]
        return dict(issues=[], receiver=dict(layouts=layouts))

    a, b = trial({28: .3, 22: 1.4}), trial({28: 5, 22: 2.5})
    _, pick = common_pitch(config(), dict(first=a, second=b))
    assert pick["pitch_mm"] == 22
    _, pick = common_pitch(config(), dict(first=a, second=trial({28: 1.2, 22: .3001})))
    assert pick["pitch_mm"] == 28
    _, pick = common_pitch(config(), dict(first=a, second=dict(issues=["mount_changed"])))
    assert pick is None
