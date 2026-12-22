import math
from copy import deepcopy

import pytest

from cadmcp.adapters.solidworks.compile import compile_drawing
from cadmcp.adapters.solidworks.hole_note_print import verify_reverse_counterbores, OpFailed
from cadmcp.detailing import (check_drawing, plan_part_drawing, slot_note_plan, _view_box,
                               _leader_enters_box)
from cadmcp.errors import CadError
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.gateway.service import CadService
from cadmcp.gateway.sw_preflight import preflight
from cadmcp.indexed_mount import plan_indexed_mount
from cadmcp.ir import PartSpec, DrawingSpec
from cadmcp.ir.resolve import resolve_part
from test_indexed_mount import example


def single(face, role, angle, depth="through"):
    part = PartSpec.model_validate(dict(
        name="Test", part_no="TR-01", title="Plate", material="AL6061", surface_treatment="none",
        base=dict(type="extrude", profile=dict(shape="rect", width=90, height=76), thickness=32),
        features=[dict(feature="hole", name="Slot", type="slot", size=6, depth=depth, face=face,
                       positions=[[0, 0 if face in ("bottom", "top") else 16]], slot_length=14, slot_angle=angle)]))
    spec = DrawingSpec(model="Test", sheet="A3", sections="none", views=[dict(type=role)])
    return plan_part_drawing(spec, resolve_part(part), preserve_views=True)


@pytest.mark.parametrize("face, role, angle, value, axis, at", [
    ("top", "top", 30, 30, 2, 32), ("top", "bottom", 30, 150, 2, 0),
    ("bottom", "bottom", -30, 30, 2, 0), ("bottom", "top", -30, 150, 2, 32),
    ("front", "front", 210, 30, 1, -38), ("front", "back", 30, 150, 1, 38),
    ("back", "back", 30, 150, 1, 38), ("right", "right", -30, 150, 0, 45),
    ("left", "left", 30, 150, 0, -45), ("left", "right", 30, 30, 0, 45),
])
def test_slot_projection(face, role, angle, value, axis, at):
    plan = single(face, role, angle)
    note, = slot_note_plan(plan)
    assert note["role"] == role and note["slot_angle_deg"] == pytest.approx(value)
    assert note["text"].endswith(f"自右逆时针{value}°")
    rim = note["rim"]
    assert rim["diameter_mm"] == 6 and rim["center_mm"][axis] == pytest.approx(at)
    assert math.dist([v for i, v in enumerate(rim["center_mm"]) if i != axis],
                     [0, 0 if axis == 2 else 16]) == pytest.approx(7)


@pytest.mark.parametrize("angle", [0, 90, 180, -90])
def test_axial_slots_unchanged(angle):
    plan = single("top", "top", angle)
    assert not slot_note_plan(plan)
    assert next(d.text for d in plan.dims if d.ref == "Slot") == "腰型孔 宽6 中心距14 通"


def test_wrong_face_and_shallow_angle():
    with pytest.raises(CadError, match="face view"):
        single("top", "front", 30)
    with pytest.raises(CadError, match="face view"):
        single("top", "bottom", 30, 5)
    note, = slot_note_plan(single("top", "top", 89.9999))
    assert "89.9999°" in note["text"]


@pytest.mark.parametrize("fault", ["missing", "duplicate", "angle", "width", "wrong_cap"])
def test_broken_plan_blocked(fault):
    plan = single("top", "top", 30)
    dim = next(d for d in plan.dims if d.ref == "Slot")
    if fault == "missing":
        plan.dims.remove(dim)
    if fault == "duplicate":
        plan.dims.append(deepcopy(dim))
    if fault == "angle":
        dim.text = dim.text.replace("30°", "150°")
    if fault == "width":
        dim.text = dim.text.replace("宽6", "宽7")
    if fault == "wrong_cap":
        dim.at = (0., 0.)
    assert any(f["rule"] == "D029" and f["severity"] == "error" for f in check_drawing(plan))
    with pytest.raises(CadError):
        compile_drawing(plan, "Test.SLDPRT")


