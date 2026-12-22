from types import SimpleNamespace

import pytest

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

from cadmcp.learn.step_access import check_access
from cadmcp.learn.step_scene import AccessSweep, _enclosing_box


def _plate(z, thickness, radius):
    block = BRepPrimAPI_MakeBox(gp_Pnt(-20, -20, z), 40, 40, thickness).Shape()
    axis = gp_Ax2(gp_Pnt(0, 0, z-1), gp_Dir(0, 0, 1))
    cutter = BRepPrimAPI_MakeCylinder(axis, radius, thickness+2).Shape()
    return BRepAlgoAPI_Cut(block, cutter).Shape()


def _run(stroke=30., shaft=5., failed=(), handle_at=70., support=False):
    site = SimpleNamespace(plate="P", tap="B", entry_mm=(0., 0., -14.), inward=(0., 0., -1.), web_mm=14.)
    shapes = {"P": _plate(-14., 14., 2.75), "N": _plate(42., 14., 2.75)}
    if support:
        shapes["P"] = _plate(0., 5., 4.5)
    bounds = {k: _enclosing_box(s) for k, s in shapes.items()}
    probe = AccessSweep(site=0, name="T", plate="P", entry_mm=site.entry_mm, basis="test",
                        radial_allowance_mm=.1, stroke_mm=stroke,
                        sections=[dict(name="head", length_mm=5., diameter_mm=9.),
                                  dict(name="shaft", length_mm=handle_at-5., diameter_mm=shaft),
                                  dict(name="handle", length_mm=60., diameter_mm=32.)])
    row, = check_access(shapes, bounds, [site], [probe], failed)
    return row


def test_slim_driver_does_not_prove_head_removal():
    assert _run()["status"] == "clear"
    row = _run(60.)
    assert row["status"] == "blocked" and not row["production_release"]
    head, shaft, handle = row["sections"]
    assert not shaft["hits"] and not handle["hits"]
    hit, = head["hits"]
    assert hit["part"] == "N" and hit["first_contact_mm"] == pytest.approx(37.)
    assert hit["timing"] == "during_stroke" and hit["common_mm3"] > 0
    assert row["neighbor_obstructions"] == ["N"] and not row["joint_obstructions"]


def test_touch_is_not_clear_and_seating_face_exemption_is_limited():
    assert _run(37.)["status"] == "review"
    assert _run(shaft=5.3)["status"] == "review"
    assert _run(shaft=5.4)["status"] == "blocked"
    row = _run(support=True)
    assert row["joint_obstructions"] == ["P"] and row["status"] == "blocked"


def test_check_both_initial_and_moving_sections():
    row = _run(shaft=6., handle_at=25.)
    head, shaft, handle = row["sections"]
    assert not head["hits"]
    assert shaft["hits"][0]["first_contact_mm"] == pytest.approx(17.)
    assert handle["hits"][0]["timing"] == "at_start"
    assert _run(failed={0})["status"] == "unverified_site"


