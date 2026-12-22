import math
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.bend_arc import bend_arc_ops, replay_bend_arc
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.learn.step_pair import _bounds, _volume


RECT = [(-3, -2), (5, -2), (5, 6), (-3, 6)]
CHANNEL = [(-8, -22), (4, -22), (4, -16), (0, -16), (0, -11), (-2, -11),
           (-2, 9), (0, 9), (0, 16), (4, 16), (4, 22), (-8, 22)]


@pytest.mark.parametrize("angle", [1, 39.25, 90])
def test_directed_arc_bounds_and_analytic_annular_sector(angle):
    pytest.importorskip("OCP")
    ops = bend_arc_ops(RECT, 40, angle)
    assert ops[1].args["points"] == [[x, y, 0] for x, y in RECT]
    assert ops[1].args["centerline"] == [[6, -40, 0], [-4, -40, 0]]
    assert ops[-1].args["angle"] == angle
    solid = replay_bend_arc(ops)
    t = math.radians(angle)
    lo, hi = _bounds(solid)
    assert lo == pytest.approx([-3, 38*math.cos(t)-40, -46*math.sin(t)], abs=1e-6)
    assert hi == pytest.approx([5, 6, 0], abs=1e-6)
    assert _volume(solid) == pytest.approx(8*(46**2-38**2)*t/2)


@pytest.mark.parametrize("reverse", [False, True])
def test_asymmetric_channel_keeps_inner_and_outer_shoulders(reverse):
    pytest.importorskip("OCP")
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.TopAbs import TopAbs_IN, TopAbs_OUT
    from OCP.gp import gp_Pnt

    solid = replay_bend_arc(bend_arc_ops(CHANNEL[::-1] if reverse else CHANNEL, 60, 83))
    for x, y, angle, expected in [(-1, -10, 40, TopAbs_OUT), (-1, 10, 40, TopAbs_IN),
                                  (-3, 0, 82, TopAbs_IN), (-3, 0, 84, TopAbs_OUT), (-3, 0, -3, TopAbs_OUT)]:
        t = math.radians(angle)
        p = gp_Pnt(x, (60+y)*math.cos(t)-60, -(60+y)*math.sin(t))
        assert BRepClass3d_SolidClassifier(solid, p, 1e-7).State() == expected


@pytest.mark.parametrize("fault", ["plane", "cut", "reverse", "moved", "skew", "radians", "contour", "z",
                                   "open", "extra", "wrong_sketch", "guess_axis", "no_exact"])
def test_replay_rejects_inconsistent_real_operations(fault):
    pytest.importorskip("OCP")
    ops = bend_arc_ops(CHANNEL, 60, 83)
    start, profile, revolve = (op.args for op in ops)
    if fault == "plane":
        start["plane"] = "Top Plane"
    if fault == "cut":
        revolve["cut"] = True
    if fault == "reverse":
        profile["centerline"].reverse()
    if fault == "moved":
        for p in profile["centerline"]:
            p[1] -= 1
    if fault == "skew":
        profile["centerline"][1][1] += .5
    if fault == "radians":
        revolve["angle"] = math.radians(83)
    if fault == "contour":
        profile["points"][4][0] -= 1
    if fault == "z":
        profile["points"][0][2] = 1
    if fault == "open":
        ops.pop()
    if fault == "extra":
        ops.append(ops[-1])
    if fault == "wrong_sketch":
        revolve["sketch"] += "_old"
    if fault == "guess_axis":
        del revolve["bend"]
    if fault == "no_exact":
        profile["exact"] = False
    with pytest.raises(ValueError):
        replay_bend_arc(ops)


def test_crossing_contour_with_nonzero_signed_area_is_not_a_solid_section():
    pytest.importorskip("OCP")
    with pytest.raises(ValueError, match="section"):
        replay_bend_arc(bend_arc_ops([(1, 1), (8, 6), (1, 6), (7, 1)], 60, 80))


