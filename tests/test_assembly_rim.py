"""A confirmed cylindrical assembly rim needs a native projected diameter."""
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks import assembly_drawing as sw
from cadmcp.adapters.solidworks.assembly_drawing import _rim_matches
from cadmcp.adapters.solidworks.compile import compile_drawing
from cadmcp.detailing import plan_assembly_drawing, plan_part_drawing
from cadmcp.drawing_quality import planned_drawing_lengths
from cadmcp.errors import CadError
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec


def _fixture(svc, *, rotate=(0, 0, 0), extra=False):
    svc.change_begin("RimReview")
    for name, diameter, height in [("Ring", 80, 8), ("Bearing", 25, 7)]:
        svc.build(PartSpec(name=name, part_no=name, title=name, material="Q235",
                           base=dict(type="extrude", profile=dict(shape="circle", diameter=diameter), thickness=height)))
    parts = [dict(id="outer", source="part:Ring", place=dict(offset=[17, -11, 4], rotate=rotate)),
             dict(id="top", source="part:Bearing", place=dict(offset=[17, -11, 12], rotate=rotate))]
    if extra:
        parts.append(dict(id="outer2", source="part:Ring", place=dict(offset=[17, -11, 19])))
    svc.build(AssemblySpec(name="Pair", part_no="Pair", title="Pair", components=parts))
    return svc._models()["Pair"].resolved


def _spec(**changes):
    data = dict(model="Pair", sheet="A3", scale=1, sections="none", bom_table=True, balloons=True,
                assembly_rim=dict(component="outer", axis="z", diameter_mm=80))
    return DrawingSpec.model_validate({**data, **changes})


def test_preview_round_extrusion_does_not_change_assembly_solid(svc):
    from cadmcp.render_svg import render

    assembly = _fixture(svc)
    source = assembly.instances[0].source
    assert source.preview_cylinder == (0, 8, 80, 0)
    svg, _ = render(plan_assembly_drawing(_spec(), assembly), assembly)
    assert "r='40.00'" in svg
    assert not source.revolve


def test_only_declared_rim_has_diameter_and_picks_use_balanced_view(svc):
    assembly = _fixture(svc)
    plain = plan_assembly_drawing(_spec(assembly_rim=None), assembly)
    assert set(planned_drawing_lengths(plain)) == {"overall_x", "overall_y", "overall_z"}
    plan = plan_assembly_drawing(_spec(), assembly)
    assert planned_drawing_lengths(plan) == {
        "overall_x": dict(view="front", value_mm=80, projected_diameter=True),
        "overall_z": dict(view="front", value_mm=15),
    }
    x, y = next(view.origin_on_sheet for view in plan.views if view.type == "front")
    ops = {op.args["ref"]: op.args for op in compile_drawing(plan, "ws/Pair.SLDASM") if op.op == "overall_dimension"}
    rim = ops["overall_x"]
    assert rim["pts"] == [(x - 40, y - 3.5), (x + 40, y - 3.5)]
    assert rim["disc_rim"] and rim["assembly_extent"] and "prefix" not in rim
    assert Path(rim["assembly_rim_path"]) == Path("ws/Ring.SLDPRT")
    assert "assembly_rim_path" not in ops["overall_z"]
    assert "disc_rim" not in ops["overall_z"]
    with pytest.raises(CadError, match="assembly_rim"):
        plan_part_drawing(_spec(), svc._models()["Ring"].resolved)


def test_axis_in_left_view(svc):
    assembly = _fixture(svc)
    plan = plan_assembly_drawing(_spec(views=[dict(type="left"), dict(type="top")]), assembly)
    assert planned_drawing_lengths(plan)["overall_y"] == dict(view="left", value_mm=80, projected_diameter=True)


@pytest.mark.parametrize("notes", [4, 5])
def test_rim_and_end_picks_follow_notes_and_bom_layout(svc, notes):
    assembly = _fixture(svc)
    plan = plan_assembly_drawing(_spec(notes=["检查端面"] * notes), assembly)
    x, y = next(view.origin_on_sheet for view in plan.views if view.type == "front")
    ops = {op.args["ref"]: op.args for op in compile_drawing(plan, "ws/Pair.SLDASM") if op.op == "overall_dimension"}
    assert ops["overall_z"]["pts"] == [(x, y - 7.5), (x, y + 7.5)]
    assert ops["overall_x"]["pts"] == [(x - 40, y - 3.5), (x + 40, y - 3.5)]


