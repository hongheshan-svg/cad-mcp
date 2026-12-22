"""Topic selection uses the same IR and installed library as model builds."""
import anyio
import pytest

from cadmcp.design_workflow import parse_specs, plan_workflow
from cadmcp.errors import CadError
from cadmcp.gateway.server import init
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.library import Library


def block(name, **extra):
    return dict(name=name, part_no=name, title="示例板", material="45#",
                base=dict(type="extrude", thickness=12, profile=dict(shape="rect", width=120, height=80)), **extra)


# 虚构的气缸工位：底板、安装板和三件支承件，第五个组件是库里的气缸
BASE_PLATE = block("Demo_Base")
MOUNT_PLATE = block("Demo_Mount", features=[dict(feature="mount", name="Cyl", item="CYL-ISO32x50")])
ASSEMBLY = dict(name="Demo_Station", part_no="DEMO-00", title="示例气缸工位", components=[
    dict(id="base", source="part:Demo_Base"), dict(id="mount", source="part:Demo_Mount"),
    dict(id="left", source="part:Demo_Base"), dict(id="right", source="part:Demo_Base"),
    dict(id="cylinder", source="lib:CYL-ISO32x50")])


def seats():
    """带安装座位、但没有任何气动件的装配。"""
    site = dict(entry_mm=[0, 0, 0], inward=[0, 0, -1], drill_diameter_mm=5, drill_depth_mm=12,
                clearance_diameter_mm=6.6, web_mm=10, hole_type="plain",
                tap="base", plate="cover")
    return AssemblySpec(name="Seats", part_no="DEMO-10", title="示例座板组件", mounting_sites=[site],
                        components=[dict(id="base", source="part:Seat"), dict(id="cover", source="part:Cover")])


@pytest.fixture
def library():
    return Library.default()


def test_arc_mate_tools_are_specific_to_circular_travel(library):
    workflow = plan_workflow([], library, activities=["arc-slot"])
    assert "slot-adjustment#同心圆弧槽与共同转角" in workflow["topics"]
    tools = workflow["activities"]["suggested_tools"]
    assert "cad_inspect_arc_slots" in tools and "cad_design_arc_mate" in tools
    linear = plan_workflow([], library, activities=["slot-pattern"])
    assert "cad_design_arc_mate" not in linear["activities"]["suggested_tools"]


def test_slot_pattern_can_start_from_measured_assembly(library):
    workflow = plan_workflow([], library, activities=["slot-pattern"])
    assert "slot-fastening" in workflow["topics"]
    assert "cad_plan_slot_pattern_motion" in workflow["activities"]["suggested_tools"]
    assert not workflow["objects"]


def test_channel_plate_is_an_explicit_design_task(library):
    workflow = plan_workflow([], library, activities=["channel-plate"])
    assert "plate#从安装孔列反求开口导向座" in workflow["topics"]
    assert "cad_design_channel_plate" in workflow["activities"]["suggested_tools"]
    assert "cad_check_port_bank" in workflow["activities"]["suggested_tools"]
    assert "cad_check_bank_stroke" in workflow["activities"]["suggested_tools"]
    assert "cad_check_bank_reversal" in workflow["activities"]["suggested_tools"]
    assert "cad_check_bank_reversal" not in plan_workflow([pin()], library)["activities"]["suggested_tools"]
    assert "cad_check_bank_stroke" not in plan_workflow([pin()], library)["activities"]["suggested_tools"]
    assert "cad_check_port_bank" not in plan_workflow([pin()], library)["activities"]["suggested_tools"]
    assert "cad_design_channel_plate" not in plan_workflow([pin()], library)["activities"]["suggested_tools"]


def pin(**details):
    return PartSpec(name="Pin", part_no="PIN", title="气缸座", material="45#",
                    base=dict(type="shaft", steps=[dict(length=40, diameter=8)], **details))


