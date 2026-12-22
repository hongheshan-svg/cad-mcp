"""Single-side paired blind taps with complete drill points on a polygon support."""
from copy import deepcopy
import math
from types import SimpleNamespace as NS

import pytest
from test_saved_hole_dimensions import fixture

from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.adapters.solidworks.hole_note_print import replay_pilot_notes
from cadmcp.detailing import plan_part_drawing
from cadmcp.drill_walls import drill_wall_plan
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def support():
    return PartSpec.model_validate(dict(
        name="Support", title="Support", part_no="ST-02", material="AL6061", surface_treatment="none",
        base=dict(type="extrude", thickness=46, profile=dict(
            shape="polygon", points=[[-40, -5], [40, -5], [40, 5], [-.85, 5], [-.85, 3], [-40, 3]])),
        features=[dict(feature="hole", name="Taps", face="right", type="tapped", size="M4", depth=13,
                       thread_depth=10, drill_point_angle=118, positions=[[0, 13], [0, 39]])]))


@pytest.fixture(scope="module")
def export():
    spec = support()
    part = resolve_part(spec)
    drawing = DrawingSpec(model=part.name, sheet="A3", views=[dict(type=v) for v in ("top", "front", "right", "iso")])
    plan = plan_part_drawing(drawing, part, frame_left_mm=25)
    ops = compile_model_drawing(plan, "Support.SLDPRT", part, {}, "cut")
    tips, = [op.args for op in compile_part(spec, part) if op.op == "drill_points"]
    assert tips["bottoms"] == [[27, 0, 13], [27, 0, 39]]
    assert tips["length"] == pytest.approx(1.65 / math.tan(math.radians(59)))
    args = ops[-1].args
    pilot, = args["reverse_counterbores"]
    assert pilot["pilot"] and pilot["text"] == "2×M4-6H ↧10 底孔Φ3.3↧13"
    assert pilot["rim"]["center_mm"] == [40, 0, 39]
    assert args["expected_hole_dimensions"]["side_pilots"]["drills"] == drill_wall_plan(part)
    assert args["required"] and args["reopen_saved"]
    return args


@pytest.mark.parametrize("fault", ["rect", "single", "flat", "unrelated"])
def test_paired_support_scope(fault):
    spec = support()
    if fault == "rect":
        spec = PartSpec.model_validate({**spec.model_dump(), "base": dict(
            type="extrude", thickness=46, profile=dict(shape="rect", width=80, height=10))})
    if fault == "single":
        spec.features[0].positions.pop()
    if fault == "flat":
        spec.features[0].drill_point_angle = None
    if fault == "unrelated":
        other = deepcopy(spec.features[0])
        other.name, other.face = "Other", "left"
        spec.features.append(other)
    assert drill_wall_plan(resolve_part(spec)) == []


def faces(z, fault=None):
    radius = 1.65
    depth = 12 if fault == "depth" else 13
    tip = radius / math.tan(math.radians(45 if fault == "angle" else 59))

    def edge(x):
        return NS(GetCurve=lambda: NS(IsCircle=lambda: True, CircleParams=(x/1000, 0, z/1000, 1, 0, 0, radius/1000)),
                  GetStartVertex=lambda: None, GetEndVertex=lambda: None, GetTwoAdjacentFaces2=lambda: ())

    top, bottom = edge(40), edge(40-depth)
    surface = NS(IsCylinder=lambda: True, IsCone=lambda: False, CylinderParams=[radius/1000])
    wall = NS(GetSurface=lambda: surface, GetArea=lambda: 2*math.pi*radius*depth/1e6,
              FaceInSurfaceSense=lambda: True, GetEdges=lambda: [bottom, top])
    cone = NS(GetSurface=lambda: NS(IsCone=lambda: True, IsCylinder=lambda: False),
              GetArea=lambda: math.pi*radius*math.hypot(radius, tip)/1e6,
              FaceInSurfaceSense=lambda: True, GetEdges=lambda: [bottom])
    if fault != "flat":
        bottom.GetTwoAdjacentFaces2 = lambda: [wall, cone]
    return [wall, cone] if fault != "flat" else [wall]


@pytest.mark.parametrize("fault", [None, "angle", "flat", "depth", "shift", "extra", "config", "drift", "dirty", "label"])
def test_reopened_right_view_checks_drawn_part_and_stations(tmp_path, export, fault):
    ex, dims, events = fixture(export, tmp_path / "Support.SLDDRW")
    dims.pop("Taps.pitch")
    _, top, _, right, _ = ex.model.GetViews()[0]
    right.GetDisplayDimensions = top.GetDisplayDimensions
    top.GetDisplayDimensions = lambda: []
    doc = right.ReferencedDocument
    doc.ConfigurationManager = NS(ActiveConfiguration=NS(Name="Default"))
    doc.GetSaveFlag = lambda: fault == "dirty"
    right.ReferencedConfiguration = "Other" if fault == "config" else "Default"
    measured = faces(14 if fault == "shift" else 13, fault) + faces(39)
    if fault == "extra":
        measured += faces(25)

    def bodies(*_):
        if fault == "drift":
            doc.ConfigurationManager.ActiveConfiguration.Name = "Other"
        return [NS(GetFaces=lambda: measured)]

    doc.GetBodies2 = bodies
    if fault == "label":
        dims["ord:right.z=39"].GetDimension2(0).SystemValue = .038
    if fault:
        with pytest.raises(OpFailed, match="side pilots|ord:right"):
            ex.op_export(**export)
        assert events == ["close", ("reopen", True)]
    else:
        sent = {}
        ex.export_copy = lambda *a, **kw: sent.update(kw) or events.append("print") or {}
        result = ex.op_export(**export)["inspection"]["saved_hole_dimensions"]
        assert result["side_pilots"]["status"] == "matched"
        assert not result["side_pilots"]["production_release"]
        assert [r["text"] for r in sent["expected_ordinate_labels"]] == ["0", "5", "0", "13", "39"]
        assert events == ["close", ("reopen", True), "print"]


@pytest.mark.parametrize("fault", [None, "old", "swapped", "wrong_hole", "wrong_side"])
def test_reprinted_pilot_requires_original_entry_and_both_depths(export, fault):
    pilot, = export["reverse_counterbores"]
    text = pilot["text"].replace("↧10", "↧9") if fault == "old" else pilot["text"]
    row = dict(view="V3", name="N", view_role="left" if fault == "wrong_side" else "right", text=text,
               printed=text.replace("↧13", "↧10") if fault == "swapped" else text, fragments=[dict(text=text)],
               symbols=[dict(status="verified", symbol="↧")]*2, status="verified",
               layout_status="clear", leader_attached=True, leader_circle=deepcopy(pilot["rim"]))
    if fault == "wrong_hole":
        row["leader_circle"]["center_mm"][2] = 13
    if fault:
        with pytest.raises(OpFailed):
            replay_pilot_notes([pilot], [row])
    else:
        replay_pilot_notes([pilot], [row])
        assert row["planned_ref"] == "Taps"