@pytest.mark.parametrize("start,shift,expected,change", [
    (0., 24., "blocked", None), (0., 24.6, "review", None),
    (0., 25., "clear", "cleared"), (25., -25., "blocked", "lost_access"),
])
def test_shift_preserves_moving_solid_and_release_dependencies(start, shift, expected, change):
    from cadmcp.learn.step_access import withdrawal_access
    from cadmcp.learn.step_pair import _mounted
    from cadmcp.learn.step_scene import _intersections

    site = SimpleNamespace(plate="P", tap="B", entry_mm=(0., 0., -14.), inward=(0., 0., -1.), web_mm=14.)
    sites = [site, SimpleNamespace(plate="N", tap="Q"), SimpleNamespace(plate="R", tap="N")]
    solid = _mounted(_plate(42., 14., 2.75), [[1, 0, 0, start], [0, 1, 0, 0], [0, 0, 1, 0]])
    shapes = {"N": solid, "P": _plate(-14., 14., 2.75),
              "Q": BRepPrimAPI_MakeBox(gp_Pnt(-10, 20, 43), 20, 5, 6).Shape()}
    bounds = {k: _enclosing_box(s) for k, s in shapes.items()}
    req = AccessSweep(site=0, name="full", plate="P", entry_mm=site.entry_mm, basis="test",
                      stroke_mm=60., radial_allowance_mm=.1,
                      sections=[dict(name="head", diameter_mm=9., length_mm=5.)])
    scene = SimpleNamespace(sites=sites, moving="N", withdrawal_mm=(shift, 0., 0.), access_sweeps=[req])
    travel = _intersections(shapes, bounds, "N", scene.withdrawal_mm, True)[1]
    before = check_access(shapes, bounds, sites, [req], set())
    before.extend([dict(site=1, name="short", status="clear"), dict(site=2, name="full", status="clear")])
    result = withdrawal_access(shapes, bounds, scene, before, set(), travel)
    group, = result["groups"]
    assert result["release_sites"] == [1, 2] and group["missing_or_unclear"] == [1]
    assert result["travel_box_contacts"] == [dict(part="Q", status="contact")]
    assert result["endpoint_results"][0]["status"] == expected
    assert not result["removal_path_verified"] and not result["production_release"]
    for key in ("cleared", "lost_access"):
        assert group[key] == ([0] if change == key else [])
    assert _enclosing_box(solid) == bounds["N"]


def test_intermediate_hit_with_disjoint_endpoints():
    from cadmcp.learn.step_access import withdrawal_access
    from cadmcp.learn.step_scene import _intersections

    shapes = {"N": BRepPrimAPI_MakeBox(4., 4., 4.).Shape(),
              "R": BRepPrimAPI_MakeBox(gp_Pnt(10., 0., 0.), 4., 4., 4.).Shape()}
    bounds = {k: _enclosing_box(s) for k, s in shapes.items()}
    scene = SimpleNamespace(sites=[], moving="N", withdrawal_mm=(20., 0., 0.), access_sweeps=[])
    travel = _intersections(shapes, bounds, "N", scene.withdrawal_mm, True)[1]
    result = withdrawal_access(shapes, bounds, scene, [], set(), travel)
    assert result["travel_box_overlaps"] == ["R"] and not result["endpoint_hits"]
    first, mid, last = result["intermediate_samples"]
    assert not first["hits"] and not last["hits"]
    assert mid["fraction"] == .5 and mid["hits"][0]["status"] == "blocked"
    assert mid["hits"][0]["common_mm3"] == pytest.approx(64.)


def test_auto_withdrawal_rechecks_geometry_and_requires_release_schedule():
    from cadmcp.learn.step_access import search_withdrawals
    from cadmcp.learn.step_scene import Scene
    from cadmcp.withdrawal_search import WithdrawalSearch

    site = SimpleNamespace(plate="P", tap="B", entry_mm=(0., 0., -14.), inward=(0., 0., -1.), web_mm=14.)
    shapes = {"P": _plate(-14., 14., 2.75), "N": _plate(42., 14., 2.75),
              "Wall": BRepPrimAPI_MakeBox(gp_Pnt(-30, -2, 42), 5., 4., 14.).Shape()}
    bounds = {k: _enclosing_box(s) for k, s in shapes.items()}
    req = AccessSweep(site=0, name="T", plate="P", entry_mm=site.entry_mm, basis="test",
                      stroke_mm=60., radial_allowance_mm=.1,
                      sections=[dict(name="head", length_mm=5., diameter_mm=9.)])
    search = WithdrawalSearch(name="T", basis="test", step_mm=1., clearance_mm=.2,
                              directions=[dict(axis=a, limit_mm=limit)
                                          for a, limit in [("+X", 25), ("-X", 30), ("+Y", 24)]])
    scene = Scene.model_construct(moving="N", sites=[site, SimpleNamespace(plate="N", tap="Wall")],
                                  withdrawal_search=search, access_sweeps=[req, req.model_copy(update={"site": 1})])
    before = check_access(shapes, bounds, scene.sites, [req], set())
    assert search_withdrawals(shapes, bounds, scene, before, set())["status"] == "incomplete_schedule"
    before.append(dict(site=1, name="T", status="clear"))
    result = search_withdrawals(shapes, bounds, scene, before, set())
    assert [o["status"] for o in result["options"]] == ["clearance_review", "collision", "outside_limit"]
    assert result["review_order"] == ["+X"] and not result["production_release"]
    assert result["options"][0]["check"]["groups"][0]["cleared"] == [0]
    before[-1]["status"] = "blocked"
    assert not search_withdrawals(shapes, bounds, scene, before, set())["review_order"]


