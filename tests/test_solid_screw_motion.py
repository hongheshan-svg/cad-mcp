import math
from itertools import product

import pytest

from cadmcp.ir.assembly_resolve import translate
from cadmcp.screw_motion import ScrewMotion, body_sweep, sweep_bounds, trajectory
from test_screw_motion import case


def test_solid_finds_collision_even_when_registered_corner_misses(svc, tmp_path, monkeypatch):
    data, run = case(tmp_path, monkeypatch, svc)
    # At a quarter turn the tracked far corner is still beyond the rib in X.
    data["points"]["corner"]["local_mm"][0] = 1
    assert run()["status"] == "points_only"
    out = run(solid_clearance_mm=.01)
    assert out["ok"] and out["status"] == "blocked"
    assert out["solid"]["hit"]["overlap_mm3"] > 0
    assert out["solid"]["hit"]["turns"] == .25
    assert not out["whole_body_verified"]
    with pytest.raises(ValueError, match="independent STEP"):
        ScrewMotion(**dict(data, configuration="cfg", points={}, solid_clearance_mm=0.))


def test_whole_body_only_and_nonzero_axis_origin(svc, tmp_path, monkeypatch):
    data, run = case(tmp_path, monkeypatch, svc)
    data.pop("points")
    pose = translate(1.5, -4., 7.)
    data.update(axis_origin_mm=[1.5, -4., 7.], obstacle_pose=pose, moving_pose=pose)
    assert run(solid_clearance_mm=0.)["solid"]["hit"]["turns"] == .25
    opposite = run(solid_clearance_mm=.1, spin="negative", max_checks=512)
    assert opposite["status"] == "clear" and opposite["whole_body_verified"]
    assert opposite["solid"]["method"] == "intervals" and not opposite["motion_authorized"]
    assert opposite["solid"]["clearance_lower_mm"] > .1
    assert run(solid_clearance_mm=.1, spin="negative", max_checks=8)["status"] == "unresolved"
    far = run(solid_clearance_mm=1., obstacle_pose=translate(0., 90., 0.))
    assert far["status"] == "clear" and not far["production_release"]
    assert far["solid"]["method"] == "swept_box"
    assert far["solid"]["checks"] == 0


def test_skew_sweep_box_includes_all_corners_and_both_spins(tmp_path, monkeypatch, svc):
    data, _ = case(tmp_path, monkeypatch, svc)
    data.update(axis=[-2/3, 1/3, 2/3], axis_origin_mm=[5, -3, 2], solid_clearance_mm=.1)
    corners = list(product([-1, 3], [4, 7], [-8, -3]))
    for spin in ("positive", "negative"):
        q = ScrewMotion(**dict(data, spin=spin))
        (lo, hi), radius = sweep_bounds(q, corners)
        for c in corners:
            at, speed = trajectory(q, c)
            assert speed <= math.hypot(math.tau*radius, q.lead_mm)+1e-9
            for i in range(121):
                assert all(a-1e-9 <= x <= b+1e-9 for a, b, x in zip(lo, hi, at(i/60)))


def test_false_containment_rechecked_only_for_disjoint_boxes(monkeypatch):
    pytest.importorskip("OCP")
    from OCP import BRepExtrema
    from OCP.TopAbs import TopAbs_SOLID
    from cadmcp.learn.translation import _gap
    from test_guide_travel import box

    actual = BRepExtrema.BRepExtrema_DistShapeShape

    def distance(a, b):
        result = actual(a, b)
        if a.ShapeType() == TopAbs_SOLID:
            return type("FalseInside", (), dict(IsDone=result.IsDone, NbSolution=result.NbSolution,
                                                Value=lambda self: 0., InnerSolution=lambda self: True))()
        return result

    monkeypatch.setattr(BRepExtrema, "BRepExtrema_DistShapeShape", distance)
    outer = box(0, 0, 0, 10, 10, 10)
    assert _gap(outer, box(1, 1, 1, 1, 1, 1)) == 0.
    assert _gap(outer, box(26, 1, 1, 1, 1, 1)) == pytest.approx(16.)


def test_uncertainty_prevents_clear_and_nominal_shortfall_blocks(tmp_path, monkeypatch, svc):
    data, _ = case(tmp_path, monkeypatch, svc)
    q = ScrewMotion(**dict(data, solid_clearance_mm=.2))
    assert body_sweep(q, 3., lambda t: (.21, 0.), .05)["status"] == "unresolved"
    assert body_sweep(q, 3., lambda t: (.14, 0.), .05)["status"] == "blocked"
    with pytest.raises(ValueError):
        body_sweep(q, 3., lambda t: (float("nan"), 0.), .05)
