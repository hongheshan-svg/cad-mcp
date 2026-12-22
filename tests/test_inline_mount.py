import pytest
from pydantic import ValidationError

from cadmcp.inline_mount import InlineMount, plan_inline_mount


def example():
    base = dict(anchor_x_mm=[0., 31., 57.], near_mm=[-24., 77., 3.], far_mm=[-92., 77., 3.],
                existing_grip_mm=13., bearing_limit_mm=16.)
    return dict(basis="bench", sites=[dict(base, occurrence=k) for k in ("A", "B")],
                plate_no="TR-01", spacer_no="TR-02", material="AL6061-T6", treatment="test", revision="T1",
                body_length_mm=68., axis_to_face_mm=11., hole_pitch_mm=27., axis_to_row_mm=14.,
                valve_clearance_mm=5.5, anchor_clearance_mm=9., spacer_od_mm=15., thickness_mm=8.,
                margin_mm=11., root_radius_mm=16., min_wall_mm=2., screw_lengths_mm=[45., 50., 55.],
                min_engagement_mm=11., max_penetration_mm=16., stack_error_mm=.75)


def test_shared_specs_compile_for_solidworks_and_retain_warnings():
    from cadmcp.adapters.solidworks.compile import compile_part, compile_drawing
    from cadmcp.ir import PartSpec, DrawingSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.detailing import plan_part_drawing, check_drawing
    from cadmcp.rules import summarize

    r = plan_inline_mount(example())
    assert r["status"] == "hold" and not r["issues"] and not r["production_release"]
    assert r["valve_center_mm"] == [-58., 91.] and r["spacer_height_mm"] == 14.
    assert r["shared_lengths_mm"] == [50.] and r["station_checks"][0]["length_window_mm"] == [46.75, 50.25]
    for k, count in (("plate", 2), ("spacer", 6)):
        item = r["specs"][k]
        part = PartSpec.model_validate(item["part"])
        model = resolve_part(part)
        assert compile_part(part, model)
        sheet = DrawingSpec.model_validate(item["drawing"])
        assert sheet.title_block["designer"] == "AI" and sheet.title_block["Quantity"] == str(count)
        plan = plan_part_drawing(sheet, model)
        assert summarize(check_drawing(plan))["passed"]
        assert compile_drawing(plan, part.name+".SLDPRT")
    assert r["specs"]["spacer"]["rules"]["warnings"]


@pytest.mark.parametrize("changes,issue", [
    (dict(near_mm=[-24., 78.2, 3.]), "B:port_axis_or_span"),
    (dict(anchor_x_mm=[0., 30., 57.]), "B:different_layout"),
    (dict(bearing_limit_mm=14.99), "B:spacer_overhang"),
    (dict(existing_grip_mm=18.), "no_shared_anchor_length"),
])
def test_station_conflicts_do_not_emit_parts(changes, issue):
    q = example()
    q["sites"][1].update(changes)
    r = plan_inline_mount(q)
    assert issue in r["issues"] and not r["specs"] and not r["shared_lengths_mm"]


def test_wall_corner_and_validation():
    assert "spacer_wall" in plan_inline_mount(dict(example(), spacer_od_mm=12.))["issues"]
    assert "inside_corner" in plan_inline_mount(dict(example(), root_radius_mm=25.))["issues"]
    q = example()
    q["sites"][1]["occurrence"] = "A"
    with pytest.raises(ValidationError):
        InlineMount.model_validate(q)


def test_planning_before_cad():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    flow = plan_workflow([], Library.default(), activities=["inline-mount"])
    assert "pneumatic#多站共用直通阀安装板" in flow["topics"]
    assert "cad_design_inline_mount" in flow["activities"]["suggested_tools"]