def test_imprint_routes_only_to_installed_finger_review(library):
    plan = plan_workflow([], library, activities=["finger-imprint"])
    assert plan["status"] == "guidance_only"
    assert "motion#从产品反算夹爪仿形试件" in plan["topics"]
    assert "cad_plan_finger_imprint" in plan["activities"]["suggested_tools"]
    assert "cad_compare_transfer_rests" in plan["activities"]["suggested_tools"]
    assert not any(t.startswith("station-plan") for t in plan["topics"])


def test_parallel_fingers_routes_before_specs(library):
    plan = plan_workflow([], library, activities=["parallel-fingers"])
    assert plan["status"] == "guidance_only"
    assert "station-plan#平行夹指张开试装" in plan["topics"]
    assert "cad_plan_buffer_rack" in plan["activities"]["suggested_tools"]
    assert not any("pneumatic" in t for t in plan["topics"])


def test_reverse_counterbore_review_is_only_suggested_for_joint_comparison(library):
    for tasks in (["part-comparison"], ["counterbore-joint"], ["part-comparison", "counterbore-joint"]):
        result = plan_workflow([pin()], library, activities=tasks)
        assert ("cad_review_counterbore_faces" in result["activities"]["suggested_tools"]) == (len(tasks) == 2)


def test_side_locators_are_opt_in(library):
    for activities in (["side-locator"], ["selection"], ["pin-span"]):
        result = plan_workflow([pin()], library, activities=activities)
        tools = result["activities"]["suggested_tools"]
        assert ("cad_measure_side_locators" in tools) == ("side-locator" in activities)
        if "side-locator" in activities:
            assert {"cad_read_assembly_structure", "cad_find_locator_interfaces", "cad_compare_selection"} <= set(tools)
            assert "precision#侧靠定位销" in result["topics"]


def test_selection_is_available_without_an_actuator(library):
    result = plan_workflow([pin()], library, activities=["selection"])
    assert "design-priorities#选型比较" in result["topics"]
    assert result["activities"]["suggested_tools"] == ["cad_compare_selection"]


def test_clearance_check_is_specific_to_drawing_review(library):
    tool = "cad_check_balloon_clearance"
    assert tool not in plan_workflow([pin()], library)["activities"]["suggested_tools"]
    result = plan_workflow([pin()], library, activities=["balloon-clearance"])
    assert "bom#序号圆与尺寸线净距" in result["topics"]
    assert tool in result["activities"]["suggested_tools"]


def test_mixup_trials_are_explicit(library):
    tool = "cad_check_screw_mixups"
    assert tool not in plan_workflow([pin()], library)["activities"]["suggested_tools"]
    result = plan_workflow([pin()], library, activities=["screw-mixups"])
    assert "counterbore-joint#螺钉长度防错" in result["topics"]
    assert result["activities"]["suggested_tools"][-5:] == [
        "cad_prepare_review", tool, "cad_build_drawing", "cad_check_balloon_clearance", "cad_compare_selection"]


def test_replacement_checks_reach_before_comparing_candidates(library):
    result = plan_workflow([pin()], library, activities=["screw-substitution"])
    assert "service-route#按支承面试换螺钉" in result["topics"]
    assert result["activities"]["suggested_tools"] == [
        "cad_read_assembly_structure", "cad_check_screw_substitution", "cad_check_interference",
        "cad_compare_selection"]


def test_measured_seat_rework_is_an_explicit_workflow(library):
    result = plan_workflow([pin()], library, activities=["screw-seat"])
    assert "service-route#按实测螺钉加深沉孔" in result["topics"]
    assert "cad_plan_screw_seat" in result["activities"]["suggested_tools"]


def test_revision_comparison_is_only_planned_on_request(library):
    assert "cad_check_assembly_revision" not in plan_workflow([pin()], library)["activities"]["suggested_tools"]
    audit = plan_workflow([pin()], library, activities=["assembly-revision"])
    assert "bom#装配改版复核" in audit["topics"]
    assert "cad_check_assembly_revision" in audit["activities"]["suggested_tools"]
    assert "cad_check_drawing_views" in audit["activities"]["suggested_tools"]
    assert "design-priorities#选型比较" in audit["topics"]
    assert "cad_compare_selection" in audit["activities"]["suggested_tools"]


