"""Exercise live drawing readback contracts using independent synthetic document handles."""
import json
from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.solidworks import arc_mate_drawing as arc
from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import MM, OpFailed
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def operations(width=136, height=102):
    spec = PartSpec(name="ArcMateReview_abc0123456789abc", part_no="TEST", title="Bridge", material="S45C",
        base=dict(type="extrude", profile=dict(shape="rect", width=width, height=height), thickness=16),
        features=[dict(feature="hole", name="Pass", type="simple", face="top", size=50,
                       positions=[[0, 0]], depth="through"),
                  dict(feature="hole", name="Fasten", type="tapped", face="top", size="M10",
                       positions=[[-52.6, -36.4], [52.6, -36.4], [52.6, 36.4], [-52.6, 36.4]],
                       depth="through")])
    part = resolve_part(spec)
    drawing = DrawingSpec(model=spec.name, hole_table=True, sheet="A3", notes=["Review only."])
    plan = plan_part_drawing(drawing, part, frame_left_mm=25)
    return compile_model_drawing(plan, spec.name+".SLDPRT", part, {}, "cut")


def document(plan, source, *, reopened):
    name = source.with_name(source.stem+"_DRW.SLDDRW")
    custom = lambda cfg, key: plan["part_no"] if key == "PartNo" else ""
    part = Obj(GetPathName=lambda: str(source), GetCustomInfoValue=custom, GetSaveFlag=lambda: False,
               ConfigurationManager=Obj(ActiveConfiguration=Obj(Name="Default")))
    views = {}
    for role, view in plan["views"].items():
        x, y = view["center"]
        box = [(x-15)*MM, (y-10)*MM, (x+15)*MM, (y+10)*MM]
        views[role] = Obj(Name="view_"+role, GetOrientationName=lambda v=view: v["sw_view"], Angle=0.,
            ReferencedDocument=part, ReferencedConfiguration="Default", ScaleDecimal=view["scale"],
            GetOutline=lambda b=box: b, GetFirstNote=lambda: None, GetTableAnnotations=lambda: (), dims=[])
    bindings = {}
    for index, (ref, target) in enumerate(plan["lengths"].items()):
        role = target["view"]
        view = views[role]
        key = f"D{index}@{view.Name}"
        bindings[ref] = dict(role=role, view=view.Name, id=key)
        view.dims.append(dict(name=key+"@sheet", view=view.Name, value_mm=target["value_mm"], kind="linear",
                              associative=True, nominal=True, attachment_targets=[ref+"-1", ref+"-2"]))
    retry = dict(status="applied", moves={"A1": dict(at_mm=[133., 184.])})
    expected = arc.adjusted(plan["table"], retry)
    cells = [expected["columns"].copy(), *[list(r) for r in reversed(expected["rows"])]]
    table = Obj(Type=0, TotalRowCount=len(cells), TotalColumnCount=4, GetAnnotation=lambda: "table",
                DisplayedText2=lambda r, c, _: cells[r][c], RowHidden=lambda i: False, ColumnHidden=lambda i: False)
    first, tags = None, {}
    for t in expected["tags"]:
        tag = t["text"]
        pos = [v*MM for v in t["at"]]+[0.]
        tags[tag] = pos
        annotation = Obj(IsDangling=lambda: False, GetPosition=lambda p=pos: p)
        first = Obj(GetText=lambda name=tag: name, GetAnnotation=lambda a=annotation: a, GetNext=lambda n=first: n)
    base = Obj(Name="Sheet1", GetFirstNote=lambda: first, GetTableAnnotations=lambda: [table])
    current = Obj(GetSize=lambda: (0, .42, .297), GetProperties2=lambda: [0, 0, 1, 1, 1, .42, .297, 0])
    marks = plan["markers"].copy()
    part_marks = marks.copy()

    def read(key, _):
        value = json.dumps(bindings) if key == arc.OVERALL_BINDINGS else marks[key]
        return 2, value, value, True, False

    part.Extension = Obj(CustomPropertyManager=lambda _: Obj(Get6=lambda k, _: (
        2, part_marks[k], part_marks[k], True, False)))
    props = Obj(Get6=read)
    doc = Obj(GetCurrentSheet=lambda: current, GetViews=lambda: [[base, *views.values()]],
              GetPathName=lambda: str(name) if reopened else "", GetCustomInfoValue=custom,
              Extension=Obj(CustomPropertyManager=lambda _: props))
    ex = Obj(model=doc, readback={} if reopened else {"hole_tag_retry": retry},
             _qi=lambda value, kind: value, _k=lambda key, default: default,
             op_count_dangling=lambda **_: {}, _native_annotation_visible=lambda obj: True,
             _native_view_dimensions=lambda view, **kw: view.dims,
             drawing_technical_notes=lambda: [dict(page=1, text="\n".join(plan["notes"]))])
    ex.test = Obj(views=views, cells=cells, tags=tags, bindings=bindings, part=part,
                  marks=marks, part_marks=part_marks,
                  rims=[(h["center_mm"], h["radius_mm"], None) for h in plan["holes"].values()])
    return ex


