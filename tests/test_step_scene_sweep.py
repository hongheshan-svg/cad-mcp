import hashlib
from itertools import combinations
import random

import pytest

from cadmcp.learn import step_scene
from cadmcp.learn.step_scene import EPS, _Placed, _enclosing_box, _intersections, _sweep


@pytest.mark.parametrize("axis", [0, 1, 2])
def test_interval_sweep_includes_contacts_and_small_gaps(axis):
    boxes = []
    for x in (0, 1, 1+EPS, 1+2*EPS, 1, -1):
        a, b = [0]*3, [1]*3
        a[axis], b[axis] = x, x+1
        boxes.append((a, b))
    hits = list(_sweep(boxes))
    assert len(hits) == len(set(hits))
    assert {(0, 1), (0, 2), (0, 4), (0, 5)} <= set(hits)
    assert (0, 3) not in hits


def test_random_sweep_matches_exhaustive_bounds():
    rng = random.Random(454)
    boxes = []
    for _ in range(250):
        low = [rng.uniform(-25, 25) for _ in range(3)]
        boxes.append((low, [v+rng.uniform(0, 15) for v in low]))
    brute = {(i, j) for i, j in combinations(range(len(boxes)), 2)
             if all(max(a, b) <= min(c, d)+EPS
                    for a, b, c, d in zip(boxes[i][0], boxes[j][0], boxes[i][1], boxes[j][1]))}
    assert set(_sweep(boxes)) == brute


def test_sparse_2000_instances_keep_travel_obstacle_and_bounds_only_storage(monkeypatch):
    keys = list(range(2000))
    bounds = {k: ([3*k, 0, 0], [3*k+1, 1, 1]) for k in keys}
    bounds[1999] = ([.5, 0, 0], [1.5, 1, 1])
    placed = _Placed()
    placed.sources = {k: (k, None) for k in keys}
    calls = []
    monkeypatch.setattr(step_scene, "_mounted", lambda part, pose: part)
    monkeypatch.setattr(step_scene, "_travel_box", lambda *args: ("route", [0, 0, 0], [4, 1, 1]))
    monkeypatch.setattr(step_scene, "_enclosing_box", lambda s: ([0, 0, 0], [4, 1, 1]))

    def common(a, b):
        calls.append((a, b))
        return .5

    monkeypatch.setattr(step_scene, "_common", common)
    pairs, travel, _, stats = _intersections(placed, bounds, 0, [3, 0, 0], True)
    assert stats["total"] == 1999000 and stats["disjoint_bounds"] == 1998999
    assert pairs == [dict(a=0, b=1999, common_mm3=.5)] and travel[1] == .5
    assert calls == [(0, 1999), (1, "route"), (1999, "route")]
    assert len(placed.recent) == 3
    for k in keys:
        assert placed[k] == k
    assert len(placed.recent) == 8 and placed[0] == 0


def test_rotated_solids_match_all_exact_intersections():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from cadmcp.ir.assembly_resolve import rotate_xyz
    from cadmcp.learn.step_pair import _common, _mounted, _travel_box

    base = BRepPrimAPI_MakeBox(8., 3., 2.).Shape()
    shapes, bounds = {}, {}
    for i, x in enumerate((0, 1, 8, 13, 35, 7, -4, -13, 22, 26, 14, 65)):
        pose = rotate_xyz(5*i, 3*i, 13*i)[:3]
        pose[0][3] = x
        shapes[i] = _mounted(base, pose)
        bounds[i] = _enclosing_box(_mounted(base, pose, copy=False))
    withdrawal = [20., -1., 0.]
    envelope, _, _ = _travel_box(shapes[0], withdrawal)
    expected = [dict(a=a, b=b, common_mm3=_common(shapes[a], shapes[b])) for a, b in combinations(shapes, 2)]
    travel = {k: _common(s, envelope) for k, s in shapes.items() if k}
    for compact in (False, True):
        pairs, route, _, stats = _intersections(shapes, bounds, 0, withdrawal, compact)
        assert pairs == [p for p in expected if not compact or p["common_mm3"]]
        assert route == travel and 0 < stats["solid_tests"] < stats["total"]


def test_sources_revalidate_evicted_files_and_release_solids(tmp_path, monkeypatch):
    cache = step_scene._StepSources()
    placed = _Placed(cache)
    loads = []
    monkeypatch.setattr(step_scene, "_local_geometry", lambda data: ([], []))
    monkeypatch.setattr(step_scene, "_volume", lambda solid: 1)
    monkeypatch.setattr(step_scene, "_read", lambda data: loads.append(data) or data)
    monkeypatch.setattr(step_scene, "_mounted", lambda solid, pose: (solid, pose))
    for i in range(10):
        data = bytes([i])
        path = tmp_path.resolve() / f"{i}.step"
        path.write_bytes(data)
        key = path, hashlib.sha256(data).hexdigest()
        assert cache[key] == data
        placed.sources[i] = key, i
    assert len(cache.recent) == 8 and len(loads) == 10
    assert placed[0] == (bytes([0]), 0)
    assert len(cache.recent) == 8 and len(loads) == 11
    (tmp_path / "1.step").write_bytes(b"new revision")
    with pytest.raises(ValueError, match="hash mismatch"):
        placed[1]
    assert 1 not in placed.recent and len(loads) == 11


def test_mixed_step_reports_only_external_shells():
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Builder
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopoDS import TopoDS_Compound
    from cadmcp.learn.step_pair import _require_solid

    builder = BRep_Builder()
    mixed = TopoDS_Compound()
    builder.MakeCompound(mixed)
    builder.Add(mixed, BRepPrimAPI_MakeBox(5., 5., 5.).Solid())
    builder.Add(mixed, BRepPrimAPI_MakeBox(8., 8., 8.).Shell())
    with pytest.raises(ValueError, match="COMPOUND .*solids=1, shells outside solids=1"):
        _require_solid(mixed)
