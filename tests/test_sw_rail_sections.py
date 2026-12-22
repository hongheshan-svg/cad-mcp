"""Identity and activation of two sections sharing a single offset-hole parent."""
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks import plate_identity
from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def compile_rail(length, height, first, cut, scale):
    part = resolve_part(PartSpec.model_validate(dict(
        name="Rail", title="Rail", part_no="RAIL-01", material="AL6061", surface_treatment="none",
        base=dict(type="extrude", profile=dict(shape="rect", width=length, height=54), thickness=height),
        features=[
            dict(feature="pocket", name="Channel", face="top", depth=3,
                 profile=dict(shape="rect", width=length, height=27.4), width_tolerance=dict(lower=-.05, upper=.05)),
            dict(feature="hole", name="Mount", face="top", type="counterbore", size=4.5, at=height-3,
                 counterbore=dict(diameter=8, depth=4.5), positions=[[first, 0], [first+92, 0]]),
        ])))
    drawing = DrawingSpec(model="Rail", sheet="A3", scale=scale, sections=[
        dict(kind="full", view="front", through=["Channel"]), dict(kind="full", view="left", at=[cut])])
    plan = plan_part_drawing(drawing, part, frame_left_mm=25)
    return compile_model_drawing(plan, "Rail.SLDPRT", part, {}, "cut")


@pytest.mark.parametrize("length,height,first,cut,scale", [
    (318, 14.4, -27.375, 64.625, .5), (228.6, 9.6, -61.8125, -61.8125, .8)])
def test_offset_cut_and_ordinates(length, height, first, cut, scale):
    ops = compile_rail(length, height, first, cut, scale)
    top, = [o.args for o in ops if o.op == "model_view" and o.args["view"] == "top"]
    a, b = [o.args for o in ops if o.op == "section_cut"]
    assert a["required"] and b["required"] and a["parent"] == b["parent"] == "top"
    x, y = top["center"]
    assert all(abs(p[1]-y) <= .000501 for p in a["points"])
    assert all(abs(p[0]-(x + cut*scale)) <= .000501 for p in b["points"])
    expected = ops[-1].args["expected_hole_dimensions"]
    assert expected["identity"]["section_parents"] == {"front": "top", "left": "top"}
    assert list(expected["groups"][0]["values"].values()) == pytest.approx(
        [0, first + length/2, first + length/2 + 92], abs=.000501)
    assert expected["floor_seat"]["levels"][0][0] == pytest.approx(height-3)


@pytest.mark.parametrize("fault", [None, "direct", "missing", "other_parent", "other_config", "other_file",
                                   "ordinary", "orientation", "lost_record", "renamed_parent"])
def test_reopened_derived_sections_follow_the_registered_parent(tmp_path, fault):
    model = tmp_path / "Rail.SLDPRT"
    source = NS(GetPathName=lambda: str(model), GetCustomInfoValue=lambda *_: "RAIL-01")
    doc = NS(GetPathName=lambda: str(model.with_suffix(".SLDDRW")), GetCustomInfoValue=source.GetCustomInfoValue)
    top = NS(Name="V1", Angle=0., ReferencedDocument=source, ReferencedConfiguration="A",
             GetOrientationName=lambda: "*Front")
    iso = NS(Name="V2", ReferencedDocument=source, ReferencedConfiguration="A",
             Angle=0., GetOrientationName=lambda: "*Isometric")
    sections = [NS(Name=name, Type=2, ReferencedDocument=None, ReferencedConfiguration="", GetBaseView=lambda: top)
                for name in ("V3", "V4")]
    views = dict(top=top, iso=iso, front=sections[0], left=sections[1])
    ex = NS(model=doc, views=views, has_sheet_format=False, readback={}, saved_path=model.with_suffix(".SLDDRW"),
            out_dir=tmp_path)
    expected = dict(roles=list(views), model=str(model), part_no="RAIL-01", require_title=False,
                    section_parents=dict(front="top", left="top"))
    identity = plate_identity.record(ex, expected)
    child = sections[1]
    if fault == "direct":
        child.ReferencedDocument = source
    if fault == "missing":
        child.GetBaseView = lambda: None
    if fault == "other_parent":
        child.ReferencedDocument = source
        child.GetBaseView = lambda: iso
    if fault == "other_config":
        child.ReferencedConfiguration = "B"
    if fault == "other_file":
        child.ReferencedDocument = NS(GetPathName=lambda: str(tmp_path / "Other" / model.name))
    if fault == "ordinary":
        child.Type, child.ReferencedDocument = 6, source
    if fault == "orientation":
        top.Angle = 1.
    if fault == "lost_record":
        del identity["sections"]
    if fault == "renamed_parent":
        top.Name, iso.Name = iso.Name, top.Name
    reopened = list(reversed(list(views.values())))
    if fault in (None, "direct"):
        plate_identity.verify(ex, reopened, identity, expected=expected)
    else:
        with pytest.raises(OpFailed, match="section|plate master"):
            plate_identity.verify(ex, reopened, identity, expected=expected)


@pytest.mark.parametrize("activation", [False, True])
def test_failed_activation_or_selection_stops_before_required_section(activation):
    ex = SwExecutor.__new__(SwExecutor)
    ex.views = {"top": NS(Name="V1")}
    ex._view_sketch_points = lambda _view, points: points
    segment = NS(Select4=lambda *_: False)
    ex.model = NS(ActivateView=lambda *_: activation, ClearSelection2=lambda *_: None,
                  SketchManager=NS(CreateLine=lambda *_: segment),
                  CreateSectionViewAt5=lambda *_: pytest.fail("attempted to create the wrong section"))
    with pytest.raises(OpFailed, match="select" if activation else "activate"):
        ex.op_section_cut("left", "top", "B", "full", [(1, 2, 0), (1, 3, 0)], (14, 26), required=True)
