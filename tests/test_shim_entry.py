import pytest

from cadmcp.learn.shim_entry import _clip, _distance, _entry_vectors, _support_path, _swept_box, check_entries
from cadmcp.learn.stack_fit import ShimEntry, StackStudy, _pose
from test_stack_access import manifest


def request():
    return ShimEntry(drop_mm=5., outside_mm=10., support_gap_mm=1.)


def test_outside_start_and_motion_bounds():
    box = ((-2., 2.), (-3., 3.), (-1., 0.))
    outer = ((-20., 20.), (-30., 30.), (-10., 40.))
    v = dict(_entry_vectors(box, outer, request()))
    assert v["below"] == [(0., 0., -20.)]
    assert v["+X"] == [(0., 0., -5.), (32., 0., 0.)]
    assert v["-Y"][-1] == (0., -43., 0.)
    assert _swept_box(box, v["-Y"][-1])[1] == (-46., 3.)
    obstacle = ((-12., -8.), (-2., 2.), (-1., 0.))
    a, b = _clip(box, obstacle, 0, -32., 1.)
    assert a < -15 and b > -5
    assert _distance(box, obstacle) == 6.


@pytest.mark.parametrize("key,value", [("drop_mm", 1), ("outside_mm", .5),
                                       ("support_gap_mm", -1), ("support_gap_mm", float("inf"))])
def test_reject_bad_path_margins(key, value):
    with pytest.raises(ValueError):
        ShimEntry.model_validate(request().model_dump() | {key: value})


def block(x, y, z, sx, sy, sz):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), sx, sy, sz).Shape()


def test_checks_interior_even_with_separated_endpoints_and_midpoint():
    moving = block(-1, -1, -1, 2, 2, 2)
    wall = block(6.4, -3, -3, .3, 6, 6)
    hit = _support_path(moving, wall, 0, 0, 40, 0)
    assert hit["status"] == "blocked" and hit["common_mm3"] > 0
    assert 5.4 < hit["offset_mm"] < 7.7
    assert _support_path(moving, wall, 0, 0, 4, 1)["status"] == "separated"
    assert _support_path(moving, wall, 0, 0, 4, 2)["status"] == "gap_review"


def test_side_entry_and_neighbor_shim_exclusion():
    moving = block(-2, -2, -1, 4, 4, 2)
    from cadmcp.learn.step_pair import _bounds

    data = manifest()
    data["access"]["shim_entry"] = request()
    model = StackStudy.model_validate(data)
    cache = {"S": moving, "A": block(-4, -4, -30, 8, 8, 10)}
    bounds = {k: _bounds(v) for k, v in cache.items()}
    bounds["C"] = ((-30., -20., 0.), (30., 20., 12.))
    for k in "BDX":
        bounds[k] = ((90., 90., 0.), (100., 100., 10.))
    poses = {k: _pose(0, (0, 0), (0, 0), 0) for k in "ABCDX"}
    rows = [dict(kind="seat", plate="C", origin_mm=[x, 0., 0.]) for x in (0., 15.)]
    sol = dict(poses=poses, summary={}, access_checks=rows)
    check_entries(model, [sol], cache, {k: k for k in cache}, bounds, (0, 0), "S")
    paths = {p["entry"]: p for p in rows[0]["routes"]}
    assert paths["below"]["status"] == "blocked"
    assert paths["+X"]["status"] == "candidate"
    assert paths["+X"]["insertion_points_mm"][-1] == (0., 0., 0.)
    assert paths["+X"]["insertion_points_mm"][0][0] > 100
    model.access.shim_entry.drop_mm = 2.
    check_entries(model, [sol], cache, {k: k for k in cache}, bounds, (0, 0), "S")
    paths = {p["entry"]: p for p in rows[0]["routes"]}
    assert paths["+X"]["status"] == "review"
    assert paths["+X"]["issues"][0]["other_shim"] == 1


def test_bypass_from_below_preserves_full_handoff_and_rechecks_obstruction():
    from cadmcp.learn.shim_entry import _bypasses
    from cadmcp.learn.step_pair import _bounds

    moving = block(-2, -2, -1, 4, 4, 2)
    data = manifest()
    req = request()
    req.bypass_mm = 10.
    data["access"]["shim_entry"] = req
    model = StackStudy.model_validate(data)
    cache = {"S": moving, "A": block(-4, -4, -30, 8, 8, 10)}
    bounds = {k: _bounds(v) for k, v in cache.items()}
    bounds["C"] = ((-30., -20., 0.), (30., 20., 12.))
    # The second plate's box blocks all four horizontal approaches here.
    bounds["D"] = ((-10., -10., -8.), (10., 10., -4.))
    for k in "BX":
        bounds[k] = ((90., 90., 0.), (100., 100., 10.))
    sol = dict(poses={k: _pose(0, (0, 0), (0, 0), 0) for k in "ABCDX"}, summary={},
               access_checks=[dict(kind="seat", plate="C", origin_mm=[0., 0., 0.])])
    check_entries(model, [sol], cache, {k: k for k in cache}, bounds, (0, 0), "S")
    rows = {p["entry"]: p for p in sol["access_checks"][0]["routes"]}
    assert not sol["summary"]["shim_sites"][0]["candidates"]
    assert rows["below-X"]["status"] == "review"
    assert rows["below-X"]["insertion_points_mm"][1:] == [(-10, 0, -5), (0, 0, -5), (0, 0, 0)]
    assert rows["below-X"]["insertion_points_mm"][0][2] < -39
    assert rows["below"]["issues"][0]["witness_mm"][2] < -20
    assert not list(_bypasses(((0, 1),)*3, ((0, 1),)*3, request()))
