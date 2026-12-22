"""Slot groups sharing a projected view must retain distinct witnesses."""
from copy import deepcopy
from math import dist

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.hole_note_print import (
    OpFailed, replay_slot_notes, verify_reverse_counterbores,
)
from cadmcp.detailing import check_drawing, plan_part_drawing, slot_note_plan
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def plate(angles, *, base="extrude", view="top", table=False):
    features = [dict(feature="hole", name=f"Pair{i}", type="slot", size=6.6,
                     slot_length=10, slot_angle=a, positions=[[-30, y], [30, y]])
                for i, (a, y) in enumerate(zip(angles, (20, -20), strict=True))]
    if table:
        # The first hole owns a shared X coordinate, the second only table coordinates.
        features.insert(0, dict(feature="hole", name="Round", type="simple", size=4,
                                positions=[[-30, 0], [35, 0]]))
    part = resolve_part(PartSpec.model_validate(dict(
        name="Trial", title="Plate", part_no="TEST-01", material="Q235", surface_treatment="none",
        base=dict(type=base, profile=dict(shape="rect", width=120, height=80), thickness=6),
        features=features)))
    sheet = DrawingSpec(model="Trial", scale=1, sheet="A3", sections="none", hole_table=table,
                        views=[dict(type=view)])
    plan = plan_part_drawing(sheet, part, preserve_views=True)
    assert not [e for e in check_drawing(plan) if e["severity"] == "error"]
    return part, plan


@pytest.mark.parametrize("angles,base,view,expected", [
    ((0, 90), "extrude", "top", (0, 90)),
    ((0, 30), "sheet_metal", "top", (0, 30)),
    ((180, 30), "extrude", "bottom", (0, 150)),
    ((90, -90), "sheet_metal", "top", (90, 90)),
    ((30, 30), "extrude", "top", (30, 30)),
])
def test_group_leaders_attach_to_the_correct_slot_ends(angles, base, view, expected):
    part, plan = plate(angles, base=base, view=view)
    ops = compile_model_drawing(plan, "Trial.SLDPRT", part, {}, "cut")
    notes = slot_note_plan(plan)
    export = ops[-1].args
    assert export["required"] and export["reopen_saved"] and export["reverse_counterbores"] == notes
    assert [n["slot_angle_deg"] for n in notes] == list(expected)
    leaders = {o.args["ref"]: o.args for o in ops if o.op == "leader_note"}
    for hole, angle, note in zip(part.holes, expected, notes, strict=True):
        assert note["text"] == f"2×腰型孔 宽6.6 中心距10 通 自右逆时针{angle}°"
        assert leaders[hole.name]["exit_rim"] == note["rim"]
        point = note["rim"]["center_mm"]
        assert point[2] == pytest.approx(6 if view == "top" else 0)
        ends = [p for inst in hole.instances for p in hole.capsule(inst)[:2]]
        assert min(dist(point[:2], p) for p in ends) < 1e-6
    a, b = [d for d in plan.dims if d.ref in leaders]
    a.at, b.at = b.at, a.at
    assert any(e["rule"] == "D029" for e in check_drawing(plan))
    with pytest.raises(CadError, match="rim"):
        compile_model_drawing(plan, "Trial.SLDPRT", part, {}, "cut")


@pytest.mark.parametrize("angle", [0, 30, 90])
def test_inner_half_of_end_circle_is_not_a_slot_edge(angle):
    _, plan = plate((angle, 90))
    dim = next(d for d in plan.dims if d.ref == "Pair0")
    center = slot_note_plan(plan)[0]["rim"]["center_mm"][:2]
    dim.at = tuple(2 * c - p for c, p in zip(center, dim.at, strict=True))
    assert any(e["rule"] == "D029" for e in check_drawing(plan))
    with pytest.raises(CadError, match="rim"):
        slot_note_plan(plan)


@pytest.mark.parametrize("angles", [(0, 90), (0, 0), (30, 30)])
def test_saved_groups_bind_by_rim_even_when_their_text_matches(angles):
    _, plan = plate(angles)
    notes = slot_note_plan(plan)
    bindings = [dict(ref=n["ref"], role="top", view="V", name=f"N{i}") for i, n in enumerate(notes)]
    rows = [dict(name=b["name"], view="V", view_role="top", text=n["text"], printed=n["text"],
                 fragments=[dict(text=n["text"])], status="verified", layout_status="clear",
                 leader_attached=True, leader_circle=deepcopy(n["rim"]))
            for b, n in zip(bindings, notes, strict=True)]
    verify_reverse_counterbores(notes, bindings, rows)
    rows.reverse()
    for i, row in enumerate(rows):
        row.update(view="New", name=f"Renamed{i}")
    replay_slot_notes(notes, rows)
    rows[0]["leader_circle"] = rows[1]["leader_circle"]
    with pytest.raises(OpFailed, match="planned end arc"):
        replay_slot_notes(notes, rows)


@pytest.mark.parametrize("angles", [(0, 90), (0, 30), (30, 45)])
def test_hole_table_preserves_slot_coordinates_and_zero_datums(angles):
    part, plan = plate(angles, table=True)
    assert [row["group"] for row in plan.hole_table] == ["Round", "Round"]
    ops = compile_model_drawing(plan, "Trial.SLDPRT", part, {}, "cut")
    chains = {o.args["datum_ref"]: o.args["targets"] for o in ops if o.op == "ordinate_dimensions"}
    assert {k: [t["value_mm"] for t in targets] for k, targets in chains.items()} == {
        "ord:top.x=0": [30, 90], "ord:top.y=0": [20, 60],
    }
    assert chains["ord:top.x=0"][1]["slot_center"]
    assert chains["ord:top.y=0"][0]["slot_center"]
