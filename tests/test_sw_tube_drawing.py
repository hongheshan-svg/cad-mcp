"""Exercise SW tube picks and saved drawing checks without starting SolidWorks."""
from copy import deepcopy
import math
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks import hole_note_print as reader
from cadmcp.adapters.solidworks.compile import compile_drawing, compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec
from cadmcp.ir.part import SizeDeviation
from cadmcp.ir.resolve import resolve_part
from test_sw_tube_ops import args, tube


def drawing(spec=None, **options):
    part = resolve_part(spec or tube())
    plan = plan_part_drawing(DrawingSpec(model=part.name, sections="none", **options), part)
    return plan, part, compile_model_drawing(plan, "Tube.SLDPRT", part, {}, "cut")


def test_opposite_wall_ordinates_and_leaders_bind_different_3d_rims():
    plan, part, ops = drawing()
    views = {v["view"]: v for v in args(ops, "model_view")}
    assert (views["back"]["sw_view"], views["back"]["rotate_deg"]) == ("*Top", 180)
    notes = {n["ref"]: n for n in args(ops, "leader_note")}
    far = notes["Far"]
    assert far["at_model"] == (-3, 50)
    assert far["exit_rim"] == dict(center_mm=[3, 25, 50], diameter_mm=7, axis=[0, 1, 0])
    assert notes["Near"]["exit_rim"]["center_mm"][1] == -25
    groups = {(g["view"], g["orient"]): g for g in args(ops, "ordinate_dimensions")}
    for axis, value in [("h", 22), ("v", 50)]:
        target, = groups["back", axis]["targets"]
        assert target["value_mm"] == value and target["opening_rim"] == far["exit_rim"]
    assert groups["front", "v"]["targets"][0]["opening_rim"]["center_mm"] == [3, -25, 50]
    assert all(g["required"] for g in groups.values())
    assert all(g["required"] and g["verify_nominal"] for g in args(ops, "overall_dimension"))
    assert compile_model_drawing(plan, "Tube.SLDPRT", part, {}, "cut") == ops
    dim = next(d for d in plan.dims if d.ref == "Far")
    dim.at = (3, 50)
    with pytest.raises(CadError, match="tube entry"):
        compile_model_drawing(plan, "Tube.SLDPRT", part, {}, "cut")


def test_wall_thickness_picks_straight_sides_and_leaders_pick_concentric_arcs():
    plan, _, ops = drawing()
    end = next(view for view in plan.views if view.type == "top")
    for group in args(ops, "ordinate_dimensions"):
        if group["view"] == "top":
            i = int(group["orient"] == "v")
            target, = group["targets"]
            point = target["point"]
            assert point[1-i] == end.origin_on_sheet[1-i]
            assert (point[i] - group["datum"][i]) / end.scale == pytest.approx(4)
    notes = {n["ref"]: n for n in args(ops, "leader_note")}
    for ref, diameter in (("corner_radius", 10), ("Bore", 2)):
        assert notes[ref]["required"]
        assert notes[ref]["opening_rim"] == dict(center_mm=[20, 20, 1550], axis=[0, 0, 1], diameter_mm=diameter)


def test_toleranced_wall_uses_entry_circle_for_native_diameter():
    spec = tube()
    spec.features[-1].diameter_tolerance = SizeDeviation(lower=-.1, upper=.1)
    _, _, ops = drawing(spec)
    dim, = args(ops, "through_hole_diameter")
    assert dim["required"] and dim["opening_rim"]["center_mm"] == [3, 25, 50]
    assert dim["suffix"].strip() == "仅穿近壁" and dim["deviations"] == (-.1, .1)
    assert ops[-1].args["expected_deviations"][0]["ref"] == "Far"


def test_unmarked_part_keeps_standard_operations():
    spec = tube()
    spec.tube_stock = False
    plan, _, ops = drawing(spec)
    assert ops == compile_drawing(plan, "Tube.SLDPRT")


@pytest.mark.parametrize("honors_rotation", [True, False])
def test_back_rotation_is_measured_even_without_hole_notes(honors_rotation):
    _, _, ops = drawing(hole_callouts=False)
    back = next(a for a in args(ops, "model_view") if a["view"] == "back")

    class View:
        Name = "Back"
        _angle = 0

        def GetOrientationName(self):
            return "*上视"

        @property
        def Angle(self):
            return self._angle

        @Angle.setter
        def Angle(self, value):
            if honors_rotation:
                self._angle = value

        def SetDisplayMode4(self, *_):
            return True

    ex = SwExecutor.__new__(SwExecutor)
    ex.views = {"front": object()}
    ex.c = SimpleNamespace(swHIDDEN_GREYED=1, swHIDDEN=2)
    ex.model = SimpleNamespace(CreateDrawViewFromModelView3=lambda *_: View())
    if honors_rotation:
        assert ex.op_model_view(**back)["name"] == "Back"
    else:
        with pytest.raises(OpFailed, match="rotation"):
            ex.op_model_view(**back)
        assert "back" not in ex.views


