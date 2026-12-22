import math
import random
from itertools import combinations, pairwise

import pytest

from cadmcp.drill_route import DrillRoute, FixtureBound, _tree, plan_drill_route
from cadmcp.gateway import server
from cadmcp.ir import AssemblySpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_drill_backing import source


def bound(x=-1, y=-10, u=1, v=1, z=10):
    return dict(low_mm=[x, y], high_mm=[u, v], top_mm=z)


def setup(block, risk=1, cost=20, manufacture=1, installation=1):
    return dict(bounds={"clamp": block}, residual_risk=risk, total_cost_minor=cost,
                manufacturing_difficulty=manufacture, installation_difficulty=installation)


def request(**options):
    limits = dict(basis="trial", stock_mm=[13.45, 13.55], cutter_mm=[4.6, 4.624],
                  included_angle_deg=[117, 119], depth_error_mm=0, exit_diameter_mm=[1.6, 2.65],
                  point_feed=dict(increment_mm=.01, tip_error_mm=.02, back_clearance_mm=6.45, min_gap_mm=.3))
    return DrillRoute(**(dict(limits=limits, basis="trial", trial_prefix="Test", home_mm=[0, 11],
                              holder=dict(chuck=dict(start_min_mm=27, diameter_max_mm=18)),
                              radial_error_mm=.3, lift_error_mm=.05, min_gap_mm=.5, lift_increment_mm=.1,
                              max_lift_mm=8, setups=dict(bypass=setup(bound()))) | options))


@pytest.mark.parametrize("face", ["top", "bottom"])
def test_continuous_crossing_with_clear_endpoints_and_checked_return(face):
    part, _ = source(face)
    r = server.cad_plan_drill_route(part, "Points", request())
    assert r["ok"] and not r["production_release"] and not r["purchase_authorized"]
    assert r["face"] == face and r["axes"] == ["x", "y"]
    assert r["max_tip_depth_mm"] == 14.16
    row = r["setups"]["bypass"]
    assert row["input_order"]["lift_mm"] == 10.6 and not row["input_order"]["within_travel"]
    assert row["minimum_lift"]["lift_mm"] == .6
    assert [v["node"] for v in row["visits"]] == [0, 1, 0, 2, 0]
    assert [v["node"] for v in row["visits"] if v["drill"]] == [1, 2]
    proof = r["sweep_trial"]
    assert proof["clearance_volumes_only"] and not proof["production_release"]
    assert proof["trials"]["Original"]["radial_gap_mm"] < 0 < proof["trials"]["Bypass"]["radial_gap_mm"]
    for leg in proof["trials"].values():
        spec = AssemblySpec(**leg["assembly"])
        assert spec.components[1].place.mode == "offset_csys"
        model = resolve_part(PartSpec(**leg["swept"]))
        assert model.profile.data["width"] == pytest.approx(6.224)
        dist = math.dist(r["nodes_mm"][leg["start"]], r["nodes_mm"][leg["end"]])
        assert model.profile.data["length"] == pytest.approx(dist+6.224)


def test_feed_support_and_holder_are_checked_before_ranking():
    part, _ = source()
    r = plan_drill_route(part, "Points", request(setups=dict(
        under=setup(bound(8.5, -1, 10.5, 1, -13.8), 0, 1),
        holder=setup(bound(z=14), 0, 1),
        wall=setup(bound(y=-14, v=14), 0, 1),
        low=setup(bound(z=1), 3, 1), high=setup(bound(), 1, 25),
        other=setup(bound(), 1, 25, 2), hard=setup(bound(), 1, 25, 1, 2))))
    assert r["comparison"]["preferred"] == ["high"]
    assert r["setups"]["under"]["conflicts"][0]["shortfall_mm"] == pytest.approx(.86)
    assert r["setups"]["holder"]["conflicts"][0]["holder"] == "chuck"
    assert r["setups"]["wall"]["status"] == "lift_conflict"
    assert len(r["comparison"]["comparisons"]) == 4


def test_holder_to_stock_and_lift_rounding():
    part, _ = source()
    near = request(holder=dict(nose=dict(start_min_mm=14.5, diameter_max_mm=5)))
    conflict = plan_drill_route(part, "Points", near)["setups"]["bypass"]["conflicts"][0]
    assert conflict["obstacle"] is None and conflict["shortfall_mm"] == pytest.approx(.16)
    for limit, passed in [(.6499, False), (.65, True)]:
        row = plan_drill_route(part, "Points", request(max_lift_mm=limit))["setups"]["bypass"]
        assert row["minimum_lift"]["within_travel"] is passed
        assert ("visits" in row) is passed


def test_pending_and_invalid_inputs_never_produce_a_motion_plan():
    part, _ = source()
    r = request()
    r.limits.point_feed.back_clearance_mm = .1
    result = plan_drill_route(part, "Points", r)
    assert result["status"] == "axial_review_required" and not result["setups"]
    r.limits.stock_mm = (8, 9)
    assert "stock" in server.cad_plan_drill_route(part, "Points", r)["error"]["message"]
    with pytest.raises(ValueError):
        FixtureBound(**bound(u=-2))
    with pytest.raises(ValueError):
        request(setups={})
    r = request(setups=dict(a=setup(bound()), b=setup(bound(), cost=None)))
    report = plan_drill_route(part, "Points", r)
    assert report["status"] == "incomplete_comparison" and "sweep_trial" not in report


def test_closed_walk_matches_independent_connectivity_threshold():
    rng = random.Random(106)
    for size in range(2, 12):
        points = [(rng.random(), rng.random()) for _ in range(size)]
        for _ in range(20):
            edges = {ij: {"lift_mm": rng.randrange(1, 8)} for ij in combinations(range(size), 2)}
            nodes = _tree(points, edges)
            assert nodes[0] == nodes[-1] == 0 and set(nodes) == set(range(size))
            peak = max(edges[min(i, j), max(i, j)]["lift_mm"] for i, j in pairwise(nodes))
            # If a lower peak were possible, every node would be reachable without any peak edge.
            seen = {0}
            for _ in points:
                for pair, row in edges.items():
                    if seen.intersection(pair) and row["lift_mm"] < peak:
                        seen.update(pair)
            assert len(seen) < size