def test_tap_overlap_is_only_planned_on_request(library):
    assert "cad_audit_tap_overlaps" not in plan_workflow([pin()], library)["activities"]["suggested_tools"]
    audit = plan_workflow([pin()], library, activities=["tap-overlap"])
    assert "counterbore-joint#按螺孔组复核整套装配干涉" in audit["topics"]
    assert "cad_audit_tap_overlaps" in audit["activities"]["suggested_tools"]


def test_layout_check_only_for_traverse_studies(library):
    plain = plan_workflow([pin()], library)
    assert "cad_plan_traverse_layout" not in plain["activities"]["suggested_tools"]
    assert "cad_prepare_traverse_rail" not in plain["activities"]["suggested_tools"]
    assert "cad_prepare_cylinder_pose" not in plain["activities"]["suggested_tools"]
    plan = plan_workflow([pin()], library, activities=["traverse-layout"])
    assert "station-plan#横移机构重排与换型" in plan["topics"]
    assert "cad_plan_traverse_layout" in plan["activities"]["suggested_tools"]
    assert "cad_prepare_traverse_rail" in plan["activities"]["suggested_tools"]
    assert "cad_prepare_cylinder_pose" in plan["activities"]["suggested_tools"]
    assert {"cad_build_assembly", "cad_read_assembly_structure", "cad_check_interference"}.issubset(
        plan["activities"]["suggested_tools"])


def test_slide_drive_is_an_explicit_topic(library):
    plain = plan_workflow([pin()], library)
    assert "cad_plan_slide_drive" not in plain["activities"]["suggested_tools"]
    drive = plan_workflow([pin()], library, activities=["slide-drive"])
    assert "station-plan#单导轨驱动线与压紧增量" in drive["topics"]
    assert "design-priorities#选型比较" in drive["topics"]
    assert {"cad_prepare_moving_mass", "cad_plan_slide_drive", "cad_compare_selection"} <= set(
        drive["activities"]["suggested_tools"])


def test_single_pin_and_assembly_have_different_scopes(library):
    sub = AssemblySpec(name="Hinge", part_no="H1", title="合页", components=[dict(id="P", source="part:Pin")])
    door = AssemblySpec(name="Door", part_no="D1", title="门", components=[
        dict(id="Top", source="asm:Hinge"), dict(id="Btm", source="asm:Hinge")])
    rows = [DrawingSpec(model="Door"), door, sub, pin(), DrawingSpec(model="Pin"), PartSpec(**BASE_PLATE)]
    assert plan_workflow(rows, library, targets=["Pin_DRW"])["topics"] == ["shaft", "drawing"]
    total = plan_workflow(rows, library, targets=["Door_DRW"], activities=["rotary", "revision"])
    assert [o["name"] for o in total["objects"]] == ["Pin", "Hinge", "Door", "Door_DRW"]
    assert set(total["topics"]) == {"shaft", "assembly", "bom", "revision", "motion", "assembly-interface-checks#回转净距"}
    assert total["activities"]["suggested_tools"] == ["cad_plan_rotary_clearance", "cad_set_project_parameters"]
    assert total["status"] == "guidance_only"


def test_slot_feature_on_folded_part_uses_contour_in_both_orientations(library):
    part = PartSpec(name="Cover", title="罩", part_no="C1", material="SPCC", category="sheet_metal",
                    base=dict(type="sheet_metal", thickness=3, profile=dict(shape="rect", width=60, height=120),
                              flanges=[dict(edge="front", length=60)]),
                    features=[dict(feature="hole", type="slot", name=f"Slot{i}", face=face, positions=[[5, 20]],
                                   size=4, slot_length=12, slot_angle=90) for i, face in enumerate(["front", "top"])])
    result = plan_workflow([part, DrawingSpec(model=part.name)], library)
    section = "project-workflow#孔槽到成品轮廓的净距"
    assert result["topics"] == ["sheet-metal", "holes", section, "drawing"]
    assert result["objects"][0]["reasons"][section] == ["features[0].type", "features[1].type"]


