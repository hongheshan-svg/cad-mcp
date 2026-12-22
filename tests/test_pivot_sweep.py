import asyncio
import hashlib
from itertools import product
import math

import pytest

from cadmcp.gateway import server
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.pivot_sweep import sweep
from cadmcp.learn.step_pair import _bounds
from cadmcp.pivot_sweep import PivotSweep, swept_box, transform
from test_guide_travel import box


def test_route_from_registered_step_without_specs():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    advice = plan_workflow([], Library.default(), activities=["pivot-sweep"])
    assert "motion#独立转轴与实体全程净距" in advice["topics"]
    assert advice["activities"]["suggested_tools"] == ["cad_check_pivot_sweep", "cad_fit_end_clearance"]


@pytest.mark.parametrize("axis", range(3))
@pytest.mark.parametrize("rotation", [-171., 135.])
def test_envelope_contains_entire_off_center_arc(axis, rotation):
    b = ((-3., 2., 4.), (4., 5., 9.))
    pivot = (3., -7., 11.)
    (lo, hi), _ = swept_box(b, axis, pivot, (0., rotation))
    for i in range(181):
        matrix = transform(axis, pivot, rotation*i/180)
        for point in product(*zip(*b)):
            for j, row in enumerate(matrix):
                coordinate = sum(x*y for x, y in zip(row, (*point, 1.)))
                assert lo[j]-1e-9 <= coordinate <= hi[j]+1e-9


@pytest.fixture
def scene(svc, monkeypatch):
    pytest.importorskip("OCP")
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Sweep")

    def make(x, y, *, independent=False, pair_budget=65, size=.4, angle=90.):
        bodies = dict(Panel=box(10-size/2, -size/2, 0, size, size, 2),
                      Post=box(x-size/2, y-size/2, .5, size, size, 1))
        _, raw = _roundtrip(bodies)
        path = svc._session().work/"swing.step"
        path.write_bytes(raw)
        groups = [dict(name="Left", members=["Panel"], pivot_mm=[0, 0, 0], turn_deg=angle)]
        if independent:
            groups.append(dict(name="Right", members=["Post"], pivot_mm=[x+5, y, 0], turn_deg=-90))
        req = PivotSweep(basis="bound", scene=dict(file=str(path), sha256=hashlib.sha256(raw).hexdigest()),
                         axis="Z", bounds_mm={k: _bounds(v) for k, v in bodies.items()}, groups=groups,
                         clearance_mm=.05, loss_mm=.01, pair_budget=pair_budget)
        return req, raw

    return make


def test_mid_swing_collision_with_clear_stops(scene):
    req, _ = scene(10/math.sqrt(2), 10/math.sqrt(2))
    result = asyncio.run(server.mcp.call_tool("cad_check_pivot_sweep", dict(
        request=req.model_dump(mode="json")))).structured_content
    assert result["ok"] and result["summary"] == {"collision": 1}
    row, = result["pairs"]
    assert all(p["gap_mm"] > 7. for p in row["probes"][:2])
    assert row["witness"]["degrees"] == {"Left": 45.}
    assert row["witness"]["overlap_mm3"] > .1
    shift = row["envelope_shift"]
    assert shift["pair_only"] and shift["move_pivot_with_group"]
    assert shift["positive_mm"][2] == pytest.approx(1.56)
    assert shift["negative_mm"][2] == pytest.approx(-1.56)
    assert not result["motion_authorized"] and not result["production_release"]


def test_independent_not_just_simultaneous(scene):
    req, raw = scene(0., 10., independent=True)
    result = sweep(req, raw)
    row, = result["pairs"]
    assert row["status"] == "collision"
    assert row["witness"]["degrees"] == {"Left": 90., "Right": 0.}
    assert all(r["gap_mm"] > 1. for r in row["probes"] if sum(r["degrees"].values()) == 0.)


def test_subdivision_detects_between_samples_or_holds(scene):
    angle = math.radians(22.5)
    req, raw = scene(10*math.cos(angle), 10*math.sin(angle))
    row, = sweep(req, raw)["pairs"]
    assert all(p["gap_mm"] > 1. for p in row["probes"])
    assert row["status"] == "collision" and row["witness"]["degrees"] == {"Left": 22.5}
    angle = math.radians(5.625)
    req, raw = scene(10*math.cos(angle), 10*math.sin(angle), pair_budget=5)
    row, = sweep(req, raw)["pairs"]
    assert row["status"] == "unresolved" and row["reason"] == "sample_budget"