@pytest.mark.parametrize("operation", ["leader_note", "ordinate_dimensions", "overall_dimension"])
def test_failed_tube_annotations_stop_before_save(operation, tmp_path):
    def no_extents(*_):
        raise OpFailed("no visible extremes")

    _, _, ops = drawing()
    op = next(o for o in ops if o.op == operation)
    save = next(o for o in ops if o.op == "save_as")
    ex = SwExecutor.__new__(SwExecutor)
    ex.log, ex.views, ex.readback = [], {}, {}
    ex._part_extent_dimension = no_extents
    result = ex.run([op, save], tmp_path, "Tube")
    assert result["status"] == "errors" and len(result["log"]) == 1
    assert result["log"][0]["error"].startswith("OpFailed:")


def test_wrong_wall_is_replaced_even_if_sheet_pick_has_correct_center_and_diameter():
    _, _, ops = drawing()
    rim = next(n["exit_rim"] for n in args(ops, "leader_note") if n["ref"] == "Far")

    def edge(y):
        curve = SimpleNamespace(IsCircle=lambda: True, CircleParams=(.003, y, .05, 0., -1., 0., .0035))
        return SimpleNamespace(GetCurve=lambda: curve)

    edges = [edge(y) for y in (-.025, -.021, .021, .025)]
    selected = [edges[0]]
    manager = SimpleNamespace(GetSelectedObjectCount2=lambda *_: len(selected), GetSelectedObjectType3=lambda *_: 1,
                              GetSelectedObject6=lambda *_: selected[0])
    ex = SimpleNamespace(_k=lambda _, default: default, _qi=lambda obj, _: obj,
                         model=SimpleNamespace(SelectionManager=manager, ClearSelection2=lambda *_: selected.clear()))
    doc = SimpleNamespace(GetBodies2=lambda *_: [SimpleNamespace(GetEdges=lambda: edges)])
    view = SimpleNamespace(ReferencedDocument=doc, SelectEntity=lambda e, _: selected.append(e) or True)
    reader.select_exit_rim(ex, view, "Far", rim)
    assert selected == [edges.pop()]
    selected[:] = [edges[0]]
    with pytest.raises(OpFailed, match="found 0 model edges"):
        reader.select_exit_rim(ex, view, "Far", rim)


def test_saved_back_view_is_read_with_rotation_and_physical_rim(monkeypatch):
    _, _, ops = drawing()
    export = ops[-1].args
    assert export["required"] and export["reopen_saved"]
    spec = next(p for p in export["reverse_counterbores"] if p["ref"] == "Far")
    note = SimpleNamespace(GetText=lambda: spec["text"], GetAnnotation=lambda: SimpleNamespace(GetName=lambda: "N", Layer=""))
    view = SimpleNamespace(Name="V", GetName2=lambda: "Sheet1", Angle=math.pi, GetOrientationName=lambda: "*Top")
    doc = SimpleNamespace(GetViews=lambda: [[view]], GetSheetNames=lambda: ["Sheet1"])
    ex = SimpleNamespace(_qi=lambda x, _: x, _native_annotation_visible=lambda _: True)
    monkeypatch.setattr(reader, "view_notes", lambda *_: [note])
    monkeypatch.setattr(reader, "_leader_circle", lambda *_: spec["rim"])
    monkeypatch.setattr(reader, "note_line_geometry", lambda *_: dict(fragments=[dict(text=spec["text"])]))
    row, = reader.read(ex, doc)
    assert row["view_role"] == "back" and row["leader_attached"] and row["leader_circle"] == spec["rim"]
    view.Angle = 0
    other, = reader.read(ex, doc)
    assert other["view_role"] != "back"


@pytest.mark.parametrize("fault", [None, "opposite", "inner", "wrong_view", "lost", "duplicate", "display", "pdf", "depth"])
def test_saved_wall_callout_requires_entry_side_and_complete_print(fault):
    _, _, ops = drawing()
    specs = ops[-1].args["reverse_counterbores"]
    bindings = [dict(view=s["role"], role=s["role"], ref=s["ref"], name=s["ref"]) for s in specs]
    rows = [dict(view=s["role"], view_role=s["role"], name=s["ref"], text=s["text"], printed=s["text"],
                 fragments=[dict(text=s["text"])], status="verified", layout_status="clear", leader_attached=True,
                 leader_circle=deepcopy(s["rim"])) for s in specs]
    back = next(r for r in rows if r["view"] == "back")
    if fault in ("opposite", "inner"):
        back["leader_circle"]["center_mm"][1] = -25 if fault == "opposite" else 21
    elif fault == "wrong_view":
        back["view_role"] = "front"
    elif fault == "lost":
        rows.remove(back)
    elif fault == "duplicate":
        rows.append(dict(back, name="Unexpected"))
    elif fault == "display":
        back["fragments"] = [dict(text="Φ7 通")]
    elif fault == "pdf":
        back["printed"] = "Φ7"
    elif fault == "depth":
        back["printed"] = back["printed"] + "↧"
    if fault:
        with pytest.raises(OpFailed):
            reader.verify_reverse_counterbores(specs, bindings, rows)
    else:
        reader.verify_reverse_counterbores(specs, bindings, rows)
        assert back["planned_rim"]["center_mm"] == [3, 25, 50]