def test_hollow_shaft_with_toleranced_end_and_bore(library):
    sleeve = pin(bores=[dict(diameter=5, tolerance="H7")], center_holes=dict(type="B"))
    result = plan_workflow([sleeve], library)
    assert set(result["topics"]) == {"shaft", "sleeve", "shaft-holes", "precision"}


def test_mounting_seats_do_not_imply_pneumatic_duty_or_port_pairing(library):
    spec = seats()
    result = plan_workflow([spec], library)
    row, = result["objects"]
    assert "assembly-interface-checks#安装面孔轴配对" in result["topics"]
    assert "cad_check_mounting_coverage" in row["suggested_tools"]
    assert result["pending_count"] == len(spec.components)
    assert not {"pneumatic", "pneumatic-screen", "motion"} & set(result["topics"])
    result = plan_workflow([PartSpec(**BASE_PLATE)], library, activities=["ports"])
    assert "pneumatic" in result["topics"] and "pneumatic-screen" not in result["topics"]
    tools = ["cad_check_ports", "cad_check_port_seat", "cad_check_screw_motion", "cad_plan_port_spacing",
             "cad_plan_port_order"]
    assert result["activities"]["suggested_tools"] == tools
    assert not set(tools).intersection(row["suggested_tools"])
    before_specs = plan_workflow([], library, activities=["ports"])
    assert before_specs["activities"]["suggested_tools"] == tools


def test_library_role_distinguishes_installed_cylinder_from_mount(library):
    plate, mount, station = parse_specs([BASE_PLATE, MOUNT_PLATE, ASSEMBLY])
    plate_topics = plan_workflow([mount], library)["topics"]
    assert "mounting" in plate_topics and "pneumatic-screen" not in plate_topics
    result = plan_workflow([station, mount, plate], library)
    assert {"motion", "pneumatic", "pneumatic-screen"}.issubset(result["topics"])
    assert result["objects"][-1]["pending"][0]["field"] == "components[4].source"
    assert "cad_screen_pneumatic_duties" in result["objects"][-1]["suggested_tools"]
    unknown = plan_workflow([station], Library([]))
    assert not {"pneumatic", "pneumatic-screen", "motion"} & set(unknown["topics"])
    assert unknown["pending_count"] == len(station.components)


def test_unknown_model_is_not_assumed_to_be_a_part(library):
    result = plan_workflow([DrawingSpec(model="Missing")], library)
    assert result["pending_count"] == 1 and not result["topics"]


def test_invalid_scope_and_recursive_assembly(library):
    recursive = AssemblySpec(name="A", part_no="AS", title="A", components=[dict(id="Me", source="asm:A")])
    for specs, roots in [([], None), ([pin(), pin()], None), ([pin()], ["Missing"]), ([recursive], None),
                         ([pin(), recursive.model_copy(update={"name": "Pin"})], None)]:
        with pytest.raises(CadError, match="SPEC_INVALID"):
            plan_workflow(specs, library, targets=roots)


def test_mcp_plan_then_load_selected_topics(svc):
    server = init(svc)

    async def run():
        tools = {t.name: t for t in await server.list_tools()}
        assert tools["cad_plan_workflow"].annotations.read_only_hint
        args = dict(specs=[pin().model_dump(mode="json"), {"model": "Pin"}], activities=["revision"])
        result = (await server.call_tool("cad_plan_workflow", args)).structured_content
        assert result["topics"] == ["shaft", "drawing", "revision"]
        loaded = (await server.call_tool("cad_get_workflow", {"topics": result["topics"]})).structured_content
        assert set(loaded["references"]) == {f"references/{key}.md" for key in result["topics"]}
        for bad in [{"base": {}}, {"model": "Pin", "base": {}}, {"kind": "assembly", "model": "Pin"}]:
            error = (await server.call_tool("cad_plan_workflow", {"specs": [bad]})).structured_content
            assert error["error"]["code"] == "SPEC_INVALID"
    anyio.run(run)


