"""Cold drawing verification for a two-step solid pin. No desktop connection."""
import json
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks import shaft_drawing as shaft
from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.trial_flange_pin import flange_pin_use
from cadmcp.trial_project import TrialUse


def _plan(thickness=3):
    use = TrialUse.model_validate(flange_pin_use(part_no="Sample", source="Fixture", quantity=2, material="45#",
                                                length_mm=30, diameter_mm=8, flange_diameter_mm=11,
                                                flange_thickness_mm=thickness))
    part = resolve_part(use.part)
    return part, plan_part_drawing(use.drawing, part, frame_left_mm=25)


def _edge(z, diameter):
    circle = NS(IsCircle=lambda: True, CircleParams=(0., 0., z/1000, 0., 0., -1., diameter/2000))
    return NS(GetCurve=lambda: circle)


def _display(index, value, entities):
    native = NS(FullName=f"D{index}@Front@Sample", SystemValue=value/1000, Tolerance=NS(Type=0))
    annotation = NS(Visible=1, Layer="", IsDangling=lambda: False, GetAttachedEntities3=lambda: entities)
    text = {}
    return NS(Type2=2, GetAnnotation=lambda: annotation, GetDimension2=lambda i: native, ShowDimensionValue=True,
              GetOverride=lambda: False, GetText=text.get, SetText=text.__setitem__, ShowParenthesis=False)


def _drawing(tmp_path, monkeypatch, *, thickness=3, wrong=None):
    part, plan = _plan(thickness)
    model = tmp_path / "Pin.SLDPRT"
    ops = compile_model_drawing(plan, model, part, {}, "cut")
    ex = object.__new__(SwExecutor)
    ex.readback, ex.c, ex._qi = {}, NS(), lambda value, iface: value
    props = {}
    ex.op_set_custom_properties = props.update
    custom = NS(GetNames=lambda: list(props), Get6=lambda name, _: (0, "", props[name]))
    displays, events = {}, []
    view = NS(Name="Front", GetDisplayDimensions=lambda: list(displays.values()),
              ReferencedDocument=NS(GetPathName=lambda: str(model)))
    ex.model = NS(Extension=NS(CustomPropertyManager=lambda _: custom), GetViews=lambda: [(NS(), view)])
    ex.views = {"front": view}
    ex.saved_path = tmp_path / "Pin.SLDDRW"
    ex._reopen_saved_drawing = lambda: events.append("reopened")
    ex.export_copy = lambda *args, **kwargs: events.append("exported") or {}
    physical = dict(shaft_steps=part.shaft_steps, shaft_bore_mm=None, bbox_mm=[11, 11, 30])
    monkeypatch.setattr(shaft, "read_shaft", lambda ex, model: physical)
    rims = dict(step0_len=[_edge(0, 8), _edge(30-thickness, 8)],
                step1_len=[_edge(30-thickness, 11), _edge(30, 11)],
                overall_z=[_edge(30, 11), _edge(0, 8)])
    ex._dim_between_edges = lambda view, ref, *args: displays[ref]
    for op in ops:
        if op.op == "shaft_dimension":
            args = op.args
            ref = args["ref"]
            assert args["required"] and args["managed"]["solid_pair"]
            value = args["expected"] + (.005 if ref == wrong else 0)
            displays[ref] = _display(len(displays), value, rims.get(ref, [object(), object()]))
            ex.op_shaft_dimension(**args)
        elif op.op == "record_shaft_drawing":
            assert ex.op_record_shaft_drawing(**op.args)["dimensions"] == 5
        elif op.op == "save_as":
            assert shaft.RECIPE in props
        elif op.op == "export":
            export = op.args
    return NS(ex=ex, events=events, displays=displays, props=props, view=view, model=physical, export=export)


def test_flanged_pin_requires_five_saved_dimensions_before_export(tmp_path, monkeypatch):
    case = _drawing(tmp_path, monkeypatch)
    assert case.export["required"] and case.export["reopen_saved"]
    expected = dict(step0_dia=8, step0_len=27, step1_dia=11, step1_len=3, overall_z=30)
    assert case.export["expected_flange_pin"]["values"] == expected
    result = case.ex.op_export(**case.export)
    assert case.events == ["reopened", "exported"]
    rows = result["inspection"]["saved_flange_pin_dimensions"]
    assert {r["ref"]: r["value_mm"] for r in rows} == expected
    assert [r["ref"] for r in rows if r["reference"]] == ["step0_len"]
    assert all(r["associative"] and r["nominal"] for r in rows)


@pytest.mark.parametrize("ref", sorted(shaft.PIN_REFS))
def test_flanged_pin_rejects_wrong_dimensions_at_creation_and_after_reopen(tmp_path, monkeypatch, ref):
    with pytest.raises(OpFailed, match=ref):
        _drawing(tmp_path, monkeypatch, wrong=ref)
    case = _drawing(tmp_path, monkeypatch)
    case.displays[ref].GetDimension2(0).SystemValue += .005/1000
    with pytest.raises(OpFailed, match=ref):
        case.ex.op_export(**case.export)
    assert case.events == ["reopened"]


@pytest.mark.parametrize("fault", ["source", "absent", "recipe", "switched", "duplicate", "hidden", "overridden",
                                   "detached", "prefix", "reference", "wrong_rims", "other_solid"])
def test_flanged_pin_does_not_print_stale_or_misbound_dimensions(tmp_path, monkeypatch, fault):
    case = _drawing(tmp_path, monkeypatch, thickness=15 if fault == "wrong_rims" else 3)
    dia, length = case.displays["step0_dia"], case.displays["step0_len"]
    if fault == "source":
        case.view.ReferencedDocument.GetPathName = lambda: str(tmp_path / "Previous.SLDPRT")
    elif fault == "absent":
        del case.displays["overall_z"]
    elif fault == "recipe":
        case.props.clear()
    elif fault == "switched":
        recipe = json.loads(case.props[shaft.RECIPE])
        recipe["dimensions"]["step0_len"]["native"] = "Other@Front"
        length.GetDimension2(0).FullName = "Other@Front@Sample"
        case.props[shaft.RECIPE] = json.dumps(recipe)
    elif fault == "duplicate":
        case.displays["duplicate"] = dia
    elif fault == "hidden":
        length.GetAnnotation().Visible = 0
    elif fault == "overridden":
        dia.GetOverride = lambda: True
    elif fault == "detached":
        dia.GetAnnotation().IsDangling = lambda: True
    elif fault == "prefix":
        dia.SetText(1, "")
    elif fault == "reference":
        length.ShowParenthesis = False
    elif fault == "wrong_rims":
        length.GetAnnotation().GetAttachedEntities3 = case.displays["step1_len"].GetAnnotation().GetAttachedEntities3
    elif fault == "other_solid":
        case.model["shaft_steps"] = [(27, 9), (3, 11)]
        dia.GetDimension2(0).SystemValue = .009
    with pytest.raises(OpFailed):
        case.ex.op_export(**case.export)
    assert case.events == ["reopened"]
