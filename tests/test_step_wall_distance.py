"""Optional solid-level controls independent of the archived STEP models."""
import math
from types import SimpleNamespace

import pytest

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

from cadmcp.learn.step_wall_distance import _segment, wall_distances


def drill(shape, entry, direction, depth, radius=2.1):
    axis = gp_Dir(*direction)
    start = [p-n for p, n in zip(entry, direction)]
    end = [p+depth*n for p, n in zip(entry, direction)]
    height = radius / math.tan(math.radians(59))
    cylinder = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(*start), axis), radius, depth+1).Shape()
    cone = BRepPrimAPI_MakeCone(gp_Ax2(gp_Pnt(*end), axis), radius, 0., height).Shape()
    tool = BRepAlgoAPI_Fuse(cylinder, cone).Shape()
    site = SimpleNamespace(entry_mm=entry, inward=direction, drill_diameter_mm=radius*2)
    row = dict(straight_mm=depth, apex_mm=[p+height*n for p, n in zip(end, direction)])
    return BRepAlgoAPI_Cut(shape, tool).Shape(), site, row


def test_off_apex_minimum_between_perpendicular_blind_pilots():
    block = BRepPrimAPI_MakeBox(60., 60., 20.).Shape()
    block, a, first = drill(block, [29.9, 0., 10.], [0., 1., 0.], 19.8, radius=3.4)
    block, b, second = drill(block, [0., 24., 10.], [1., 0., 0.], 22., radius=3.4)
    one = wall_distances(block, a, first)["straight"]
    two = wall_distances(block, b, second)["tip"]
    # In the common section the point (26.5,19.8) projects onto the
    # generator starting at (22,20.6) with direction (cos 59, sin 59).
    angle = math.radians(59)
    expected = 4.5*math.sin(angle) + .8*math.cos(angle)
    assert one["distance_mm"] == pytest.approx(expected)
    assert one["target"] == "GeomAbs_Cone"
    assert two["target"] == "GeomAbs_Cylinder"
    assert one["from_mm"] == pytest.approx(two["to_mm"])
    assert one["to_mm"] == pytest.approx(two["from_mm"])
    assert two["distance_mm"] == pytest.approx(expected)
    assert math.dist(second["apex_mm"], two["from_mm"]) > 1
    assert one["segment"] == two["segment"] == "inside_sample_no_crossing"


def test_opposite_plane_and_wrong_apex():
    block = BRepPrimAPI_MakeBox(30., 30., 16.).Shape()
    shape, site, row = drill(block, [15., 15., 0.], [0., 0., 1.], 12.)
    result = wall_distances(shape, site, row)
    assert result["straight"]["distance_mm"] == pytest.approx(4.)
    assert result["tip"]["distance_mm"] == pytest.approx(16-row["apex_mm"][2])
    assert wall_distances(shape, site, dict(row, apex_mm=[15, 15, 14])) is None


def test_segment_with_internal_void_even_when_midpoint_is_solid():
    block = BRepPrimAPI_MakeBox(30., 30., 16.).Shape()
    shape, _, _ = drill(block, [5., 15., 0.], [0., 0., 1.], 12.)
    assert _segment(shape, [0, 15, 5], [30, 15, 5]) == "boundary_or_unresolved"
    assert _segment(shape, [0, 15, 5], [10, 15, 5]) == "midpoint_not_inside"
    assert _segment(shape, [0, 15, 5], [0, 15, 5]) == "contact_or_unresolved"


@pytest.mark.parametrize("pitch,expected", [(5.2, "unverified"), (4.8, "annulus_mismatch")])
def test_major_envelopes_on_same_occurrence_are_checked_together(pitch, expected):
    from cadmcp.learn.step_wall_distance import thread_checks

    block = BRepPrimAPI_MakeBox(30., 30., 20.).Shape()
    sites, specs, pilots = [], [], []
    for i in range(2):
        block, site, row = drill(block, [10.+pitch*i, 15., 0.], [0., 0., 1.], 12.4)
        sites.append(site)
        pilots.append(dict(site=i, status="matched", role="drill", **row))
        specs.append(SimpleNamespace(site=i, tap="A", major_mm=5., depth_mm=10.))
    scene = SimpleNamespace(sites=sites, thread_envelopes=specs)
    first, second = thread_checks({"A": block}, scene, pilots)
    assert second["status"] == expected
    if expected == "unverified":
        # Equal depths put the residual pilot's nearest segment on the
        # annular shoulder. The major-wall gap alone cannot verify it.
        for check in (first, second):
            assert check["surface_distances"]["straight"]["segment"] == "midpoint_not_inside"
            assert check["removed_mm3"] == pytest.approx(math.pi*(2.5**2-2.1**2)*10)
            assert check["surface_distances"]["major"]["distance_mm"] == pytest.approx(.2)
    else:
        assert first["status"] == "unverified"
        assert second["removed_mm3"] < second["expected_annulus_mm3"]