def test_single_point_contact_is_not_a_clearance(scene):
    req, raw = scene(10.4, 0.)
    row, = sweep(req, raw)["pairs"]
    assert row["status"] == "clearance_hold" and row["witness"]["gap_mm"] < 1e-6
    assert row["witness"]["overlap_mm3"] == 0


def test_proof_and_identity(scene):
    req, raw = scene(6., 6.)
    row, = sweep(req, raw)["pairs"]
    assert row["status"] == "bounded_clear" and .06 < row["lower_bound_mm"] < 1.6
    with pytest.raises(ValueError, match="digest"):
        sweep(req, raw+b"x")
    with pytest.raises(ValueError, match="distinct"):
        PivotSweep(**{**req.model_dump(), "groups": req.groups*2})


@pytest.mark.parametrize("axis", range(3))
@pytest.mark.parametrize("orientation", [-1, 1])
def test_opening_bound_for_mirrored_seats(scene, axis, orientation):
    from cadmcp.learn.pivot_seat import review
    from cadmcp.pivot_sweep import SwingGroup

    u, v = (axis+1) % 3, (axis+2) % 3
    def part(low, high):
        pt, size = [0.]*3, [2.]*3
        pt[u], pt[v], size[u] = low, 8. if orientation > 0 else -10., high-low
        return box(*pt, *size)
    src = {"Panel": part(0., 1.), "Seat": part(-1., 0.)}
    group = SwingGroup(name="Leaf", members=["Panel"], pivot_mm=[0., 0., 0.],
                       turn_deg=-90.*orientation)
    row = dict(pair=["Seat", "Panel"], axes=["Leaf"], status="clearance_hold",
               probes=[dict(degrees={"Leaf": 0.}, gap_mm=0., overlap_mm3=0.)])
    boxes = {k: _bounds(o) for k, o in src.items()}
    result = review(row, {"Panel": group}, axis, src, boxes, .2)
    assert result["status"] == "opening_bound" and result["initial_patch_mm2"] == pytest.approx(4.)
    assert result["sine_coefficient_mm"] == pytest.approx(8.)
    assert result["stop_to_panel_edge_mm"] == pytest.approx(0.)
    assert result["clearance_from_deg"] > 0. and result["tail_lower_bound_mm"] > .2
    group.turn_deg *= -1
    assert review(row, {"Panel": group}, axis, src, boxes, .2)["status"] == "unresolved"


def test_sliding_contact_not_waived(scene):
    req, _ = scene(2., 1.)
    _, raw = _roundtrip(dict(Panel=box(-1, -1, 0, 2, 2, 2), Post=box(-2, -2, -1, 4, 4, 1)))
    req.scene.sha256 = hashlib.sha256(raw).hexdigest()
    req.bounds_mm = dict(Panel=((-1., -1., 0.), (1., 1., 2.)), Post=((-2., -2., -1.), (2., 2., 0.)))
    req.inspect_seats = True
    result = sweep(req, raw)
    assert result["seat_summary"] == {"sliding_risk": 1}
    assert result["status"] == "hold" and result["summary"]["clearance_hold"] == 1


def test_full_stop_margin_includes_inner_boundaries(scene):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.pivot_seat import _patch

    panel = box(0, 0, 0, 2, 10, 10)
    stop = box(-1, 4, 4, 1, 2, 2)
    detail = {}
    assert _patch(panel, stop, 0, 1, 0., detail=detail) == pytest.approx(4.)
    assert detail["stop_to_panel_edge_mm"] == pytest.approx(4.)
    hole = box(-1, 6.25, 4, 4, 2, 2)
    drilled = BRepAlgoAPI_Cut(panel, hole).Shape()
    detail = {}
    _patch(drilled, stop, 0, 1, 0., detail=detail)
    assert detail["stop_to_panel_edge_mm"] == pytest.approx(.25)
    detail = {}
    assert _patch(drilled, box(-1, 5, 4, 1, 2, 2), 0, 1, 0., detail=detail) == pytest.approx(2.5)
    assert "stop_to_panel_edge_mm" not in detail