@pytest.mark.parametrize("frame", [10, 25])
def test_pair_on_adjustment_plate(frame):
    result = plan_indexed_mount(example())
    part = PartSpec.model_validate(result["plate"]["part"])
    sheet = DrawingSpec.model_validate(result["plate"]["drawing"])
    plan = plan_part_drawing(sheet, resolve_part(part), frame_left_mm=frame)
    notes = slot_note_plan(plan)
    assert len(notes) == 2 and not check_drawing(plan)
    ops = compile_drawing(plan, "Plate.SLDPRT")
    export = ops[-1].args
    assert export["required"] and export["reopen_saved"] and export["reverse_counterbores"] == notes
    report = preflight(CadService, [DrawingJob(part=part, drawing=sheet)], None, None, frame)
    assert report["documents"][1]["saved_slot_notes"] == notes
    leaders = [o.args for o in ops if o.op == "leader_note" and o.args.get("exit_rim")]
    assert len(leaders) == 2
    for lead, spec, track in zip(leaders, notes, result["tracks"], strict=True):
        assert lead["exit_rim"] == spec["rim"]
        assert lead["text"] == spec["text"] and spec["slot_angle_deg"] == pytest.approx(track["angle_deg"])
        assert min(math.dist(spec["rim"]["center_mm"][:2], pt) for pt in track["end_centers_mm"]) < 1e-6
        for view in plan.views:
            if view.type != spec["role"]:
                assert not _leader_enters_box(lead["anchor"], lead["text_pos"], _view_box(view))
    assert abs(leaders[0]["text_pos"][1] - leaders[1]["text_pos"][1]) > 6
    dim = next(d for d in plan.dims if d.ref == "Slot1")
    dim.extra["label"]["elbow"] = next(v.origin_on_sheet for v in plan.views if v.type == "front")
    assert any(f["rule"] == "D029" for f in check_drawing(plan))


def test_read_saved_blind_slot_and_require_depth_symbol(monkeypatch):
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks import hole_note_print as reader
    from cadmcp.adapters.solidworks.compile import HOLE_NOTE_SYMBOLS

    spec, = slot_note_plan(single("top", "top", 30, 5))
    annotation = SimpleNamespace(GetName=lambda: "Note", Layer="")
    note = SimpleNamespace(GetText=lambda: spec["text"].translate(HOLE_NOTE_SYMBOLS),
                           GetAnnotation=lambda: annotation)
    view = SimpleNamespace(Name="View", GetName2=lambda: "Sheet1", Angle=0.,
                           GetOrientationName=lambda: "*Front")
    drawing = SimpleNamespace(GetViews=lambda: [[view]], GetSheetNames=lambda: ["Sheet1"])
    ex = SimpleNamespace(_qi=lambda x, _: x, _native_annotation_visible=lambda _: True)
    monkeypatch.setattr(reader, "view_notes", lambda *_: [note])
    monkeypatch.setattr(reader, "_leader_circle", lambda *_: spec["rim"])
    monkeypatch.setattr(reader, "note_line_geometry", lambda *_: dict(fragments=[dict(text=spec["text"])]))
    row, = reader.read(ex, drawing)
    assert row["view_role"] == "top" and row["leader_attached"]
    row.update(status="verified", layout_status="clear", printed=spec["text"].replace("↧", ""))
    evidence = dict(hole_note_print_checks=[row])
    with pytest.raises(CadError):
        CadService._verify_slot_print("blind slot", [spec], evidence)
    row["symbols"] = [dict(symbol="↧", status="verified")]
    CadService._verify_slot_print("blind slot", [spec], evidence)
    assert evidence["saved_slot_notes"] == [spec]


@pytest.mark.parametrize("fault", [None, "stale", "pdf", "view", "wrong_end", "wrong_depth", "display",
                                   "detached", "duplicate", "crossing", "missing"])
def test_check_native_and_replay_after_rename(fault):
    spec, = slot_note_plan(single("top", "top", 30))
    binding = dict(ref=spec["ref"], role="top", view="View 1", name="N1")
    row = dict(name="N1", view="View 1", view_role="top", text=spec["text"], printed=spec["text"],
               fragments=[dict(text=spec["text"])], status="verified", layout_status="clear",
               leader_attached=True, leader_circle=deepcopy(spec["rim"]))
    rows = [row]
    if fault == "stale":
        row["text"] = row["text"].replace("30°", "150°")
    if fault == "pdf":
        row["printed"] = row["printed"].replace("30°", "")
    if fault == "view":
        row["view_role"] = "bottom"
    if fault == "wrong_end":
        row["leader_circle"]["center_mm"][0] *= -1
    if fault == "wrong_depth":
        row["leader_circle"]["center_mm"][2] = 0
    if fault == "display":
        row["fragments"][0]["text"] += "0"
    if fault == "detached":
        row["leader_attached"] = False
    if fault == "duplicate":
        rows.append(dict(row, name="N2"))
    if fault == "crossing":
        row["layout_status"] = "crossing"
    if fault == "missing":
        rows.clear()
    proof = dict(hole_note_print_checks=rows)
    if fault:
        with pytest.raises(OpFailed):
            verify_reverse_counterbores([spec], [binding], rows)
        with pytest.raises(CadError, match="cannot verify slot notes"):
            CadService._verify_slot_print("plate", [spec], proof)
    else:
        verify_reverse_counterbores([spec], [binding], rows)
        row.update(view="Other", name="New")
        CadService._verify_slot_print("plate", [spec], proof)
        assert proof["saved_slot_notes"] == [spec]