def test_single_major_envelope_keeps_drill_tip_and_residual_pilot():
    from cadmcp.learn.step_wall_distance import thread_checks

    block = BRepPrimAPI_MakeBox(20., 20., 20.).Shape()
    shape, site, drill_row = drill(block, [6., 10., 0.], [0., 0., 1.], 12.4)
    spec = SimpleNamespace(site=0, tap="A", major_mm=5., depth_mm=10.)
    scene = SimpleNamespace(sites=[site], thread_envelopes=[spec])
    pilot = dict(site=0, role="drill", status="matched", **drill_row)
    result, = thread_checks({"A": shape}, scene, [pilot])
    assert result["status"] == "measured"
    for name, distance in [("major", 3.5), ("straight", 3.9), ("tip", 3.9)]:
        assert result["surface_distances"][name]["distance_mm"] == pytest.approx(distance)


def test_reverse_query_preserves_endpoint_order_and_double_failure_stays_unverified(monkeypatch):
    from cadmcp.learn import step_wall_distance as module
    from OCP.TopAbs import TopAbs_COMPOUND

    query = module.BRepExtrema_DistShapeShape

    def reverse_only(a, b):
        if a.ShapeType() == TopAbs_COMPOUND:
            raise module.StdFail_NotDone()
        return query(a, b)

    block = BRepPrimAPI_MakeBox(30., 30., 16.).Shape()
    shape, site, row = drill(block, [15., 15., 0.], [0., 0., 1.], 12.)
    monkeypatch.setattr(module, "BRepExtrema_DistShapeShape", reverse_only)
    result = wall_distances(shape, site, row)["tip"]
    assert result["reverse_query"]
    assert result["from_mm"] == pytest.approx(row["apex_mm"])
    assert result["to_mm"] == pytest.approx((15, 15, 16))

    def fail(a, b):
        raise module.StdFail_NotDone()

    monkeypatch.setattr(module, "BRepExtrema_DistShapeShape", fail)
    assert wall_distances(shape, site, row) is None


def test_orthogonal_shoulder_needs_actual_overlap_and_reciprocal_endpoints():
    from cadmcp.learn.step_wall_distance import thread_checks, _verify_reciprocal

    block = BRepPrimAPI_MakeBox(56., 18., 36.).Shape()
    block, a, first = drill(block, [25., 18., 18.], [0., -1., 0.], 11., radius=1.65)
    block, b, second = drill(block, [0., 9., 18.], [1., 0., 0.], 19., radius=3.4)
    specs = [SimpleNamespace(site=i, tap="A", major_mm=d, depth_mm=h)
             for i, d, h in [(0, 4., 9.), (1, 8., 15.)]]
    pilots = [dict(site=i, status="matched", role="drill", **row)
              for i, row in enumerate([first, second])]
    scene = SimpleNamespace(sites=[a, b], thread_envelopes=specs)
    small, big = thread_checks({"A": block}, scene, pilots)
    assert big["status"] == "measured"
    assert small["status"] == "measured_with_shoulder" and small["reciprocal_site"] == 1
    straight = small["surface_distances"]["straight"]
    overlap = straight["shoulder_overlap"]
    assert overlap["shoulder_mm"] == pytest.approx(.35)
    assert overlap["split_mm"] == pytest.approx((23., 9., 18.))
    span = 25 - 2 - 19 - 3.4/math.tan(math.radians(59))
    assert overlap["interior_span_mm"] == pytest.approx(span)
    assert straight["distance_mm"] == pytest.approx(span + .35)
    # A missing, ambiguous or displaced reverse witness must leave the raw flag intact.
    small["status"] = "unverified"
    del small["reciprocal_site"]
    _verify_reciprocal([small])
    assert small["status"] == "unverified"
    _verify_reciprocal([small, big, dict(big, site=2)])
    assert small["status"] == "unverified"
    big["surface_distances"]["tip"]["from_mm"] = (0, 0, 0)
    _verify_reciprocal([small, big])
    assert small["status"] == "unverified"


@pytest.mark.parametrize("direction,entry", [([0., 0., 1.], [15., 15., 0.]),
                                             ([0., -1., 0.], [15., 30., 15.])])
def test_axial_stock_parallel_backface_and_wrong_tip(direction, entry):
    from cadmcp.learn.step_axial_stock import axial_stock

    block = BRepPrimAPI_MakeBox(30., 30., 30.).Shape()
    shape, site, drill_row = drill(block, entry, direction, 12.)
    result = axial_stock(shape, site, drill_row)
    assert result["status"] == "measured" and not result["production_release"]
    expected = 30-math.dist(entry, drill_row["apex_mm"])
    assert result["axis_mm"] == pytest.approx(expected)
    assert result["full_disk_mm"] == pytest.approx(expected)
    assert result["off_axis_loss_mm"] == pytest.approx(0, abs=1e-6)
    assert axial_stock(shape, site, dict(drill_row, apex_mm=entry))["status"] == "inconsistent_tip"


