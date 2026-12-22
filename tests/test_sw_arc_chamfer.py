"""Explicit arc targets for a continuous back bevel, without a CAD session."""
import math
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.errors import CadError
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part


def _spec(*, shaft=False, **changes):
    base = dict(type="extrude", thickness=11, profile=dict(shape="polygon", points=[
        [0, -31], [52, -31], [74, -9], [74, 9], [52, 31], [0, 31]]))
    features = [dict(feature="fillet", name="EndRounds", edges="points", size="R",
                     points=[[74, -9, 5.5], [74, 9, 5.5]])]
    if shaft:
        base = dict(type="shaft", steps=[dict(length=30, diameter=40)])
        features = []
    finish = dict(feature="chamfer", name="Rear", edges="points", size=1,
                  points=[[74, 0, 0]], arc_points=[["60+R*cos(22.5)", "9-R*tan(22.5)+R*sin(22.5)", 0]])
    finish.update(changes)
    return PartSpec(name="RearBevel", part_no="Review", title="倒角复核", material="45#",
                    parameters={"R": 14}, base=base, features=[*features, finish])


def _compile(spec):
    part = resolve_part(spec)
    ops = compile_part(spec, part)
    index, = (i for i, op in enumerate(ops) if op.op == "select_edges_at" and op.ref == "Rear")
    assert ops[index + 1].op == "chamfer" and ops[index + 1].args["required"]
    return ops[index].args


class _Edge:
    """Minimal SW-shaped edge with local coordinates in metres."""
    def __init__(self, start, end, closest=None, *, selectable=True):
        self.start, self.end = start, end
        self.closest = closest
        self.selectable = selectable

    def GetCurve(self):
        return SimpleNamespace(IsLine=lambda: self.closest is None, IsCircle=lambda: self.closest is not None)

    def GetStartVertex(self):
        return SimpleNamespace(GetPoint=lambda: self.start) if self.start else None

    def GetEndVertex(self):
        return SimpleNamespace(GetPoint=lambda: self.end) if self.end else None

    def GetClosestPointOn(self, *target):
        return self.closest(*target)

    def Select4(self, append, data):
        assert append == bool(self.selected)
        self.calls.append(self)
        if self.selectable:
            self.selected.append(self)
        return self.selectable


def _executor(*edges):
    selected, calls = [object()], []
    for edge in edges:
        edge.selected, edge.calls = selected, calls
    body = SimpleNamespace(GetEdges=lambda: edges)
    model = SimpleNamespace(ClearSelection2=lambda all_: selected.clear(), GetBodies2=lambda *args: [body])
    return SimpleNamespace(model=model, readback={"selected_edges": {"stale": 1}}, _EPS=SwExecutor._EPS,
                           _close_sketch=lambda: None, _k=lambda key, default: default, _qi=lambda raw, name: raw,
                           selected=selected, calls=calls)


def _arc(sign=1, **options):
    # End round of the post profile, with a 45° sweep on the back face.
    cy = .009 - .014 * math.tan(math.pi / 8)

    def at(angle):
        return (.060 + .014 * math.cos(angle), sign * (cy + .014 * math.sin(angle)), 0)

    def closest(x, y, z):
        angle = math.atan2(sign * y - cy, x - .060)
        return at(max(0, min(angle, math.pi / 4)))

    return _Edge(at(0), at(math.pi / 4), closest, **options)


def _line(x):
    return _Edge((x / 1000, -.005, 0), (x / 1000, .005, 0))


def test_three_straights_and_two_arcs_selected_in_one_chamfer():
    upper, lower = _arc(), _arc(-1)
    nose = _Edge(lower.start, upper.start)
    left = _Edge((.052, -.031, 0), lower.end)
    right = _Edge((.052, .031, 0), upper.end)
    spec = _spec(points=[[74, 0, 0], [60.949747468, -22.050252532, 0], [60.949747468, 22.050252532, 0]],
                 arc_points=[["60+R*cos(22.5)", "9-R*tan(22.5)+R*sin(22.5)", 0],
                             ["60+R*cos(22.5)", "-9+R*tan(22.5)-R*sin(22.5)", 0]])
    args = _compile(spec)
    assert args["arc_count"] == 2 and args["exact"] and args["required"]
    assert args["points"][-2] == pytest.approx((72.934313455, 8.558578180, 0))
    ex = _executor(upper, lower, left, right, nose)
    assert SwExecutor.op_select_edges_at(ex, **args) == {"count": 5, "requested": 5}
    assert ex.selected == [nose, left, right, upper, lower]
    assert ex.readback["selected_edges"] == {"points": 5}


def test_arc_only_chamfer_does_not_require_a_straight_midpoint():
    args = _compile(_spec(points=[]))
    assert args["arc_count"] == len(args["points"]) == 1
    arc = _arc()
    ex = _executor(arc)
    SwExecutor.op_select_edges_at(ex, **args)
    assert ex.selected == [arc]


@pytest.mark.parametrize("changes", [dict(feature="fillet"), dict(edges="outer_vertical", points=[]),
                                     dict(points=[], arc_points=[])])
def test_arc_targets_require_an_explicit_point_chamfer(changes):
    with pytest.raises(ValidationError):
        _spec(**changes)


def test_reject_duplicate_evaluated_coordinates_and_nonextruded_arcs():
    with pytest.raises(CadError, match="distinct"):
        resolve_part(_spec(arc_points=[["60+R", 0, 0]]))
    with pytest.raises(CadError, match="extruded"):
        resolve_part(_spec(shaft=True))


