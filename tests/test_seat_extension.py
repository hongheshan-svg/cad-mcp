import math

import pytest
from pydantic import ValidationError

from cadmcp.ir import PartSpec, DrawingSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.seat_extension import trial_seat_extension
from test_mount_anchor import trial


def case():
    q = trial()
    s = dict(basis="test", material="S45C", density_kg_m3=7800., treatment="test",
             length_mm=96., width_mm=80., thickness_mm=19., row_inset_mm=8.5, row_bore_mm=9.,
             pilot_mm=36., pilot_inset_mm=30., pocket_length_mm=56., pocket_width_mm=45.,
             other_pocket_widths_mm=[46.], floor_mm=7., root_mm=14., front_chamfer_mm=16.,
             rear_chamfer_mm=2., mouth_chamfer_mm=.8,
             fit=dict(basis="test", channel="Channel", bore="Pilot", shoulder_diameter_mm=48.,
                      across_flats_mm=42., pilot_diameter_mm=34.8, flat_length_mm=16.,
                      pilot_length_mm=18., nut_span_mm=7.))
    # 共用装配样例按本座的厚度、后缘距、宽度和孔径重新登记
    for site in q["sites"]:
        site.update(existing_grip_mm=19., bearing_limit_mm=17.)
    q["strip"].update(flat_width_mm=17., flat_end_mm=11.5)
    q["anchor"]["seat_bore_mm"] = 9.
    return dict(mount=q, seat=s, trial_no="TEST-T", step_mm=.5, edge_reserve_mm=.1,
                limits_mm={"A": 3., "B": 3.}, options=[
                    dict(code="thin", width_mm=19., end_mm=9.5, bevel_mm=1.9),
                    dict(code="long", width_mm=22., end_mm=10., bevel_mm=.6),
                    dict(code="short", width_mm=20., end_mm=9.3, bevel_mm=.4)])


def test_reverse_dimension_corner_and_common_candidate():
    q = case()
    r = trial_seat_extension(q)
    assert r["status"] == "hold" and not r["production_release"] and not r["purchase_authorized"]
    assert r["original_wall_ceiling_mm"] == pytest.approx(3.85)
    assert r["support_extension_lower_bound_mm"] == 1.0
    assert r["selected"] == "short" and "pocket_width_conflict" in r["pending"]
    thin, long, short = r["candidates"]
    assert "support_edge" in thin["issues"]
    assert long["extension_mm"] == 3 and long["minimum_extension_mm"]["rear"] == pytest.approx(2.15)
    assert short["extension_mm"] == 1.5 and short["support_wall_mm"] == pytest.approx(4.8)
    assert short["contact_margins_mm"]["corner"] == pytest.approx(.3/math.sqrt(2))
    assert q["mount"]["sites"][0]["bearing_limit_mm"] == 17.
    assert r["trial"]["mount"]["anchor_screen"]["shared_codes"] == ["B55"]


def test_seat_frame_preserves_nonuniform_row_and_channel():
    from cadmcp.adapters.solidworks.compile import compile_part, compile_drawing
    from cadmcp.detailing import plan_part_drawing, check_drawing
    from cadmcp.rules import summarize

    q = case()
    for site in q["mount"]["sites"]:
        site["anchor_x_mm"][1] = 22.
    r = trial_seat_extension(q)
    seat = r["trial"]["specs"]["seat"]
    part = PartSpec.model_validate(seat["part"])
    model = resolve_part(part)
    x = model.bbox.xmax
    pilot, mounts = model.holes
    assert [a.xyz[1] for a in mounts.instances] == [28.5, 6.5, -28.5]
    assert all(x-a.xyz[0] == 87.5 for a in mounts.instances)
    assert x-pilot.instances[0].xyz[0] == 30.
    assert x-model.pockets[0]["profile"].bbox2d[0] == 56.
    assert compile_part(part, model)
    drawing = DrawingSpec.model_validate(seat["drawing"])
    assert drawing.title_block["designer"] == "AI" and drawing.title_block["Quantity"] == "2"
    plan = plan_part_drawing(drawing, model)
    assert summarize(check_drawing(plan))["passed"]
    assert compile_drawing(plan, part.name+".SLDPRT")


def test_single_station_limit_and_flat_end_fail_closed():
    q = case()
    q["limits_mm"]["B"] = 1.49
    r = trial_seat_extension(q)
    assert not r["selected"] and not r["trial"]
    assert "B:extension_limit" in r["candidates"][-1]["issues"]
    q["options"] = [dict(q["options"][-1], end_mm=11.3)]
    assert "end" in trial_seat_extension(q)["candidates"][0]["issues"]


def test_native_assembly_plan_registers_all_three_rows(svc):
    from cadmcp.adapters.solidworks.compile import compile_assembly, compile_drawing
    from cadmcp.detailing import plan_assembly_drawing, check_drawing
    from cadmcp.ir import AssemblySpec
    from cadmcp.ir.assembly_resolve import apply
    from cadmcp.rules import summarize

    q = case()
    for site in q["mount"]["sites"]:
        site["anchor_x_mm"][1] = 22.
    r = trial_seat_extension(q)["trial"]
    svc.change_begin("SeatTrial")
    models = {}
    for key, spec in r["specs"].items():
        part = PartSpec.model_validate(spec["part"])
        svc.build(part)
        models[key] = resolve_part(part)
    assembly = AssemblySpec.model_validate(r["station"]["assembly"])
    svc.build(assembly)
    a = svc._models()[assembly.name].resolved
    poses = {i.id: i.transform for i in a.instances}
    for key, name in (("seat", "Mounts"), ("spacer", "Row"), ("plate", "Base")):
        row, = [h for h in models[key].holes if h.name == name]
        for x, inst in zip([0., 22., 57.], row.instances, strict=True):
            assert apply(poses[key], inst.xyz)[:2] == pytest.approx([x, 0.])
    assert apply(poses["seat"], [models["seat"].bbox.xmax, 0., 19.]) == pytest.approx([28.5, 87.5, 0.])
    assert poses["plate"][2][3] == models["spacer"].thickness
    ops = compile_assembly(assembly, a, {k: v.name+".SLDPRT" for k, v in models.items()})
    assert sum(o.op == "add_component" for o in ops) == 3
    plan = plan_assembly_drawing(DrawingSpec.model_validate(r["station"]["drawing"]), a)
    assert summarize(check_drawing(plan))["passed"]
    assert compile_drawing(plan, assembly.name+".SLDASM")


@pytest.mark.parametrize("problem", ["pitch", "surface", "missing_limit", "bore", "inset", "duplicate"])
def test_reject_unregistered_interfaces(problem):
    q = case()
    if problem == "pitch":
        q["mount"]["sites"][1]["anchor_x_mm"] = [0., 30., 57.]
    elif problem == "surface":
        q["mount"]["sites"][1]["bearing_limit_mm"] = 15.
    elif problem == "missing_limit":
        del q["limits_mm"]["B"]
    elif problem == "bore":
        q["seat"]["row_bore_mm"] = 9.5
    elif problem == "inset":
        q["seat"]["row_inset_mm"] = 3.
    else:
        q["options"].append(q["options"][0])
    with pytest.raises(ValidationError):
        trial_seat_extension(q)