@pytest.mark.parametrize("pocket_start,expected", [(18., "measured"), (13., "no_full_disk_at_tip")])
def test_axial_stock_detects_off_axis_internal_pocket(pocket_start, expected):
    from cadmcp.learn.step_axial_stock import axial_stock

    block = BRepPrimAPI_MakeBox(30., 30., 30.).Shape()
    # The narrow cavity misses the axis, begins beyond the cone at this radius
    # and ends before the back face. A single axis ray sees only the back face.
    pocket = BRepPrimAPI_MakeBox(gp_Pnt(16.8, 14.9, pocket_start), .15, .2, 2.).Shape()
    block = BRepAlgoAPI_Cut(block, pocket).Shape()
    shape, site, row = drill(block, [15., 15., 0.], [0., 0., 1.], 12.)
    result = axial_stock(shape, site, row)
    assert result["status"] == expected
    assert result["axis_mm"] == pytest.approx(30-row["apex_mm"][2])
    assert result["full_disk_mm"] == pytest.approx(max(0, pocket_start-row["apex_mm"][2]), abs=1e-6)


def test_axial_stock_oblique_feed_uses_disk_not_world_box():
    from cadmcp.learn.step_axial_stock import axial_stock

    block = BRepPrimAPI_MakeBox(60., 60., 20.).Shape()
    shape, site, row = drill(block, [15., 30., 0.], [.6, 0., .8], 12.)
    result = axial_stock(shape, site, row)
    assert result["axis_mm"] == pytest.approx((20-row["apex_mm"][2])/.8)
    assert result["off_axis_loss_mm"] == pytest.approx(2.1*.6/.8)


@pytest.mark.parametrize("x", [6.25, 15.])
def test_pilot_trials_recut_opposed_holes_together_on_private_solid(x):
    from cadmcp.learn.step_pair import _volume
    from cadmcp.learn.step_pilot_trial import pilot_trials
    from cadmcp.learn.step_scene import PilotTrial

    shape = BRepPrimAPI_MakeBox(30., 30., 30.).Shape()
    sites, walls, specs, changes = [], [], [], []
    for i, (z, sign) in enumerate([(0., 1.), (30., -1.)]):
        shape, site, row = drill(shape, [x, 15., z], [0., 0., sign], 10.)
        sites.append(site)
        walls.append(dict(site=i, part="A", role="drill", status="matched", **row))
        specs.append(SimpleNamespace(site=i, tap="A", major_mm=5., depth_mm=7.))
        changes.append(PilotTrial(site=i, tap="A", entry_mm=site.entry_mm, new_straight_mm=14.,
                                  min_wall_mm=1., basis="test only"))
    before = _volume(shape)

    def run(*trials, readback=None):
        scene = SimpleNamespace(sites=sites, pilot_trials=trials, standalone_threads=[], thread_envelopes=specs)
        result, = pilot_trials({"A": shape}, scene, dict(enumerate(sites)), walls, readback=readback)
        assert not result["production_release"]
        return result

    for trial in changes:
        result = run(trial)
        item, = result["changes"]
        if x == 15.:
            # The shortest major-to-opposing-tip line crosses the bore itself.
            assert result["status"] == "thread_coverage_incomplete"
            assert item["status"] == "review_thread_profile"
            assert item["pilot_surfaces"]["tip"]["distance_mm"] == pytest.approx(6-4.2/math.tan(math.radians(59)))
            continue
        assert result["status"] == "screened"
        assert item["removed_mm3"] == pytest.approx(4*math.pi*2.1**2)
        assert item["nearest_mm"] == pytest.approx(6-4.2/math.tan(math.radians(59)))
    if x == 6.25:
        # Cutting the wrong end removes the same volume. Check both differences.
        candidate = BRepPrimAPI_MakeBox(30., 30., 30.).Shape()
        for z, sign, depth in ((0., 1., 14.), (30., -1., 10.)):
            candidate, _, _ = drill(candidate, [x, 15., z], [0., 0., sign], depth)
        match = run(changes[0], readback=("A", candidate))
        assert match["status"] == "screened" and match["readback"]["status"] == "matched"
        wrong = run(changes[1], readback=("A", candidate))
        assert wrong["status"] == "readback_mismatch"
        assert abs(wrong["readback"]["delta_mm3"]) < 1e-6
        assert wrong["readback"]["trial_minus_readback"] and wrong["readback"]["readback_minus_trial"]
    retained = run(changes[0].model_copy(update={"new_straight_mm": 10.}))
    assert retained["changes"][0]["removed_mm3"] == 0
    assert run(changes[0].model_copy(update={"new_straight_mm": 9.}))["status"] == "shortening_unsupported"
    conflict = run(*changes)
    assert conflict["status"] == "cut_not_verified"
    assert conflict["changes"][1]["status"] == "volume_mismatch"
    if x == 6.25:
        assert run(changes[0].model_copy(update={"min_wall_mm": None}))["changes"][0]["status"] == "missing_wall_limit"
        assert run(changes[0].model_copy(update={"min_wall_mm": 4.}))["status"] == "review"
    assert _volume(shape) == pytest.approx(before) and all(w["straight_mm"] == 10 for w in walls)
    walls[1]["status"] = "depth_mismatch"
    assert run(changes[0])["status"] == "unmatched_drill"
