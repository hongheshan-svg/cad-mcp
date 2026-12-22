import math

import pytest
from pydantic import ValidationError

from cadmcp.inline_mount import InlineMount, plan_inline_mount
from test_inline_mount import example


def trial():
    q = example()
    q["strip"] = dict(basis="plane", width_mm=19., end_mm=9.5, bevel_mm=2.,
                      placement_error_mm=.15, flat_width_mm=16., flat_end_mm=10., plate_bore_mm=10.)
    q["anchor"] = dict(basis="fixture", major_mm=8., seat_bore_mm=9., head_land_od_mm=14.,
                       head_envelope_mm=15.1, radial_loss_mm=.15, grip_error_mm=.35,
                       thread_depth_mm=18., thread_error_mm=.3, pilot_depth_mm=22., pilot_error_mm=.3,
                       tap_entry_loss_mm=1., tap_end_loss_mm=1.2, min_overlap_mm=8., min_bottom_mm=.8,
                       max_compression_N=1800., options=[
                           dict(code=f"B{length:g}", length_mm=length, length_error_mm=.4,
                                full_start_mm=8., tip_loss_mm=1.25, root_mm=9.2)
                           for length in q["screw_lengths_mm"]])
    return q


def test_shared_anchor_and_local_support():
    r = plan_inline_mount(trial())
    assert not r["issues"] and r["shared_lengths_mm"] == [50.]
    a = r["anchor_screen"]
    assert a["shared_codes"] == ["B50"] and not a["strength_verified"]
    for site in r["station_checks"]:
        bolt = site["anchor_checks"][1]
        assert bolt["projection_mm"] == [14.25, 15.75]
        assert bolt["thread_overlap_mm"] == 12.
        assert bolt["underhead_margin_mm"] == pytest.approx(.25)
    area = math.pi*(14**2-10.3**2)/4
    assert a["local_disk_areas_mm2"]["head"] == pytest.approx(area)
    assert a["mean_pressure_MPa"]["head"] == pytest.approx(1800/area)
    assert r["support_face"]["wall_mm"] == pytest.approx(3.)
    assert r["support_face"]["below_edge_screen"] and "support_face_below_edge_screen" in r["pending"]
    assert r["status"] == "hold" and not r["production_release"] and not r["purchase_authorized"]


def test_short_strip_end_limits_the_contact_face():
    q = trial()
    q["strip"]["end_mm"] = 7.
    r = plan_inline_mount(q)
    assert not r["issues"]
    assert r["support_face"]["wall_mm"] == pytest.approx(2.5)


def test_strip_solidworks_plan_nonuniform_pitch():
    from cadmcp.adapters.solidworks.compile import compile_part, compile_drawing
    from cadmcp.ir import PartSpec, DrawingSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.detailing import plan_part_drawing

    q = trial()
    for site in q["sites"]:
        site["anchor_x_mm"][1] = 24.
    del q["anchor"]["max_compression_N"]
    r = plan_inline_mount(q)
    assert r["anchor_screen"]["mean_pressure_MPa"] == dict(head=None, support=None)
    assert r["specs"]["plate"]["part"]["parameters"]["AnchorD"] == 10.
    strip = r["specs"]["spacer"]["part"]
    assert strip["parameters"]["Bore"] == 9. and strip["parameters"]["Offset1"] == 24.
    for item in r["specs"].values():
        part = PartSpec.model_validate(item["part"])
        model = resolve_part(part)
        assert compile_part(part, model)
        sheet = DrawingSpec.model_validate(item["drawing"])
        assert sheet.title_block["designer"] == "AI" and sheet.title_block["Quantity"] == "2"
        assert compile_drawing(plan_part_drawing(sheet, model), part.name+".SLDPRT")


@pytest.mark.parametrize("failure", [
    "underhead_clearance", "unknown_head_root", "complete_threads", "shank_clearance", "tap_beyond_pilot",
])
def test_anchor_rejection_does_not_emit_parts(failure):
    q = trial()
    if failure == "underhead_clearance":
        del q["strip"]
    elif failure == "unknown_head_root":
        del q["anchor"]["options"][1]["root_mm"]
    elif failure == "complete_threads":
        q["anchor"]["tap_entry_loss_mm"] = 5.5
    elif failure == "shank_clearance":
        q["anchor"]["seat_bore_mm"] = 8.2
    else:
        q["anchor"]["pilot_depth_mm"] = 18.
    r = plan_inline_mount(q)
    assert failure in r["station_checks"][0]["anchor_checks"][1]["failures"]
    assert not r["specs"] and not r["shared_lengths_mm"] and not r["anchor_screen"]["shared_codes"]


@pytest.mark.parametrize("change,issue", [
    (dict(placement_error_mm=.6), "flat_end"), (dict(flat_width_mm=15.), "flat_side"),
    (dict(bevel_mm=3.5), "foot_wall"),
])
def test_strip_plane(change, issue):
    q = trial()
    q["strip"].update(change)
    r = plan_inline_mount(q)
    assert issue in r["issues"] and not r["specs"] and not r["anchor_screen"]["shared_codes"]


def test_anchor_inventory_validation():
    for change in [dict(code="B50"), dict(length_mm=44.), dict(length_error_mm=.41)]:
        q = trial()
        q["anchor"]["options"][0].update(change)
        with pytest.raises(ValidationError):
            InlineMount.model_validate(q)