@pytest.mark.parametrize("end", ["start", "end"])
def test_endpoints_cannot_select_the_arc(end):
    arc = _arc()
    point = [1000 * x for x in getattr(arc, end)]
    ex = _executor(_line(74), arc)
    with pytest.raises(OpFailed, match="interior"):
        SwExecutor.op_select_edges_at(ex, [[74, 0, 0], point], exact=True, arc_count=1)
    assert not ex.calls and not ex.selected and "selected_edges" not in ex.readback


@pytest.mark.parametrize("fault,reason", [
    ("duplicate", "duplicate edge"), ("ambiguous", "got 2"), ("offset_line", "straight edge"),
    ("line_as_arc", "circular edge"), ("arc_as_line", "straight edge"), ("off_arc", "got 0"),
])
def test_validate_all_targets_before_changing_selection(fault, reason):
    args = _compile(_spec())
    ex = _executor(_line(74), _arc(), _arc()) if fault == "ambiguous" else _executor(_line(74), _arc())
    if fault == "duplicate":
        args["points"].append((73.522961568, 6.824476758, 0))  # Same arc at 15°.
        args["arc_count"] += 1
    elif fault == "offset_line":
        args["points"][0] = (74, 1, 0)
    elif fault == "line_as_arc":
        args["points"][1] = (74, 0, 0)
    elif fault == "arc_as_line":
        args["points"][0] = args["points"][1]
    elif fault == "off_arc":
        args["points"][1] = (72.4, 8.3, 0)
    with pytest.raises(OpFailed, match=reason):
        SwExecutor.op_select_edges_at(ex, **args)
    assert not ex.calls and not ex.selected and "selected_edges" not in ex.readback


def test_second_selection_failure_clears_first_edge():
    line, arc = _line(74), _arc(selectable=False)
    ex = _executor(line, arc)
    with pytest.raises(OpFailed, match="could not select"):
        SwExecutor.op_select_edges_at(ex, **_compile(_spec()))
    assert ex.calls == [line, arc] and not ex.selected and "selected_edges" not in ex.readback


@pytest.mark.parametrize("options", [dict(arc_count=1), dict(arc_count=2, exact=True),
                                     dict(arc_count=-1, exact=True), dict(arc_count=1, exact=True, allow_circles=True),
                                     dict(arc_count=True, exact=True), dict(arc_count=1.0, exact=True),
                                     dict(arc_count=False, exact=True)])
def test_invalid_arc_selection_mode(options):
    ex = _executor(_arc())
    with pytest.raises(OpFailed):
        SwExecutor.op_select_edges_at(ex, [[74, 0, 0]], **options)
    assert not ex.calls and not ex.selected and "selected_edges" not in ex.readback


def test_existing_shaft_points_still_select_a_full_circle():
    args = _compile(_spec(shaft=True, arc_points=[], points=[[20, 0, 0]]))
    assert args["allow_circles"] and "arc_count" not in args
    rim = _Edge(None, None, lambda x, y, z: (.02, 0, 0))
    ex = _executor(rim)
    SwExecutor.op_select_edges_at(ex, **args)
    assert ex.selected == [rim]


def _threads(*edges):
    ex = _executor(*edges)
    ex.scans, ex.inserted = [], []
    ex._exact_edges = lambda *args: SwExecutor._exact_edges(ex, *args)
    ex.model.GetBodies2 = lambda *_: ex.scans.append(1) or [SimpleNamespace(GetEdges=lambda: edges)]
    ex.model.SelectionManager = SimpleNamespace(GetSelectedObject6=lambda *_: ex.selected[0])
    ex.model.FeatureManager = SimpleNamespace(
        InsertCosmeticThread3=lambda *args: ex.inserted.append(ex.selected[0]) or SimpleNamespace())
    return ex


def test_batch_thread_rims_scan_body_once_and_recheck_each_live_selection():
    edges = [_Edge(None, None, lambda *_, i=i: (i/1000, 0., 0.)) for i in range(16)]
    ex = _threads(*edges)
    result = SwExecutor.op_cosmetic_thread(ex, "Taps", "M4", 8, [[i,0,0] for i in range(16)], exact_rim=True)
    assert result == {"count":16} and ex.scans == [1]
    assert ex.inserted == edges and not ex.selected


@pytest.mark.parametrize("fault", ["duplicate", "straight", "stale", "unselectable", "ambiguous"])
def test_bad_rim_batch_refuses_ambiguous_or_changed_edges(fault):
    a = _Edge(None, None, lambda *_: (.01, 0., 0.))
    b = _Edge(None, None, lambda *_: (.02, 0., 0.), selectable=fault != "unselectable")
    edges = [a, _line(20) if fault == "straight" else b]
    if fault == "ambiguous":
        edges.append(_line(20))
    ex = _threads(*edges)
    if fault == "stale":
        ex.model.SelectionManager.GetSelectedObject6 = lambda *_: a
    points = [[10,0,0], [10 if fault == "duplicate" else 20,0,0]]
    with pytest.raises(OpFailed):
        SwExecutor.op_cosmetic_thread(ex, "Taps", "M4", 8, points, exact_rim=True)
    assert ex.inserted == ([a] if fault in ("unselectable", "stale") else [])
    assert not ex.selected
