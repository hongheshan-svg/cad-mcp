import asyncio
import math

import pytest

from cadmcp.changeset import _sha256
from cadmcp.ir.assembly_resolve import identity
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.screw_motion import ScrewMotion, trajectory, witness
from test_guide_travel import box


def case(tmp_path, monkeypatch, svc):
    pytest.importorskip("OCP")
    from cadmcp.gateway import server

    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)

    def source(name, shape):
        path = tmp_path/(name+".step")
        path.write_bytes(_roundtrip({name: shape})[1])
        return dict(file=str(path), sha256=_sha256(path))

    q = dict(basis="fixed elbow test", axis=[1, 0, 0], axis_origin_mm=[0, 0, 0], lead_mm=4, turns=2,
             spin="positive", moving_pose=identity(), obstacle_pose=identity(), position_error_mm=0,
             moving=source("elbow", box(0, 12, 0, 1, 1, 1)),
             obstacle=source("rib", box(.9, -1, 11, .2, 2, 2)),
             points={"corner": dict(local_mm=[0, 12, 0])})

    def run(**updates):
        return asyncio.run(server.mcp.call_tool("cad_check_screw_motion",
                                                 {"request": dict(q, **updates)})).structured_content
    return q, run


def test_whole_turns_miss_penetration_and_reversed_spin_passes_the_selected_point(tmp_path, monkeypatch, svc):
    q, run = case(tmp_path, monkeypatch, svc)
    trial = run()
    assert trial["ok"], trial
    report = trial["points"]["corner"]
    assert all(x["signed_gap_mm"] > 10 for x in report["whole_turns"])
    assert trial["status"] == "blocked"
    assert report["hit"]["point_mm"] == pytest.approx([1, 0, 12])
    assert report["hit"]["signed_gap_mm"] == pytest.approx(-.1)
    a, b = report["hit"]["inside_turns_open"]
    assert a < .25 < b
    opposite = run(spin="negative")
    assert opposite["status"] == "points_only" and not opposite["motion_authorized"]
    assert run(position_error_mm=.101)["status"] == "unresolved"
    assert not run(points={"bad": dict(local_mm=[0, 12.5, 0])})["ok"]
    assert not run(obstacle=dict(q["obstacle"], sha256="0"*64))["ok"]


def test_interval_refinement_finds_thin_wall_off_cardinal_angles(tmp_path, monkeypatch, svc):
    data, _ = case(tmp_path, monkeypatch, svc)
    data.update(axis=[0, 0, 1], axis_origin_mm=[2, -1, 1], turns=1)
    q = ScrewMotion(**data)
    point, speed = trajectory(q, (14., -1., 3.))
    assert point(.25) == pytest.approx((2, 11, 4))
    assert speed == pytest.approx(math.hypot(24*math.pi, 4))
    target = point(43/256)
    measure = lambda p: math.dist(p, target)-.002
    assert witness(q, (14., -1., 3.), measure, .0001)["status"] == "penetration"
    q.max_checks = 8
    assert witness(q, (14., -1., 3.), measure, .0001)["status"] == "unresolved"


def test_installed_port_can_invalidate_the_end_pose_trial(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from test_pusher_thread import setup_trial

    spec, run = setup_trial(tmp_path, monkeypatch)

    def solid(name, shape):
        path = tmp_path/(name+".step")
        path.write_bytes(_roundtrip({name: shape})[1])
        return dict(file=str(path), sha256=_sha256(path))

    spec["pusher"]["thread"]["turn_path"] = dict(
        basis="rigid side fitting", spin="positive", position_error_mm=.001,
        moving=solid("elbow", box(17.5, 2.5, 1.5, 1, 1, 1)), moving_pose=identity(),
        points={"tip": dict(local_mm=[17.5, 2.5, 1.5])},
        obstacle=solid("stop", box(17.65, .4, 3.4, .2, .2, .2)), obstacle_pose=identity())
    result = run()
    assert result["ok"], result
    landing = result["landing"]
    assert landing["trial_frame"] == "saved" and not landing["thread"]["trial"]
    assert landing["thread"]["issues"] == [dict(reason="turn_obstruction")]
    check, = landing["thread"]["turn_checks"]
    assert check["turns"] == 2
    assert check["points"]["tip"]["hit"]["point_mm"] == pytest.approx([17.75, .5, 3.5])
    assert all("turn_obstruction" in row["issues"] for row in landing["thread"]["comparisons"][1:])


def test_zero_axis_or_partial_saved_display_input_rejected(tmp_path, monkeypatch, svc):
    q, _ = case(tmp_path, monkeypatch, svc)
    with pytest.raises(ValueError):
        ScrewMotion(**dict(q, axis=[0., 0., 0.]))
    with pytest.raises(ValueError):
        ScrewMotion(**dict(q, configuration="Main"))