def _side(length=25., lift=26., side=(30., 0., 0.), obstacle=None, failed=(), shaft=5.):
    from cadmcp.learn.step_scene import SideExit
    from cadmcp.learn.step_side_exit import side_exits

    site = SimpleNamespace(plate="P", tap="B", entry_mm=(0., 0., -14.), inward=(0., 0., -1.), web_mm=14.,
                           clearance_diameter_mm=5.5)
    shapes = {"P": _plate(-14., 14., 2.75), "N": _plate(42., 14., 2.75), "B": _plate(-31., 17., 2.1)}
    if obstacle is not None:
        shapes["obstacle"] = BRepPrimAPI_MakeBox(gp_Pnt(*obstacle), 1., 1., 1.).Shape()
    bounds = {k: _enclosing_box(s) for k, s in shapes.items()}
    probe = AccessSweep(site=0, name="T", plate="P", entry_mm=site.entry_mm, basis="test",
                        radial_allowance_mm=.1, stroke_mm=60.,
                        sections=[dict(name="head", length_mm=5., diameter_mm=9.),
                                  dict(name="shaft", length_mm=65., diameter_mm=shaft),
                                  dict(name="handle", length_mm=60., diameter_mm=32.)])
    req = SideExit(site=0, sweep="T", head="head", shank_mm=length, lift_mm=lift, side_mm=side, basis="test")
    thread = SimpleNamespace(site=0, major_mm=5., depth_mm=14., basis="test")
    scene = SimpleNamespace(sites=[site], access_sweeps=[probe], side_exits=[req], thread_envelopes=[thread])
    return side_exits(scene, shapes, bounds, failed, [])[0]


def test_staged_motion_and_projection():
    r = _side()
    assert r["status"] == "stroke_clear" and not r["removal_path_verified"] and not r["production_release"]
    assert r["engagement_mm"] == 11 and r["thread_reserve_mm"] == 3 and r["tip_clearance_mm"] == 1
    assert r["endpoint_projection"]["beyond_all"]
    assert r["endpoint_projection"]["min_margin_mm"] == pytest.approx(5.4, abs=1e-5)
    assert not _side(side=(10., 0., 0.))["endpoint_projection"]["beyond_all"]
    assert _side(lift=38.)["status"] == "axial_blocked"
    assert _side(shaft=6.)["status"] == "axial_blocked"
    assert _side(failed=[0])["status"] == "unverified_site"
    assert _side(lift=25.)["status"] == "separation_review"
    assert _side(length=14.)["status"] == _side(length=28.)["status"] == "thread_range"


@pytest.mark.parametrize("obstacle,band", [((12, 3, 28), "head"), ((12, 0, 6), "shank"),
                                          ((33, 0, 28), "head")])
def test_side_sweep_includes_middle_and_round_end(obstacle, band):
    r = _side(obstacle=obstacle)
    assert r["status"] == "side_blocked"
    assert r["side_hits"][band][0]["part"] == "obstacle"


def test_transverse_tangent_and_diagonal():
    assert _side(obstacle=(12, 4.6, 28))["status"] == "side_review"
    assert _side(side=(-30., 30., 0.), obstacle=(-16, 15, 14))["status"] == "side_blocked"
