import math

import pytest

from cadmcp.indexed_mount import plan_indexed_mount
from test_mount_anchor import trial


def example(**changes):
    return dict(dict(basis="fixture", mount=trial(), trial_no="TEST-SLOT", pivot_mm=[25., 48.],
                     outlet_mm=[6., 77., 3.], half_angle_deg=6.,
                     shank_max_mm=5., valve_bore_min_mm=5.4, position_loss_mm=.1, gap_mm=.06,
                     widths_mm=[5.6, 6.2, 6.8, 7.4], width_error_mm=.06, length_error_mm=.06,
                     pitch_step_mm=.2, outline_step_mm=.5, wall_mm=3., washer_land_min_mm=12.8,
                     washer_od_max_mm=13., lip_mm=2.3, arm_width_limit_mm=64., arm_height_limit_mm=125.), **changes)


def test_adjustment_and_compilation():
    from cadmcp.adapters.solidworks.compile import compile_part, compile_drawing
    from cadmcp.detailing import plan_part_drawing, check_drawing
    from cadmcp.ir import PartSpec, DrawingSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.rules import summarize

    r = plan_indexed_mount(example())
    assert r["status"] == "hold" and not r["issues"] and r["selected_width_mm"] == 6.2
    assert not any(r[k] for k in ("production_release", "motion_authorized", "purchase_authorized"))
    assert [a["issues"] for a in r["candidates"]] == [["slot_gap"], [], [], ["washer_lip"]]
    assert all(p["tube_span_mm"] == pytest.approx(30.) for p in r["poses"])
    assert r["poses"][0]["fixed_valve_miss_mm"] > 5
    plate = r["plate"]
    part = PartSpec.model_validate(plate["part"])
    model = resolve_part(part)
    assert sum(o.op == "sketch_slot_uv" for o in compile_part(part, model)) == 2
    sheet = DrawingSpec.model_validate(plate["drawing"])
    assert sheet.title_block["designer"] == "AI" and sheet.title_block["Quantity"] == "2"
    plan = plan_part_drawing(sheet, model)
    assert compile_drawing(plan, "plate.SLDPRT") and not summarize(check_drawing(plan))["errors"]


@pytest.mark.parametrize("pivot", [[25., 48.], [-82., 99.], [-40., 45.], [0., 91.]])
def test_both_screws_inside_finished_slots(pivot):
    q = example(pivot_mm=pivot)
    r = plan_indexed_mount(q)
    p = r["plate"]["part"]["parameters"]
    u, v = pivot
    for i, x in enumerate((-71.5, -44.5), 1):
        prefix = f"Track{i}"
        t = math.radians(p[prefix+"Angle"])
        half = (p[prefix+"Pitch"] - q["length_error_mm"])/2
        for j in range(-50, 51):
            a = math.radians(q["half_angle_deg"]*j/50)
            dx = u + (x-u)*math.cos(a) - (91-v)*math.sin(a) - p[prefix+"X"]
            dy = v + (x-u)*math.sin(a) + (91-v)*math.cos(a) - p[prefix+"Y"]
            s = min(half, max(-half, dx*math.cos(t) + dy*math.sin(t)))
            loss = math.hypot(dx-s*math.cos(t), dy-s*math.sin(t)) + q["position_loss_mm"]
            assert (p["SlotW"]-.06-5.)/2-loss >= .06
            assert (12.8-p["SlotW"]-.06)/2-loss >= 2.3


@pytest.mark.parametrize("change, issue", [
    (dict(widths_mm=[5.6]), "slot_gap"), (dict(widths_mm=[7.4]), "washer_lip"),
    (dict(arm_width_limit_mm=48.), "arm_width"), (dict(arm_height_limit_mm=100.), "arm_height"),
    (dict(valve_bore_min_mm=5.2), "valve_gap"), (dict(half_angle_deg=20.), "slot_web"),
])
def test_rejected(change, issue):
    r = plan_indexed_mount(example(**change))
    assert r["plate"] is None and "no_common_slot_width" in r["issues"]
    assert all(issue in c["issues"] for c in r["candidates"])


@pytest.mark.parametrize("change", [dict(pivot_mm=[-71.5, 91.]), dict(half_angle_deg=91.),
                                    dict(outlet_mm=[6., 77., 4.]), dict(widths_mm=[6.2, 6.2])])
def test_bad_input(change):
    with pytest.raises(ValueError):
        plan_indexed_mount(example(**change))


def test_unusable_base():
    q = example()
    q["mount"]["sites"][1]["anchor_x_mm"] = [0., 31., 58.]
    r = plan_indexed_mount(q)
    assert r["plate"] is None and r["issues"]
