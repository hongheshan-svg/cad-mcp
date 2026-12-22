from contextlib import nullcontext
import json
import math
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks import placed_pair as sw
from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService, Target
from cadmcp.ir.assembly_resolve import identity, translate
from cadmcp.learn.placed_pair import PlacedPair, assess_pair, check_extents, resolve_pair, separating_plane


A = [0., 0., 0., 2., 2., 2.]
B = [1., 1., 1., 3., 3., 3.]


def measurement(x=1, y=1):
    def order(v):
        return dict(error="inconclusive") if v is None else dict(regions=[dict(volume_mm3=v)] if v else [])

    return dict(bodies=[[dict(bounds_mm=b)] for b in (A, B)],
                pairs=[dict(indices=[0, 0], orders=[order(x), order(y)])])


def assess(r):
    return assess_pair([dict(boxes_mm=[v]) for v in (A, B)], r)


@pytest.mark.parametrize("x,y,status", [(0, 0, "no_positive_volume"), (1, 0, "incomplete"),
                                        (None, 0, "incomplete"), (1, None, "incomplete"),
                                        (1, 1, "overlap"), (1.01, 1, "overlap")])
def test_both_orders_and_volume_disagreement(x, y, status):
    r = assess(measurement(x, y))
    assert r["status"] == status and not r["production_release"] and not r["clearance_verified"]
    assert bool(r["volume_disagreement"]) == (x == 1.01)
    assert not r["assembly_features_verified"] and not r["motion_authorized"]


def test_do_not_accept_incomplete_inventory_or_report_intersecting_boxes_as_separate():
    for rows in ([], measurement()["pairs"]*2, [dict(indices=[0, 0], separated_by_box=True)]):
        with pytest.raises(ValueError):
            assess(dict(measurement(), pairs=rows))
    with pytest.raises(ValueError, match="volume"):
        assess(measurement(float("nan")))
    with pytest.raises(ValueError, match="bounds"):
        check_extents([A, B], [A, A])
    check_extents([A, B], [B, A])


def test_native_order_cannot_be_used_as_step_index():
    members = [dict(boxes_mm=[A, B], step=dict(boxes_mm=[B, A], volumes_mm3=[2, 3])),
               dict(boxes_mm=[B])]
    r = measurement()
    r["bodies"][0].append(dict(bounds_mm=B))
    r["pairs"].append(dict(r["pairs"][0], indices=[1, 0]))
    result = assess_pair(members, r)
    assert [b["step_index"] for b in result["native"]["bodies"][0]] == [2, 1]
    members[0]["step"]["volumes_mm3"] = [2, 2]
    assert all(b["step_volume_tied"] for b in assess_pair(members, r)["native"]["bodies"][0])
    members[0]["boxes_mm"] = members[0]["step"]["boxes_mm"] = [A, A]
    r["bodies"][0][1]["bounds_mm"] = A
    assert all(b["step_index"] is None for b in assess_pair(members, r)["native"]["bodies"][0])


def test_support_gap_requires_real_extremes_and_no_contrary_kernel_result():
    def sphere(i, axis):
        return [1+i+x*.8 for x in axis]

    p = separating_plane([A, B], sphere)
    assert p["lower_bound_mm"] == pytest.approx(math.sqrt(3)-1.6)
    r = measurement(None, None)
    r["pairs"][0]["separation"] = p
    assert not assess(r)["unresolved"]
    p["lower_bound_mm"] = 7
    with pytest.raises(ValueError, match="plane"):
        assess(r)
    assert separating_plane([A, B], lambda i, d: [1+i+x for x in d]) is None
    with pytest.raises(ValueError, match="outside"):
        separating_plane([A, B], lambda i, d: [9]*3)


def test_support_iterates_past_negative_first_projection():
    # Two long skewed boxes with overlapping world bounds.
    pts = [[(x, x+y, z) for x in (0., 3.) for y in (0., .1) for z in (0., 1.)],
           [(x, x+y, z) for x in (1., 4.) for y in (1., 1.1) for z in (0., 1.)]]

    def extreme(i, direction):
        return max(pts[i], key=lambda p: sum(x*y for x, y in zip(p, direction)))

    gap = separating_plane([[0, 0, 0, 3, 3.1, 1], [1, 2, 0, 4, 5.1, 1]], extreme)
    assert gap["trials"] > 1 and 0 < gap["lower_bound_mm"] <= .9/math.sqrt(2)+1e-8


def example(tmp_path):
    root = tmp_path/"base.sldasm"
    root.write_bytes(b"assembly")
    work = tmp_path/"workspace"
    work.mkdir()
    files = {str(root): _sha256(root)}
    nodes = [dict(path=[], definition=str(root)+"|run")]
    parts, locations = [], []
    for i, name in enumerate(("left", "right")):
        src = tmp_path/(name+".sldprt")
        src.write_bytes(name.encode())
        (work/src.name).write_bytes(src.read_bytes())
        files[str(src)] = _sha256(src)
        nodes.append(dict(path=[name], definition=str(src)+"|part"))
        locations.append(dict(nodes[-1], matrix_mm=translate(i, i, i)))
        parts.append(dict(instance=name, file=src.name))
    snapshot = dict(ok=True, file=str(root), configuration="run", suppressed=[], native=nodes,
                    locations=locations, native_sha256=files, part_bounds_mm=dict(left=[A], right=[B]))
    capture = tmp_path/"structure.json"
    capture.write_text(json.dumps(snapshot), encoding="utf-8")
    request = PlacedPair(structure=str(capture), structure_sha256=_sha256(capture),
                         assembly_sha256=files[str(root)], configuration="run", members=parts)
    return request, snapshot, work