@pytest.mark.parametrize("changes", [
    dict(assembly_rim=dict(component="absent", axis="z", diameter_mm=80)),
    dict(assembly_rim=dict(component="top", axis="z", diameter_mm=80)),
    dict(assembly_rim=dict(component="outer", axis="x", diameter_mm=80)),
    dict(assembly_rim=dict(component="outer", axis="z", diameter_mm=79.9)),
    dict(views=[dict(type="top")]), dict(dimensions="none"), dict(sections="auto"),
])
def test_reject_unverified_rim_plan(svc, changes):
    with pytest.raises(CadError, match="assembly_rim"):
        plan_assembly_drawing(_spec(**changes), _fixture(svc))


def test_ambiguous_component(svc):
    with pytest.raises(CadError, match="unique occurrence"):
        plan_assembly_drawing(_spec(), _fixture(svc, extra=True))


def _check(*, kinds=(46, 46), size=.04, other=False, cylinder=True, **fields):
    path = "D:/drawing/Ring.SLDPRT"
    def target(name):
        surface = NS(IsCylinder=lambda: cylinder, CylinderParams=[0, 0, 0, 0, 0, 1, size])
        doc = NS(Extension=NS(GetCorresponding2=lambda obj: NS(GetSurface=lambda: surface)))
        component = NS(Name2=name, GetPathName=lambda: path, ReferencedConfiguration="Default",
                       GetModelDoc2=lambda: doc)
        return NS(GetFace=lambda: NS(GetComponent=lambda: component))

    row = dict(projected_diameter=True, kind="diameter", value_mm=80, prefix="<MOD-DIAM>", suffix="",
               associative=True, nominal=True)
    display = NS(GetAnnotation=lambda: NS(GetAttachedEntityTypes=lambda: kinds))
    ex = NS(_qi=lambda obj, _: obj, _k=lambda _, default: default,
            _native_view_dimension=lambda *_: {**row, **fields},
            _native_annotation_targets=lambda _: [target("Ring-1"), target("Ring-2" if other else "Ring-1")])
    return _rim_matches(ex, None, display, 80, ("Ring-1", path, "Default"))


@pytest.mark.parametrize("bad", [dict(kinds=(1, 1)), dict(kinds=(46,)), dict(size=.039), dict(other=True),
                                  dict(cylinder=False), dict(projected_diameter=False), dict(prefix="2×<MOD-DIAM>"),
                                  dict(suffix=" REF"), dict(associative=False), dict(nominal=False), dict(value_mm=40)])
def test_native_rim_must_match_the_two_silhouettes_and_single_cylinder(bad):
    assert _check()
    assert not _check(**bad)


@pytest.mark.parametrize("failure", ["path", "occurrence", "geometry"])
def test_rejected_rim_leaves_no_dimension_or_binding(monkeypatch, tmp_path, failure):
    path = tmp_path / "Ring.SLDPRT"
    other = tmp_path / "archive" / path.name
    events = []
    model = NS(ViewZoomtofit2=lambda: events.append("restore"))
    ex = NS(model=model, _qi=lambda obj, _: obj, readback={})
    monkeypatch.setattr(sw, "_zoom_for_outline", lambda *_: None)
    monkeypatch.setattr(sw, "_pick_outline", lambda *_: True)
    monkeypatch.setattr(sw, "_selected_occurrence", lambda _, i: (
        "Ring-2" if i == 2 and failure == "occurrence" else "Ring-1",
        str(other if failure == "path" else path), "Default"))
    monkeypatch.setattr(sw, "_rim_matches", lambda *_: False)
    monkeypatch.setattr(sw, "discard_dimension", lambda _, d: events.append(("discard", d)))

    def add(*args):
        events.append("add")
        return "rejected"

    with pytest.raises(sw.OpFailed, match="overall_x"):
        sw._projected_rim(ex, None, "overall_x", [(10, 20), (90, 20)], (50, 10), 80, add, path)
    assert events == (["add", ("discard", "rejected"), "restore"] if failure == "geometry" else ["restore"])
    assert not ex.readback
