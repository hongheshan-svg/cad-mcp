"""Traverse the native leader selection code with overlapping pin and shoulder rims."""
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.clevis_native import clevis_drawing, clevis_spec, resolve_clevis
from cadmcp.detailing import plan_part_drawing


def _leaders(margin=5., *, ordinary=False, scale=1.):
    spec = clevis_spec(part_no="TEST-PIN-01", material="Q235", length_mm=80, width_mm=32, base_mm=16,
                       corner_mm=5, web_mm=10, ear_width_mm=24, ear_thickness_mm=10, gap_mm=14, height_mm=38,
                       tip_chamfer_mm=4, axle_z_mm=27, axle_bore_mm=6, pitch_mm=60,
                       clearance_bore_mm=6.6, head_bore_mm=11, recess_mm=11)
    drawing = clevis_drawing(spec)
    drawing.scale = scale
    part = resolve_clevis(spec)
    if ordinary:
        part.properties.clear()
    plan = plan_part_drawing(drawing, part, frame_left_mm=margin)
    plan.name = drawing.name
    ops = compile_model_drawing(plan, Path("ClevisMount.SLDPRT"), part, {}, "cut")
    leaders = {op.args["ref"]: op.args for op in ops if op.op == "leader_note"}
    right, = [op.args for op in ops if op.op == "model_view" and op.args["view"] == "right"]
    return leaders, right


@pytest.mark.parametrize("margin,scale", [(5., 1.), (25., 1.), (5., .5)])
def test_pick_on_edge_keeps_cold_review_model_witness(margin, scale):
    leaders, right = _leaders(margin, scale=scale)
    axle, mount = leaders["Axle"], leaders["Mounts"]
    x, y = right["center"]
    assert axle["anchor"] == pytest.approx([x, y+(27-19+3)*right["scale"]])
    # At half scale the layout planner may select the other member of the pair.
    mx, my = mount["at_model"]
    assert axle["at_model"] == (0., 27.) and (abs(mx), my) == (30., 5.5)
    assert axle["opening_rim"] == dict(center_mm=[17., 0., 27.], axis=[1, 0, 0], diameter_mm=6.)
    assert mount["opening_rim"] == dict(center_mm=[mx, 0., 16.], axis=[0, 0, 1], diameter_mm=11.)
    assert axle["required"] and mount["required"]
    assert all("opening_rim" not in row for row in _leaders(ordinary=True)[0].values())


def _execute(ref, *, missing=False, duplicate=False, reattach=False):
    row = _leaders()[0][ref]
    if ref == "Axle":
        circles = [(x, 0., .027, -1., 0., 0., .003) for x in (-.017, -.007, .007, .017)]
    else:
        circles = [(-.030, 0., .005, 0., 0., 1., .0055), (-.030, 0., .016, 0., 0., -1., .0055)]
    edges = [NS(GetCurve=lambda c=c: NS(IsCircle=lambda: True, CircleParams=c)) for c in circles]
    if duplicate:
        edges.append(edges[-1])
    selected = []

    def select(edge, append):
        assert not append
        selected[:] = [edge]
        return True

    body = NS(GetEdges=lambda: edges[:-1] if missing else edges)
    view = NS(Name="Actual", ReferencedDocument=NS(GetBodies2=lambda *_: [body]), SelectEntity=select)
    manager = NS(GetSelectedObjectCount2=lambda *_: len(selected), GetSelectedObject6=lambda *_: selected[0],
                 GetSelectedObjectType3=lambda *_: 1)
    annotation = NS(SetPosition2=lambda *_: True, GetLeaderCount=lambda: 1)
    model = NS(ActivateView=lambda _: True, ClearSelection2=lambda _: selected.clear(), SelectionManager=manager,
               Extension=NS(SelectByID2=lambda *_: select(edges[0], False)),
               InsertNote=lambda _: NS(GetAnnotation=lambda: annotation))
    ex = NS(views={row["view"]: view}, model=model, readback={}, _qi=lambda obj, _: obj, _k=lambda _, v: v,
            _annotation_entity_types=lambda _: (1,),
            _native_annotation_targets=lambda _: [edges[0]] if reattach else selected)
    return SwExecutor.op_leader_note(ex, **row)


@pytest.mark.parametrize("ref", ["Mounts", "Axle"])
def test_wrong_sheet_pick_recovered_by_unique_model_edge(ref):
    result = _execute(ref)
    assert result["attached"] and result["opening_rim"]["center_mm"] == _leaders()[0][ref]["opening_rim"]["center_mm"]


@pytest.mark.parametrize("ref", ["Mounts", "Axle"])
@pytest.mark.parametrize("fault", ["missing", "duplicate", "reattach"])
def test_ambiguous_or_reattached_leader_is_rejected(ref, fault):
    with pytest.raises(OpFailed, match="model edges|not bound"):
        _execute(ref, **{fault: True})