def test_gateway_checks_references_and_copy_before_and_after(tmp_path):
    req, snap, work = example(tmp_path)
    calls = []

    def native(paths, members, before_open):
        for path in paths:
            before_open()
        assert members[0]["matrix_mm"] == identity()
        assert members[1]["matrix_mm"] == translate(1, 1, 1)
        if len(calls) == 4:
            paths[0].write_bytes(b"changed")
        return measurement()

    svc = CadService.__new__(CadService)
    svc.policy = NS(check_read=lambda path: None)
    svc.targets = {"sw": Target("sw", NS(measure_placed_pair=native))}
    svc.drawing_pool = NS(require_document_headroom=calls.append)
    svc._session = lambda: NS(target_id="sw", work=work)
    assert svc.recheck_placed_solids(req)["status"] == "overlap"
    assert len(calls) == 2
    for _ in range(2):
        with pytest.raises(CadError, match="working part"):
            svc.recheck_placed_solids(req)
    assert len(calls) == 4
    req.members[1].instance = "left"
    with pytest.raises(ValueError, match="distinct"):
        resolve_pair(req, snap)


def test_only_one_document_open_and_source_never_transformed(tmp_path, monkeypatch):
    req, snap, work = example(tmp_path)
    members = resolve_pair(req, snap)
    state = []
    copies = []

    class Document:
        def __init__(self, path, **options):
            assert options == dict(configuration="part", readonly=True, close_after=True)
            self.path = path

        def __enter__(self):
            assert state[-1] == "guard"
            state.append("open")
            obj = NS(Name="raw", Copy=lambda: NS(ApplyTransform=lambda t: copies.append(t) or True))
            self.model = NS(ConfigurationManager=NS(ActiveConfiguration=NS(Name="part")),
                            GetBodies2=lambda *_: [obj])
            self.math = NS(CreateTransform=lambda t: t)
            self._k = lambda _, value: value
            self._qi = lambda raw, _: raw
            return self

        def __exit__(self, *args):
            state.append("close")

    adapter = NS(_native_document=Document, require_idle_readback=lambda op: None,
                 _close_opened_documents=nullcontext)
    monkeypatch.setattr(sw, "_exact_box", lambda ex, body: [x*.001 for x in (A if ex.path=="a" else B)])
    monkeypatch.setattr(sw, "_check", lambda ex, groups, inv: measurement())
    sw.measure(adapter, ["a", "b"], members, lambda: state.append("guard"))
    assert state == ["guard", "open", "close"]*2 and len(copies) == 2
    assert copies[1][9:12] == [.001]*3


def test_annular_region_needs_real_intersection_and_consistent_native_centres():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.placed_pair import _step_region
    from cadmcp.learn.step_access import _cylinder

    def cylinder(radius, lo, hi):
        return _cylinder((17, -2, 3), (0, 1, 0), radius, lo, hi)

    seat = BRepAlgoAPI_Cut(cylinder(9, 0, 6), cylinder(2, -1, 7)).Shape()
    shank = cylinder(3, -2, 12)
    volume = math.pi*5*6
    orders = [dict(regions=[dict(centroid_mm=[17, 1, 3], volume_mm3=volume)]) for _ in range(2)]
    ring = _step_region(orders, seat, shank)["annulus"]
    assert ring["comparison"]["matched"] and not ring["thread_verified"]
    assert [ring[k] for k in ("outer_mm", "bore_mm", "length_mm")] == pytest.approx([6, 4, 6])
    orders[1]["regions"][0]["centroid_mm"][0] += .1
    assert "annulus" not in _step_region(orders, seat, shank)
    assert _step_region(orders, seat, cylinder(1, -2, 12))["status"] == "step_zero"


def test_kernel_failure_only_resolved_by_measured_projection(monkeypatch):
    ex = NS(sw=NS(GetModeler=lambda: object()), _qi=lambda item, name: item, pythoncom=NS())
    monkeypatch.setattr(sw, "_copy", lambda ex, body: body)

    def failed(*args, **kwargs):
        raise ValueError("unavailable")

    monkeypatch.setattr(sw, "_kernel_result", failed)
    monkeypatch.setattr(sw, "_extreme_point", lambda ex, i, axis: [(1+i+v*.8)/1000 for v in axis])
    result = sw._check(ex, [[0], [1]], measurement()["bodies"])
    assert result["pairs"][0]["separation"]["lower_bound_mm"] > .1
    assert not assess(result)["unresolved"]
    monkeypatch.setattr(sw, "_extreme_point", failed)
    assert assess(sw._check(ex, [[0], [1]], measurement()["bodies"]))["status"] == "incomplete"