@pytest.mark.parametrize("profile,radius,angle", [
    (RECT, 2, 40), (RECT, 35, 0), (RECT, 35, -30), (RECT, 35, 360), (RECT, float("nan"), 80),
    (RECT, 35, True), (RECT+[RECT[0]], 35, 40), ([(0, 0), (1, 0), (2, 0)], 35, 40)])
def test_bad_sweep(profile, radius, angle):
    with pytest.raises(ValueError):
        bend_arc_ops(profile, radius, angle)


def fake_executor(fault):
    calls = []
    ex = SwExecutor.__new__(SwExecutor)
    ex.pythoncom = NS()
    ex.c = NS(swEndCondBlind=0)
    ex._qi = lambda val, _: val
    ex.features = {"Front Plane": NS(Select2=lambda *_: True)}
    ex.math = NS(CreatePoint=lambda xyz: NS(MultiplyTransform=lambda _: NS(ArrayData=xyz)))
    segments = []
    active = NS(GetSketchSegments=lambda: segments, ModelToSketchTransform=object())
    sm = NS(AddToDB=False, ActiveSketch=None)
    sm.InsertSketch = lambda _: setattr(sm, "ActiveSketch", None if sm.ActiveSketch else active)
    sm.CreateLine = lambda *args: calls.append(("line", args)) or NS()

    def centerline(*args):
        assert sm.AddToDB
        a, b = [NS(X=x, Y=y, Z=z) for x, y, z in (args[:3], args[3:])]
        if fault == "axis":
            a, b = b, a
        seg = NS(ConstructionGeometry=True, GetType=lambda: 0, GetStartPoint2=lambda: a, GetEndPoint2=lambda: b,
                 Select4=lambda append, data: calls.append(("axis", append, data.Mark)) or True)
        segments.extend([seg, seg] if fault == "two_axes" else [seg])
        return seg

    sm.CreateCenterLine = centerline
    sk = NS(GetSpecificFeature2=lambda: active, GetTypeName2=lambda: "ProfileFeature",
            Select2=lambda append, mark: calls.append(("profile", append, mark)) or True)
    selection = NS(CreateSelectData=NS, GetSelectedObjectCount2=lambda mark: int(mark != 4 or fault != "mark"))
    fm = NS(FeatureRevolve2=lambda *args: calls.append(("revolve", args)) or NS())
    bounds = [-3, -40, -46, 5, 6, 0] if fault != "inverted" else [-3, -40, 0, 5, 6, 46]
    volume = 64*42*math.pi/2 + int(fault == "volume")
    body = NS(GetExtremePoint=lambda *args: (True, *[bounds[i+3*(n > 0)]/1000 for i, n in enumerate(args[:3])]),
              GetMassProperties=lambda _: (0, 0, 0, volume*1e-9))
    ex.model = NS(SketchManager=sm, ClearSelection2=lambda _: None, FeatureByPositionReverse=lambda _: sk,
                  FeatureManager=fm, SelectionManager=selection, GetBodies2=lambda *_: [body])
    return ex, calls


@pytest.mark.parametrize("fault", [None, "axis", "two_axes", "mark", "inverted", "volume"])
def test_executor_selects_directed_axis_and_checks_material_side(fault):
    ex, calls = fake_executor(fault)
    ops = bend_arc_ops(RECT, 40, 90)
    for op in ops[:-1]:
        getattr(ex, "op_" + op.op)(**op.args)
    assert not ex.model.SketchManager.AddToDB
    if fault:
        with pytest.raises(OpFailed, match="bend"):
            ex.op_revolve(**ops[-1].args)
        assert any(c[0] == "revolve" for c in calls) == (fault in ("inverted", "volume"))
        return
    result = ex.op_revolve(**ops[-1].args)
    assert calls[-3:-1] == [("profile", False, 0), ("axis", True, 4)]
    assert calls[-1][1][:6] == (True, True, False, False, False, False)
    assert calls[-1][1][8] == pytest.approx(math.pi/2)
    assert result["bounds_mm"] == pytest.approx([-3, -40, -46, 5, 6, 0])