def test_build_reports_topics_but_still_runs_rules(svc):
    svc.change_begin("trial")
    result = svc.build(pin())
    assert result["workflow_topics"] == ["shaft"]
    assert any(row["rule"] == "R001" for row in result["rules"]["findings"])
    assert "drawing" in svc.build(DrawingSpec(model="Pin"))["workflow_topics"]


def test_builtin_workflows_before_specs(svc):
    server = init(svc)

    async def run():
        tools = {t.name for t in await server.list_tools()}
        for activities in (["new-design"], ["process-line"], ["riser-stack"], ["riser-fastening"], ["learn-method"], ["guide-mount"], ["pickup-plate"], ["new-design", "pass-guide"]):
            args = dict(specs=[], activities=activities)
            result = (await server.call_tool("cad_plan_workflow", args)).structured_content
            assert result["objects"] == [] and result["pending_count"] == 1
            assert result["activities"]["pending"][0]["field"] == "specs"
            suggested = set(result["activities"]["suggested_tools"])
            assert suggested <= tools
            if "new-design" in activities:  # 新设计走通用项目流程
                assert {"cad_project_begin", "cad_project_check", "cad_project_expand"} <= suggested
            if "process-line" in activities:
                assert "cad_plan_process_line" in suggested
            if "process-line" in activities:
                assert {"cad_preflight_sw_queue", "cad_prepare_review"} <= suggested
            if "riser-fastening" in activities:
                assert {"cad_plan_process_line", "cad_compare_selection", "cad_check_mounting_coverage"} <= suggested
            if "riser-stack" in activities:
                assert {"cad_plan_process_line", "cad_read_assembly_structure", "cad_check_drawing_set"} <= suggested
            if "pickup-plate" in activities:
                assert {"cad_plan_product_family", "cad_compare_selection", "cad_prepare_review"} <= suggested
            if "guide-mount" in activities:
                assert {"cad_plan_product_family", "cad_check_mounting_coverage"} <= suggested
            assert ("cad_plan_pass_guide" in suggested) == ("pass-guide" in activities)
            loaded = (await server.call_tool("cad_get_workflow", {"topics": result["topics"]})).structured_content
            assert loaded["ok"] and len(loaded["references"]) == len(result["topics"])
            if "process-line" in activities:
                assert "bridge_array.capture" in str(loaded["references"])
                assert "board.product_row" in str(loaded["references"])
                assert "process_to_board_xy_mm" in str(loaded["references"])
            if {"process-line", "riser-stack"} & set(activities):
                assert "board.product_row.rest" in str(loaded["references"])
                assert "stack.capture.rest" in str(loaded["references"])
                assert "board.product_row.rest.guides" in str(loaded["references"])
                assert "seated_boundary_covered" in str(loaded["references"])
                assert "board.product_row.probe" in str(loaded["references"])
                assert "channel_datum_z_mm" in str(loaded["references"])
                assert "probe.registration.both_exports_checked" in str(loaded["references"])
                assert "probe.seating.job" in str(loaded["references"])
                assert "product_row.closure" in str(loaded["references"])
                assert "board.traverse.alternatives" in str(loaded["references"])
                assert "drive.mount_check" in str(loaded["references"])
                assert "drive.trial.jobs" in str(loaded["references"])
                assert "capture.far_errors_mm" in str(loaded["references"])
            if "riser-fastening" in activities:
                assert "sample.tools.scene" in str(loaded["references"])
                assert "scene_check.trials" in str(loaded["references"])
            guide = "main-flow" if "new-design" in activities else "design-transfer.md#"
            assert any(guide in k for k in loaded["references"])
            assert not any("pneumatic" in k for k in loaded["references"])
        for args in (dict(activities=["new-design", "release"]), dict(activities=["learn-method"], targets=["X"])):
            bad = (await server.call_tool("cad_plan_workflow", dict(specs=[], **args))).structured_content
            assert bad["error"]["code"] == "SPEC_INVALID"
    anyio.run(run)