@pytest.fixture
def review(tmp_path, monkeypatch):
    ops = operations()
    props, = [op.args["properties"] for op in ops if op.op == "set_custom_properties"]
    props.update(DesignedBy="AI", CADMCP_REVIEW="hold", CADMCP_SOURCE_SHA256="e"*64,
                 CADMCP_SPEC_SHA256="abc0123456789abc"+"a"*48)
    plan = arc.planned(ops)
    source = tmp_path/plan["model"]
    source.write_bytes(b"native-plate")
    monkeypatch.setattr(arc, "visible_circles", lambda ex, view: ex.test.rims)
    monkeypatch.setattr(arc, "project_model_points_mm",
                        lambda ex, view, pts: [(p[0]+121, p[1]+166) for p in pts])
    first = document(plan, source, reopened=False)
    baseline = arc.verify(first, plan, source, "Default")
    return document(plan, source, reopened=True), plan, source, json.loads(json.dumps(baseline))


def test_reopened_with_new_handles_plan_and_retry_without_old_readback(review):
    ex, plan, source, baseline = review
    result = arc.verify(ex, plan, source, "Default", baseline=baseline)
    assert result["reopened"] and not result["production_release"]
    assert result["table"]["rows"] == len(result["holes"]) == 5
    assert len(result["lengths"]) == 3 and not ex.readback
    assert result["holes"]["B2"]["center_mm"] == pytest.approx([-52.6, 36.4, 16])


@pytest.mark.parametrize("width,height", [(136, 102), (300, 102), (240, 190)])
def test_auto_layout_and_scale_portable_plan(width, height):
    native = operations(width, height)
    plan = arc.planned(json.loads(json.dumps([op.to_dict() for op in native])))
    assert plan["holes"]["B4"]["center_mm"] == pytest.approx([52.6, 36.4, 16])
    assert set(plan["views"]) == ({"front", "top"} if width == 300 else {"front", "top", "iso"})


@pytest.mark.parametrize("defect", ["wrong_file", "other_configuration", "changed_active", "dirty_part",
    "replaced", "wrong_orientation", "moved", "scale", "missing_iso", "modified_table", "stale_tag",
    "lost_target", "swapped_target", "override", "renamed_dimension", "bad_view_binding", "missing_rim",
    "wrong_depth", "stale_note", "wrong_drawing", "stale_source", "released", "changed_size"])
def test_rejects_modified_reopen_even_if_previous_readback_was_successful(review, defect):
    ex, plan, source, baseline = review
    live = ex.test
    top, iso = live.views["top"], live.views["iso"]
    dim = top.dims[0]
    if defect == "wrong_file":
        iso.ReferencedDocument = Obj(GetPathName=lambda: str(source.parent/"other.SLDPRT"))
    elif defect == "other_configuration":
        iso.ReferencedConfiguration = "Other"
    elif defect == "changed_active":
        live.part.ConfigurationManager.ActiveConfiguration.Name = "Other"
    elif defect == "dirty_part":
        live.part.GetSaveFlag = lambda: True
    elif defect == "replaced":
        source.write_bytes(b"same path, other plate")
    elif defect == "wrong_orientation":
        top.GetOrientationName = lambda: "*Back"
    elif defect == "moved":
        top.GetOutline = lambda: [.1, .1, .15, .15]
    elif defect == "scale":
        iso.ScaleDecimal *= 2
    elif defect == "missing_iso":
        del live.views["iso"]
    elif defect == "modified_table":
        live.cells[1][3] = "wrong thread"
    elif defect == "stale_tag":
        live.tags["A1"][0] -= .001
    elif defect == "lost_target":
        dim["attachment_targets"] = []
    elif defect == "swapped_target":
        dim["attachment_targets"][0] = "other"
    elif defect == "override":
        dim["nominal"] = False
    elif defect == "renamed_dimension":
        dim["name"] = "other@view_top"
    elif defect == "bad_view_binding":
        live.bindings["overall_y"]["view"] = iso.Name
    elif defect == "missing_rim":
        live.rims.pop()
    elif defect == "wrong_depth":
        live.rims[1] = ([-52.6, -36.4, 0.], 4.25, None)
    elif defect == "stale_note":
        ex.drawing_technical_notes = lambda: [dict(page=1, text="stale")]
    elif defect == "wrong_drawing":
        ex.model.GetPathName = lambda: str(source.parent/"other.SLDDRW")
    elif defect == "stale_source":
        live.part_marks["CADMCP_SOURCE_SHA256"] = "f"*64
    elif defect == "released":
        live.marks["CADMCP_REVIEW"] = "release"
    elif defect == "changed_size":
        dim["value_mm"] += .01
    with pytest.raises(OpFailed):
        arc.verify(ex, plan, source, "Default", baseline=baseline)
