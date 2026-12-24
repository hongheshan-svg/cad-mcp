"""总图上的就地说明、备注、局部安装尺寸和整体验收：对应用户给的机架组图样做法。"""
import re

import pytest
from test_assembly_steps import STEPS, drawing, stand  # noqa: F401
from test_breakdown import out, plan, svc  # noqa: F401

from cadmcp.adapters.solidworks.compile import compile_drawing
from cadmcp.detailing import plan_assembly_drawing
from cadmcp.detailing.geometry import _box_hit
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.ir import DrawingSpec
from cadmcp.render_svg import render

NOTES = [dict(part="p1", text="此处焊接门吸，焊后打磨平整，不得有虚焊和飞溅"), dict(part="Base", text="此面涂防锈油")]


def planned(svc, **kw):  # noqa: F811
    return plan_assembly_drawing(drawing(assembly_steps=STEPS, **kw), svc._models()["Stand"].resolved)


def test_place_notes_are_drawn_clear_of_everything(stand):  # noqa: F811
    p = planned(stand, place_notes=NOTES)
    svg, checks = render(p, stand._models()["Stand"].resolved)
    assert "此面涂防锈油" in svg and [n["instance"] for n in p.place_notes] == ["p1", "base"]
    assert not checks["collisions"] and not checks["outside"]
    boxes = [n["box"] for n in p.place_notes]
    assert not _box_hit(*boxes)
    for v in p.views:
        x, y, (w, h) = *v.origin_on_sheet, v.size_mm
        assert not any(_box_hit(b, (x - w / 2, y - h / 2, x + w / 2, y + h / 2)) for b in boxes)


def test_note_must_name_one_part(stand):  # noqa: F811
    with pytest.raises(CadError, match="Post 有多件"):
        planned(stand, place_notes=[dict(part="Post", text="焊接")])
    with pytest.raises(CadError, match="lid 不在装配里"):
        planned(stand, place_notes=[dict(part="lid", text="焊接")])


def test_remarks_column_only_when_used(stand):  # noqa: F811
    a = stand._models()["Stand"].resolved
    assert "备注" not in render(planned(stand), a)[0]
    svg, _ = render(planned(stand, bom_remarks={"Post": "或镀锌板"}), a)
    assert "备注" in svg and svg.count("或镀锌板") == 1
    with pytest.raises(CadError, match="nope 不在明细表里"):
        planned(stand, bom_remarks={"nope": "参考"})


def test_location_dims_come_from_the_model(stand):  # noqa: F811
    p = planned(stand, location_dims=[
        dict(view="front", axis="x", start=dict(part="assembly", side="min"), end=dict(part="p1", side="max")),
        dict(view="front", axis="z", start=dict(part="base", side="max"), end=dict(part="p2", side="max"))])
    dims = {d.ref: d for d in p.dims if d.ref.startswith("locate_")}
    assert (dims["locate_1"].value, dims["locate_2"].value) == (35, 10)
    (x0, _), (x1, _) = dims["locate_1"].extra["sheet_pts"]
    assert abs(x1 - x0) == pytest.approx(35 * p.views[0].scale, abs=.02)
    with pytest.raises(CadError, match="看不到 y 方向"):
        planned(stand, location_dims=[dict(view="front", axis="y", start=dict(part="base", side="min"), end=dict(part="p1", side="max"))])


def test_solidworks_gets_native_instructions(stand):  # noqa: F811
    a = stand._models()["Stand"].resolved
    p = planned(stand, place_notes=NOTES, bom_remarks={"Post": "参考"},
                location_dims=[dict(view="front", axis="z", start=dict(part="base", side="max"), end=dict(part="p2", side="max"))])
    ops = compile_drawing(p, "Stand.SLDASM", assembly_instances=a.instances)
    note, = [op for op in ops if op.op == "component_notes"]
    assert [n["instance"] for n in note.args["notes"]] == ["p1", "base"] and note.args["notes"][0]["keys"]
    table, = [op for op in ops if op.op == "bom_table"]
    assert [r["remark"] for r in table.args["rows"] if "remark" in r] == ["参考"]
    dim, = [op for op in ops if op.op == "overall_dimension" and op.args["ref"] == "locate_1"]
    assert dim.args["value"] == 10 and len(dim.args["pts"]) == 2
    text, = [op for op in ops if op.op == "projection_note"]
    assert "第一角" in text.args["text"]


def test_installed_version_needs_acceptance(stand):  # noqa: F811
    refused = server.cad_build_drawing(DrawingSpec(model="Stand", assembly_steps=STEPS))
    assert refused["ok"] is False and "整体验收" in str(refused)
    p = planned(stand)
    at = p.notes.index("整体验收：")
    assert re.match(r"1\) 立柱", p.notes[at + 1]) and at < p.notes.index("装配步骤：")
    part_only = server.cad_build_drawing(DrawingSpec(model="Base", acceptance=["不晃动"]))
    assert part_only["ok"] is False and "只用于装配图" in str(part_only)


def test_old_drawings_keep_their_digest():
    payload = DrawingSpec(model="A").planning_payload()
    assert not {"acceptance", "place_notes", "bom_remarks", "location_dims"} & payload.keys()


def test_component_note_attaches_to_its_own_part(monkeypatch):
    from types import SimpleNamespace as NS

    from cadmcp.adapters.solidworks import executor as ex

    moved, inserted = [], []
    components = [NS(Component=NS(Name2=f"Post-{k}", place=k)) for k in (1, 2)]
    annotation = NS(IsDangling=lambda: False, GetLeaderSide=lambda: 1, SetLeader3=lambda *a: 0,
                    SetPosition2=lambda *p: moved.append(p) or True)
    fake = NS(views={"front": NS(Name="V1", RootDrawingComponent=NS(GetChildren=lambda: components))},
              model=NS(ActivateView=lambda n: True, ClearSelection2=lambda f: True,
                       InsertNote=lambda t: inserted.append(t) or NS(GetAnnotation=lambda: annotation)),
              _qi=lambda o, _: o, _comp_keys=lambda c: {"post"}, _k=lambda _, d: d,
              _placed_as_planned=lambda c, row: c.place == row["transform"], _select_balloon_target=lambda v, dc, at: dc is components[1],
              _native_annotation_targets=lambda a: [components[1]], _balloon_entity_matches=lambda e, n: e.Component.Name2 == n)
    monkeypatch.setattr(ex, "_assembly_transform_data", lambda t: t)
    run = next(v for v in vars(ex).values() if isinstance(v, type) and hasattr(v, "op_component_notes")).op_component_notes
    note = dict(ref="place_note_1", view="front", instance="p2", text="此处\n焊接", keys=["post"], transform=2, anchor=[0, 0], pos=[.1, .2])
    run(fake, [note])
    assert inserted == ["此处\r焊接"] and moved == [(.1, .2, 0.)]
    with pytest.raises(ex.OpFailed, match="指不到这些件"):
        run(fake, [note | {"transform": 1}])
